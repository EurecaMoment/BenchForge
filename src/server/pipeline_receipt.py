# Model presentation for pipeline operations, after authoritative persistence.
from collections import Counter
from pathlib import Path

MODEL_RECEIPT_BYTES = 32 * 1024
SAMPLE_SIZE = 3
MAX_SAMPLE_TEXT = 480
LARGE_LIST_FIELDS = ('question_group_ids', 'parameter_repairs', 'used_scene_sources',
                     'rejected_scene_sources', 'unmatched_scene_revisions')
ISSUE_FIELDS = ('template_id', 'item_id', 'id', 'line', 'row', 'record',
                'scene_id', 'path', 'next')


def _issue_check(issue):
    return str(issue.get('check') or issue.get('code') or 'unspecified') if isinstance(issue, dict) else 'unspecified'


def _sample_issue(issue):
    if not isinstance(issue, dict):
        return {}
    return {key: (value[:MAX_SAMPLE_TEXT] if isinstance(value, str) else value)
            for key, value in issue.items() if key in ISSUE_FIELDS
            and (value is None or isinstance(value, (str, int, float, bool)))}


def _issue_summary(issues):
    checks = Counter()
    reasons = Counter()
    first = {}
    for index, issue in enumerate(issues):
        check = _issue_check(issue)
        message = (issue.get('issue') or issue.get('reason') or issue.get('error')) if isinstance(issue, dict) else issue
        reason = (check, str(message or 'unspecified'))
        checks[check] += 1
        reasons[reason] += 1
        first.setdefault(reason, index)
    common = reasons.most_common(SAMPLE_SIZE)
    groups = [{'check': check, 'count': count, 'reason': message[:MAX_SAMPLE_TEXT],
               'sample': _sample_issue(issues[first[(check, message)]])}
              for (check, message), count in common]
    other = len(issues) - sum(count for _, count in common)
    return dict(checks), groups, other


def _summary(result):
    if not isinstance(result, dict):
        return result
    summary = dict(result)
    versions = summary.get('source_versions')
    if isinstance(versions, dict):
        del summary['source_versions']
        summary['source_version_count'] = len(versions)
    issues = summary.get('issues')
    if isinstance(issues, list) and issues:
        counts, reasons, other = _issue_summary(issues)
        summary['issue_count'] = len(issues)
        summary['issue_counts'] = counts
        if len(issues) > SAMPLE_SIZE or any(len(str(issue)) > 1200 for issue in issues):
            del summary['issues']
            summary['issue_reasons'] = reasons
            if other:
                summary['other_issue_count'] = other
    repair = summary.get('annotation_repair')
    if isinstance(repair, dict) and isinstance(repair.get('templates'), dict):
        summary['annotation_repair'] = {key: repair[key] for key in ('source_kinds', 'derivation_field') if key in repair}
        summary['annotation_repair']['template_count'] = len(repair['templates'])
        summary['annotation_repair']['contract_field'] = 'annotation_repair'
    for key in LARGE_LIST_FIELDS:
        rows = summary.get(key)
        if isinstance(rows, list) and len(rows) > 10:
            del summary[key]
            summary[f'{key}_count'] = len(rows)
            summary[f'sample_{key}'] = rows[:SAMPLE_SIZE]
    queue = summary.pop('ready_queue', None)
    witness = summary.get('selection_witness')
    if isinstance(witness, dict):
        summary['selection_witness'] = {key: witness[key] for key in (
            'eligible', 'solver_status', 'upper_bound', 'deficits', 'next', 'labels_verified',
            'measurement_preference_applied') if key in witness}
    summary.pop('dispatch_budget', None)
    if isinstance(queue, dict) and 'ready_queue_summary' not in summary:
        items = queue.get('items') or {}
        counts = Counter(row.get('state', 'unknown') for row in items.values() if isinstance(row, dict))
        elapsed = Counter()
        queue_wait = Counter()
        for row in items.values():
            if isinstance(row, dict):
                stage = row.get('stage', 'unknown')
                elapsed[stage] += row.get('total_elapsed_seconds', 0.0)
                queue_wait[stage] += row.get('total_queue_wait_seconds', 0.0)
        summary['ready_queue_summary'] = {
            'revision': queue.get('revision', 0),
            'counts': dict(counts),
            'stage_elapsed_seconds': {stage: round(seconds, 3) for stage, seconds in elapsed.items()},
            'stage_queue_wait_seconds': {stage: round(seconds, 3) for stage, seconds in queue_wait.items()},
        }
    return summary


def _repair_actions(result):
    """Prioritize examples from the decision that is valid for this turn."""
    decision = result.get('decision') or {}
    if not isinstance(decision, dict):
        return []
    tasks = decision.get('recovery_tasks', result.get('recovery_tasks', []))
    actions, deficits = [], []
    for task in tasks or ():
        if not isinstance(task, dict) or not task.get('operation'):
            continue
        examples = task.get('corrections')
        step = task.get('step')
        if not examples:
            # A saved recovery task can predate correction samples.
            issues = decision.get('issues') or {}
            previous = issues.get(step) if isinstance(issues, dict) else None
            reason = previous.get('issue') if isinstance(previous, dict) else None
            checks = task.get('checks') or []
            if not reason:
                missing = (task.get('scope') or {}).get('missing')
                if missing and task['operation'] in ('author_questions', 'repair_questions', 'collect_evidence'):
                    fix = ('Use benchforge_prepare action=deficits for the missing accepted observations.'
                           if task['operation'] == 'collect_evidence' else
                           'Complete the missing questions using the accepted observation rows. '
                           'Retain validated rows in the corrected shard.')
                    deficits.append({'step': step, 'operation': task['operation'], 'missing': missing,
                                     'fix': fix, 'resume': task.get('completion')})
                continue
            from pipelines.benchmark.execution.recovery_tasks import correction_samples
            check = checks[0] if len(checks) == 1 else 'validation'
            examples = correction_samples([{'check': check, 'issue': reason}])
            if not examples:
                continue
            examples[0].pop('count', None)
            rows = (task.get('scope') or {}).get('rows')
            if rows:
                examples[0]['affected_rows'] = rows[:5]
        action = {'step': step, 'operation': task['operation'], 'examples': examples}
        if task.get('source_replacement'):
            action['source_replacement'] = task['source_replacement']
        if (task.get('scope') or {}).get('missing'):
            action['missing'] = task['scope']['missing']
        completion = task.get('completion') or {}
        if completion.get('binding'):
            action['resume'] = completion
        source = task.get('sources', {}).get('submitted_evidence')
        if source:
            action['source'] = source
        actions.append(action)
        if len(actions) == SAMPLE_SIZE:
            break
    return (actions + deficits)[:SAMPLE_SIZE]


def pipeline_model_receipt(value):
    """Project evidence counts and repair hints from a saved pipeline operation."""
    artifact_dir = value.get('artifact_dir')
    if not artifact_dir:
        return value
    summary = _summary(value)
    if actions := _repair_actions(value):
        summary = {'repair_actions': actions, **summary}
    full_path = str(Path(artifact_dir) / 'result.json')
    steps = value.get('steps')
    outputs = value.get('outputs')
    if isinstance(steps, dict):
        summary['steps'] = {key: ({**step, 'result': _summary(step['result'])}
                                  if isinstance(step, dict) and 'result' in step else step)
                            for key, step in steps.items()}
    if isinstance(outputs, dict):
        summary['outputs'] = {}
        for key, result in outputs.items():
            if isinstance(steps, dict) and isinstance(steps.get(key), dict) and steps[key].get('result') == result:
                summary['outputs'][key] = {'step_result': ['steps', key, 'result']}
            else:
                summary['outputs'][key] = _summary(result)
    summary['full_receipt_in'] = full_path
    has_steps = isinstance(steps, dict) and bool(steps)
    location = ' Select steps[step_id].result for a step.' if has_steps else ''
    summary['receipt_detail'] = ('Read full_receipt_in with workspace tools.' + location
                                 + ' Filter issues by check, template_id or item_id before printing a small page. '
                                   'Read annotation_repair.templates[template_id] for its full contract.')
    return summary


def limited_pipeline_receipt(summary):
    """Keep progress and the first active repair useful when a run has many large step results."""
    keys = ('repair_actions', 'operation_id', 'artifact_dir', 'full_receipt_in', 'receipt_detail', 'state', 'stage',
            'run', 'run_id', 'plan', 'source_plan', 'production_contract', 'preflight_only', 'ready',
            'stage_review', 'review_revision', 'next', 'issue', 'error', 'total_steps',
            'checkpoint', 'due_at', 'failure_code', 'repair_progress', 'executor_active', 'execution_state', 'waiting_for_s2', 'step',
            'missing_binding', 'evidence', 'collection_path', 'annotations_path', 'items',
            'ready_queue_summary', 'active_shard', 'active_shards', 'active_shard_context_ref',
            'active_shard_context', 'pending_shard_contexts',
            'question_bank', 'delivery_receipt', 'contract_rev', 'state_rev', 'decision',
            'quantity_status', 'selection_witness',
            'required_items', 'per_template', 'shortfall', 'issue_count', 'issue_counts',
            'issue_reasons', 'other_issue_count', 'issues', 'annotation_repair', 'source_version_count')

    def progress(record):
        return {key: (record[key][:1200] if isinstance(record[key], str) else record[key])
                for key in keys if key in record}

    limited = {**progress(summary), 'receipt_details_omitted': True}
    release = summary.get('release') or {}
    if release.get('measurement'):
        limited['release'] = {'measurement': release['measurement']}
    steps = summary.get('steps')
    if isinstance(steps, dict):
        limited['steps'] = {}
        detail_available = True
        for key, step in steps.items():
            if not isinstance(step, dict):
                continue
            status = {'state': step.get('state')}
            result = step.get('result')
            if isinstance(result, dict):
                status['result'] = {name: result[name] for name in ('stage', 'state', 'issue_count', 'question_bank', 'delivery_receipt')
                                    if name in result}
                if result.get('calibration_candidate'):
                    status['result'].update({name: result[name] for name in ('calibration_candidate', 'dataset')
                                             if name in result})
                if step.get('state') != 'completed' and detail_available:
                    status['result'] = progress(result)
                    detail_available = False
            limited['steps'][key] = status
    return limited


def _pending_context(context, index):
    """Keep repair inputs visible and point into this operation's saved snapshot."""
    if not isinstance(context, dict) or not context.get('template_contracts') or not context.get('template_ids'):
        return context
    details = ('template_contracts', 'source_versions', 'dependency_receipts', 'prior_receipt')
    compact = {key: value for key, value in context.items() if key not in details}
    compact['context_in_full_receipt'] = ['pending_shard_contexts', index]
    if isinstance(compact.get('latest_result'), dict):
        compact['latest_result'] = _summary(compact['latest_result'])
    return compact


def _reference_completion(row, field, completions):
    """Share bulky launch parameters only when the work packet is unambiguous and identical."""
    if not isinstance(row, dict):
        return row
    completion = row.get(field)
    if not isinstance(completion, dict) or not (completion.get('preflight') or completion.get('automatic_bindings')):
        return row
    matches = [index for index, task in enumerate(completions)
               if isinstance(task, dict) and task.get('step') == row.get('step')
               and task.get('operation') == row.get('operation') and task.get('completion') == completion]
    if len(matches) != 1:
        return row
    pointer = ['decision', 'recovery_work', 'tasks', matches[0], 'completion']
    target = {key: completion[key] for key in ('tool', 'binding', 'step') if key in completion}
    return {**row, field: target, 'completion_in_this_receipt': pointer}


def _task_summary(task, index=None):
    """Compress only contiguous runs. The Host reads scope.rows.length for progress."""
    if not isinstance(task, dict):
        return task
    result = dict(task)
    scope = task.get('scope')
    rows = scope.get('rows') if isinstance(scope, dict) else None
    if (isinstance(rows, list) and len(rows) > 32 and type(rows[0]) is int
            and all(type(row) is int and row == rows[0] + i for i, row in enumerate(rows))):
        result['scope'] = {**scope, 'rows': {'length': len(rows), 'inclusive_range': [rows[0], rows[-1]]}}
    dependencies = task.get('dependencies')
    if index is not None and isinstance(dependencies, list) and len(dependencies) > 10:
        del result['dependencies']
        result['dependency_count'] = len(dependencies)
        result['dependency_sample'] = dependencies[:SAMPLE_SIZE]
        result['dependencies_in_full_receipt'] = ['decision', 'recovery_tasks', index, 'dependencies']
    return result


def reference_model_details(summary):
    """Project saved run details while retaining task identity, dispatch inputs and exact scope."""
    model = dict(summary)
    contexts = summary.get('pending_shard_contexts')
    if isinstance(contexts, list) and contexts and summary.get('full_receipt_in'):
        model['pending_shard_contexts'] = [_pending_context(context, i) for i, context in enumerate(contexts)]
    decision = summary.get('decision')
    work = decision.get('recovery_work') if isinstance(decision, dict) else None
    tasks = work.get('tasks') if isinstance(work, dict) else None
    if not isinstance(tasks, list) or not tasks:
        return model
    projected = {**decision, 'recovery_work': {**work, 'tasks': [_task_summary(task) for task in tasks]}}
    if isinstance(decision.get('recovery_tasks'), list):
        projected['recovery_tasks'] = [
            _reference_completion(_task_summary(task, index), 'completion', tasks)
            for index, task in enumerate(decision['recovery_tasks'])]
    for task in projected.get('recovery_tasks') or ():
        if not isinstance(task, dict) or not task.get('corrections'):
            continue
        for i, action in enumerate(summary.get('repair_actions') or ()):
            if (isinstance(action, dict) and action.get('step') == task.get('step')
                    and action.get('operation') == task.get('operation')
                    and action.get('examples') == task['corrections']):
                del task['corrections']
                task['corrections_in_this_receipt'] = ['repair_actions', i, 'examples']
                break
    model['decision'] = projected
    if isinstance(summary.get('repair_actions'), list):
        model['repair_actions'] = [_reference_completion(row, 'resume', tasks) for row in summary['repair_actions']]
    return model
