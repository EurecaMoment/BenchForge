"""Durable, step-scoped scheduling state for resumable benchmark runs."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from capabilities.benchmark_design.stages import awaits_job, stage_of
from pipelines.benchmark.execution.artifact_graph import binding_roots, evidence_refs
from pipelines.benchmark.execution.control_versions import control_version
from pipelines.benchmark.execution.decision_policy import dispatch_reason, reserve_attempt, settle_attempt


QUEUE_SCHEMA = 'benchforge.pipeline-ready-queue/v1'
MAX_RETRIES = 6
REVIEW_RECHECK = timedelta(minutes=3)
WAITING_STEP_STATES = {
    'needs_evidence', 'needs_input', 'waiting', 'waiting_user', 'paused',
    'check_failed', 'needs_plan_application', 'needs_plan_revision', 'plan_superseded',
}
RESULT_PATH_FIELDS = ('dataset', 'item_quality', 'quality_report', 'report',
                      'public_bundle', 'authority_bundle', 'delivery_receipt')
RESULT_SUMMARY_FIELDS = ('state', 'stage', 'items', 'accepted', 'issue', 'shortfall',
                         'issue_count', 'next', 'repair_progress', 'question_group_ids', 'quantity_status')


def _timestamp(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        return value
    return value.astimezone(timezone.utc).isoformat()


def _path_version(value, workspace=None):
    if not isinstance(value, str) or not value or value.startswith(('http://', 'https://')):
        return None
    path = Path(value)
    if not path.is_absolute() and workspace:
        path = Path(workspace) / path
    try:
        if path.is_symlink():
            return ['symlink']
        info = path.stat()
    except (OSError, ValueError):
        return None
    if path.is_file():
        kind = 'file'
    elif path.is_dir():
        kind = 'directory'
    else:
        return None
    return [kind, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _scoped_bindings(step, bindings, receipts, workspace, cache):
    step_id = step['id']
    package = step.get('uses') == 'data.package'
    sources = binding_roots(step.get('arguments', {}).get('dataset')) if package else []
    products = [(receipts.get(source) or {}).get('result') or {} for source in sources]
    result = {}
    for name, value in bindings.items():
        if isinstance(value, dict) and name.endswith('_by_step'):
            value = value.get(step_id)
        elif isinstance(value, dict) and name == 'item_repairs':
            if package:
                value = {source: value[source] for source in sources if source in value} or None
            else:
                value = value.get(step_id)
        elif name == 'question_quality_controls':
            if not package:
                continue
            value = control_version(value, products, workspace, cache)
        elif name == 'scene_sources' and isinstance(value, list):
            value = [[row.get('task_id'), row.get('revision'), row.get('run_id')]
                     for row in value if isinstance(row, dict)]
        if value is not None:
            result[name] = value
    return result


def package_controls_changed(step, state, inputs, workspace, *, cache=None):
    entry = state['ready_queue']['items'][step['id']]
    claimed = (entry.get('last_attempt_input_version') or {}).get('bindings', {})
    key = 'question_quality_controls'
    if key not in inputs and key not in claimed:
        return False
    current = _scoped_bindings(step, {key: inputs.get(key)} if key in inputs else {},
                               state.get('steps', {}), workspace, {} if cache is None else cache)
    return current.get(key) != claimed.get(key)


def _source_paths(step, bindings, prior_result):
    paths = set(evidence_refs(step.get('arguments', {})))
    for name in ('evidence', 'question_evidence', 'service_config',
                 'evidence_by_step', 'question_evidence_by_step'):
        value = bindings.get(name)
        if isinstance(value, str):
            paths.add(value)
    for name in RESULT_PATH_FIELDS:
        value = (prior_result or {}).get(name)
        if isinstance(value, str):
            paths.add(value)
    return sorted(paths)


def _input_version(step, plan, state, dependencies, plan_path, workspace, cache=None):
    step_id = step['id']
    compiled = 'requirement_contract' in plan
    bound_inputs = {**plan.get('inputs', {}), **state.get('bindings', {})} if compiled else state.get('bindings', {})
    if not compiled and 'question_quality_controls' in plan.get('inputs', {}):
        bound_inputs = {'question_quality_controls': plan['inputs']['question_quality_controls'], **bound_inputs}
    bindings = _scoped_bindings(step, bound_inputs, state.get('steps', {}), workspace,
                                {} if cache is None else cache)
    revision = state.get('pending_question_revisions', {}).get(step_id)
    if revision:
        bindings['question_evidence_by_step'] = revision['path']
    # Outputs produced by an attempt cannot count as new inputs to that attempt.
    prior_result = None if compiled else (state.get('steps', {}).get(step_id) or {}).get('result')
    dependency_versions = []
    for name in dependencies:
        receipt = state.get('steps', {}).get(name) or {}
        artifact = receipt.get('artifact') or {}
        result = receipt.get('result') or {}
        certified = result.get('collection_revision') or (result.get('production_binding') or {}).get('revision')
        dependency_versions.append([name, artifact.get('artifact_id'), receipt.get('state'), certified])
    return {
        'plan': _path_version(str(plan_path), workspace),
        'operation': step.get('uses'),
        **({'validator_revision': validator} if (validator := {
            'templates.produce': 'frozen-observation-packet/v10',
            'data.package': 'native-counterfactuals-and-certified-replay/v5',
        }.get(step.get('uses'))) else {}),
        'bindings': bindings,
        'dependencies': dependency_versions,
        'sources': [[path, _path_version(path, workspace)]
                    for path in _source_paths(step, bindings, prior_result)],
        **({'candidate_lane': state.get('candidate_steps', {}).get(step_id, {}).get('lane')} if compiled else {}),
    }


def scene_additions(step, result, version, previous):
    """A completed S2 receipt stays usable while an extension awaits acceptance."""
    if step.get('uses') != 'scene.acceptance':
        return []
    submitted = version['bindings'].get('scene_sources') or []
    accepted = {(row['task_id'], row['revision']) for row in result.get('scene_sources', ())}
    # The resolved ledger may include selected and discovered scenes which were
    # never in request.json. Also remember rejected proposals from the last claim.
    last = previous.get('last_attempt_input_version') or {}
    if previous.get('state') == 'running' and last == version:
        return previous.get('scene_additions', [])
    attempted = last.get('bindings', {}).get('scene_sources') or ()
    if previous.get('state') == 'running':
        attempted = []
    additions = []
    for source in submitted:
        task, revision, _ = source
        if (task, revision) not in accepted and source not in attempted and source not in additions:
            additions.append(source)
    return additions


def _dependencies_ready(dependencies, state, available_steps):
    steps = state.get('steps', {})
    return all(name in available_steps or (steps.get(name) or {}).get('state') == 'completed'
               for name in dependencies)


def _awaiting_review_receipts(result, workspace, finished_at, now):
    """Coalesce redundant resume calls while every requested proof is still absent."""
    if not workspace or result.get('state') != 'needs_input' or result.get('review_preflight'):
        return False
    # On a later resume, reconcile lost notifications and late inherited proofs.
    try:
        elapsed = now - datetime.fromisoformat(finished_at)
    except (TypeError, ValueError):
        return False
    if elapsed < timedelta(0) or elapsed >= REVIEW_RECHECK:
        return False
    pending = [row for row in result.get('quality_findings') or ()
               if isinstance(row, dict) and row.get('check') == 'independent_review']
    if not pending or len(pending) != (result.get('issues_by_check') or {}).get('independent_review'):
        return False
    from capabilities.evaluation.benchmark.delivery_quality import REVIEW_FOLDER

    folder = Path(workspace) / REVIEW_FOLDER
    for row in pending:
        names = row.get('review_receipts')
        if not isinstance(names, list) or not names or len(names) != len(row.get('required') or ()):
            return False
        for name in names:
            if not isinstance(name, str) or not re.fullmatch(r'[0-9a-f]{40}\.json', name):
                return False
            try:
                (folder / name).lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            # Arrival wakes the normal validator. Existence never certifies a review.
            return False
    return True


def requires_input_revision(step, result, attempts):
    """A rejected frozen submission needs new inputs, a live review may change independently."""
    if awaits_job(step) or result.get('stage_review') or result.get('pending_runs'):
        return False
    if result.get('wait_for') not in (None, 'input_revision'):
        return False
    checks = result.get('issues_by_check') or {}
    if checks.get('independent_review') or any(
            isinstance(row, dict) and row.get('check') == 'independent_review'
            for row in result.get('quality_findings') or ()):
        return False
    if result.get('wait_for') == 'input_revision':
        return True
    if result.get('state') not in ('needs_input', 'needs_evidence'):
        return False
    if (result.get('selection_witness') or {}).get('solver_status') == 'infeasible_proven':
        return True
    if step['uses'] not in ('templates.produce', 'data.package'):
        return False
    # Old receipts may carry only a generic input request. Allow one explicit
    # recheck before treating that response as unchanged.
    return bool(checks or result.get('quality_findings') or result.get('rejections')
                or result.get('issues') or result.get('shortfall') or attempts >= 2)


def _resume_waiting(receipt_state, previous):
    if receipt_state == 'waiting':
        return not previous or (previous.get('retryable') and previous.get('retry_count', 0) < MAX_RETRIES)
    return receipt_state in WAITING_STEP_STATES


def refresh_ready_queue(plan, state, plan_path, *, workspace=None, available_steps=(),
                        recover_running=False, recover_waiting=False, now=None, legacy_resume=False):
    """Reconcile the durable queue with receipts, plan inputs and dependencies."""
    moment = now or datetime.now(timezone.utc)
    current_time = _timestamp(moment)
    available_steps = set(available_steps)
    previous_queue = state.get('ready_queue') or {}
    previous_items = previous_queue.get('items') or {}
    items = {}
    control_cache = {}
    stage_gate = (state.get('stage_review') or {}).get('can_continue') is False

    for step in plan.get('steps', []):
        step_id = step['id']
        previous = previous_items.get(step_id) or {}
        previous_state = previous.get('state')
        dependencies = [name for name in binding_roots(step.get('arguments', {})) if name != 'inputs']
        input_version = _input_version(step, plan, state, dependencies, plan_path, workspace, control_cache)
        prior_receipt = state.get('steps', {}).get(step_id) or {}
        same_attempt_inputs = previous.get('last_attempt_input_version') == input_version
        receipt_state = prior_receipt.get('state')
        result = prior_receipt.get('result') or {}
        additions = scene_additions(step, result, input_version, previous) if receipt_state == 'completed' else []
        waiting_for_inputs = requires_input_revision(step, result, previous.get('input_attempts', 0))
        ledger = state.get('dispatch_budget')
        if (recover_running and ledger and step_id in ledger['reserved']
                and not same_attempt_inputs):
            # The exclusive runner has recovered with different inputs. The
            # previous attempt counts toward budget but cannot reserve the new one.
            settle_attempt(state, step_id, previous)
        resume_requested = False
        if receipt_state == 'completed' and not additions:
            status = 'completed'
            blocked_by = None
        elif stage_gate:
            status = 'blocked'
            blocked_by = 'stage_review'
        elif not _dependencies_ready(dependencies, state, available_steps):
            status = 'blocked'
            blocked_by = 'dependencies'
        elif prior_receipt.get('infrastructure_block') and same_attempt_inputs:
            status, blocked_by = 'failed', 'needs_infrastructure'
        elif previous.get('retry_exhausted') and same_attempt_inputs:
            status, blocked_by = 'failed', 'retry_exhausted'
        elif (previous.get('retry_at') and same_attempt_inputs
              and not (legacy_resume and 'requirement_contract' not in plan)):
            due = datetime.fromisoformat(previous['retry_at'])
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            ready = previous.get('retryable') and moment.astimezone(timezone.utc) >= due
            status = 'ready' if ready else ('failed' if receipt_state == 'failed' else 'waiting')
            blocked_by = None if ready else 'retry_at'
            resume_requested = bool(ready)
        elif previous_state == 'running':
            status, blocked_by = ('ready' if recover_running else 'running'), None
            resume_requested = bool(recover_running)
        elif previous_state == 'failed' and recover_running and (
                previous.get('input_attempts', previous.get('attempt', 0)) < MAX_RETRIES):
            status, blocked_by, resume_requested = 'ready', None, True
        elif receipt_state == 'failed' and not previous:
            # A failed receipt can predate the durable queue.
            status, blocked_by, resume_requested = 'ready', None, True
        elif (step.get('uses') == 'data.package' and receipt_state == 'needs_input'
              and same_attempt_inputs
              and _awaiting_review_receipts(result, workspace, previous.get('finished_at'), moment)):
            status, blocked_by = 'waiting', 'independent_review'
        elif waiting_for_inputs and same_attempt_inputs:
            status, blocked_by = 'waiting', 'unchanged_inputs'
        elif ((recover_waiting and _resume_waiting(receipt_state, previous))
              or (previous_state == 'ready' and previous.get('resume_requested'))):
            status, blocked_by, resume_requested = 'ready', None, True
        elif same_attempt_inputs and (receipt_state in WAITING_STEP_STATES or previous_state == 'waiting'):
            status, blocked_by = 'waiting', 'unchanged_inputs'
        elif same_attempt_inputs and (receipt_state == 'failed' or previous_state == 'failed'):
            status, blocked_by = 'failed', 'unchanged_inputs'
        else:
            status, blocked_by = 'ready', None

        if status == 'ready' and (reason := dispatch_reason(state, step_id, moment, input_version=input_version)):
            status, blocked_by = 'blocked', 'budget.' + reason
        entry = {
            'step_id': step_id,
            'stage': stage_of(step),
            'operation': step.get('uses'),
            'depends_on': dependencies,
            'state': status,
            'attempt': previous.get('attempt', 0),
            'input_attempts': previous.get('input_attempts', 0),
            'input_version': input_version,
            'last_attempt_input_version': previous.get('last_attempt_input_version'),
            'retryable': previous.get('retryable', False),
            'resume_requested': resume_requested,
        }
        if additions:
            entry['scene_additions'] = additions
        if blocked_by:
            entry['blocked_by'] = blocked_by
        if previous.get('context_ref'):
            entry['context_ref'] = previous['context_ref']
        if previous.get('retry_at') and not (legacy_resume and resume_requested):
            entry['retry_at'] = previous['retry_at']
        if status == 'running' and previous.get('owner'):
            entry['owner'] = previous['owner']
        for timestamp in ('started_at', 'finished_at'):
            if previous.get(timestamp):
                entry[timestamp] = previous[timestamp]
        for metric in ('execution_id', 'last_elapsed_seconds', 'total_elapsed_seconds',
                       'last_queue_wait_seconds', 'total_queue_wait_seconds',
                       'retry_count', 'retry_exhausted'):
            if metric in previous:
                entry[metric] = previous[metric]
        if previous_state != status or previous.get('input_version') != input_version:
            entry['updated_at'] = current_time
        else:
            entry['updated_at'] = previous.get('updated_at', current_time)
        if status == 'ready':
            entry['ready_at'] = previous.get('ready_at') if previous_state == 'ready' else current_time
        items[step_id] = entry

    changed = items != previous_items or previous_queue.get('schema') != QUEUE_SCHEMA
    queue = {
        'schema': QUEUE_SCHEMA,
        'revision': int(previous_queue.get('revision', 0)) + int(changed),
        'updated_at': current_time if changed else previous_queue.get('updated_at', current_time),
        'items': items,
    }
    state['ready_queue'] = queue
    state['ready_queue_summary'] = queue_summary(queue)
    return queue


def claim_step(state, step_id, owner, *, context_ref=None, now=None):
    queue = state.get('ready_queue') or {}
    entry = (queue.get('items') or {}).get(step_id)
    if not entry or entry.get('state') != 'ready':
        raise ValueError(f'Pipeline step is not ready to claim: {step_id}')
    input_version = entry.get('input_version')
    reserve_attempt(state, entry, now)
    if entry.get('last_attempt_input_version') != input_version:
        entry['retry_count'] = 0
        entry['input_attempts'] = 0
    started_at = now or datetime.now(timezone.utc)
    try:
        ready_at = datetime.fromisoformat(entry.get('ready_at'))
        queue_wait = max(0.0, (started_at - ready_at).total_seconds())
    except (TypeError, ValueError):
        queue_wait = 0.0
    entry.update(state='running', attempt=entry.get('attempt', 0) + 1,
                 input_attempts=entry.get('input_attempts', 0) + 1,
                 owner=owner, started_at=_timestamp(started_at), finished_at=None,
                 last_attempt_input_version=input_version, retryable=False,
                 last_queue_wait_seconds=round(queue_wait, 3),
                 total_queue_wait_seconds=round(entry.get('total_queue_wait_seconds', 0.0) + queue_wait, 3))
    entry.pop('ready_at', None)
    entry.pop('retry_exhausted', None)
    entry.pop('blocked_by', None)
    entry.pop('retry_at', None)
    entry.pop('resume_requested', None)
    if context_ref:
        entry['context_ref'] = context_ref
    queue['revision'] = int(queue.get('revision', 0)) + 1
    queue['updated_at'] = _timestamp(now)
    state['ready_queue_summary'] = queue_summary(queue)
    return entry


def settle_step(state, step_id, outcome, *, result_state=None, retryable=False,
                retry_delay_seconds=15, now=None, consume_budget=True):
    if outcome not in ('completed', 'waiting', 'failed'):
        raise ValueError(f'Unknown pipeline queue outcome: {outcome}')
    queue = state.get('ready_queue') or {}
    entry = (queue.get('items') or {}).get(step_id)
    if not entry:
        raise ValueError(f'Pipeline step is missing from the ready queue: {step_id}')
    settle_attempt(state, step_id, entry, consume=consume_budget)
    timestamp = _timestamp(now)
    finished_at = now or datetime.now(timezone.utc)
    try:
        started_at = datetime.fromisoformat(entry.get('started_at'))
        elapsed = max(0.0, (finished_at - started_at).total_seconds())
    except (TypeError, ValueError):
        elapsed = 0.0
    entry.update(state=outcome, result_state=result_state, finished_at=timestamp,
                 last_attempt_input_version=entry.get('last_attempt_input_version', entry.get('input_version')),
                 last_elapsed_seconds=round(elapsed, 3),
                 total_elapsed_seconds=round(entry.get('total_elapsed_seconds', 0.0) + elapsed, 3),
                 retryable=bool(retryable), updated_at=timestamp)
    entry.pop('owner', None)
    entry.pop('blocked_by', None)
    entry.pop('resume_requested', None)
    if retryable:
        retry_count = entry.get('retry_count', 0) + 1
        entry['retry_count'] = retry_count
        entry['retryable'] = retry_count < MAX_RETRIES
        if entry['retryable']:
            moment = now or datetime.now(timezone.utc)
            delay = min(retry_delay_seconds * (2 ** (retry_count - 1)), 60)
            entry['retry_at'] = _timestamp(moment + timedelta(seconds=delay))
        else:
            entry.update(state='failed', retry_exhausted=True)
            entry.pop('retry_at', None)
    else:
        entry['retry_count'] = 0
        entry.pop('retry_at', None)
        entry.pop('retry_exhausted', None)
    queue['revision'] = int(queue.get('revision', 0)) + 1
    queue['updated_at'] = timestamp
    state['ready_queue_summary'] = queue_summary(queue)
    return entry


def incomplete_steps(plan, state):
    # Only persisted completed receipts with results close the frozen plan.
    receipts = state.get('steps', {})
    return [step['id'] for step in plan.get('steps', [])
            if (receipts.get(step['id']) or {}).get('state') != 'completed'
            or 'result' not in receipts.get(step['id'], {})]


def queue_summary(queue):
    items = queue.get('items') or {}
    counts = {}
    for entry in items.values():
        status = entry.get('state', 'unknown')
        counts[status] = counts.get(status, 0) + 1
    elapsed = {}
    queue_wait = {}
    for entry in items.values():
        stage = entry.get('stage', 'unknown')
        elapsed[stage] = round(elapsed.get(stage, 0.0) + entry.get('total_elapsed_seconds', 0.0), 3)
        queue_wait[stage] = round(queue_wait.get(stage, 0.0)
                                  + entry.get('total_queue_wait_seconds', 0.0), 3)
    return {
        'revision': queue.get('revision', 0),
        'counts': counts,
        'stage_elapsed_seconds': elapsed,
        'stage_queue_wait_seconds': queue_wait,
        'ready': [name for name, entry in items.items() if entry.get('state') == 'ready'][:12],
        'waiting': [name for name, entry in items.items() if entry.get('state') == 'waiting'][:12],
        'failed': [name for name, entry in items.items() if entry.get('state') == 'failed'][:12],
    }


def build_shard_context(plan, step, state, *, workspace=None, run_path=None, attempt=None):
    """Create the small, versioned work packet for one production shard."""
    step_id = step['id']
    dependencies = [name for name in binding_roots(step.get('arguments', {})) if name != 'inputs']
    dependency_receipts = []
    for name in dependencies:
        receipt = state.get('steps', {}).get(name) or {}
        artifact = receipt.get('artifact') or {}
        dependency_receipts.append({
            'step_id': name,
            'state': receipt.get('state'),
            'artifact_id': artifact.get('artifact_id'),
            'result_path': artifact.get('result_path'),
        })
    previous = state.get('steps', {}).get(step_id) or {}
    result = previous.get('result') or {}
    summary = {key: result[key] for key in RESULT_SUMMARY_FIELDS if key in result}
    template_ids = set()
    for key in ('template_id', 'template_ids', 'evidence_template'):
        value = step.get('arguments', {}).get(key)
        if isinstance(value, str):
            template_ids.add(value)
        elif isinstance(value, list):
            template_ids.update(item for item in value if isinstance(item, str))
    for selection in step.get('arguments', {}).get('selections') or []:
        if isinstance(selection, dict):
            template_ids.update(selection.get('template_ids', []))
    operation = step['uses']
    if not template_ids and 'requirement_contract' in plan and operation == 'collection.validate':
        template_ids.update(row['id'] for row in plan.get('template_contracts', []))
    contracts = [row for row in plan.get('template_contracts', []) if row.get('id') in template_ids]
    feedback = plan.get('measurement_feedback', {}).get('template_guidance', {})
    guidance_templates = template_ids or ({row['id'] for row in plan.get('template_contracts', [])}
                                          if operation == 'templates.produce' else set())
    guidance = {tid: feedback[tid] for tid in sorted(guidance_templates & feedback.keys())}
    queue_item = (state.get('ready_queue', {}).get('items', {}).get(step_id) or {})
    return {
        'schema': 'benchforge.pipeline-shard-context/v1',
        'run_id': state.get('run_id'),
        'run_path': run_path,
        'plan_path': state.get('source_plan'),
        'step_id': step_id,
        'stage': stage_of(step),
        'operation': step.get('uses'),
        'attempt': attempt if attempt is not None else queue_item.get('attempt', 0) + 1,
        'question_group_ids': step.get('question_group_ids', []),
        'question_group_count': step.get('question_group_count'),
        'template_ids': sorted(template_ids),
        'step_arguments': step.get('arguments', {}),
        'template_contracts': contracts,
        **({'measurement_guidance': guidance} if guidance else {}),
        'dependency_receipts': dependency_receipts,
        'source_versions': queue_item.get('input_version', {}).get('sources', []),
        'prior_receipt': summary,
        'resume_scope': 'This packet is scoped to one frozen step. Reuse completed sibling receipts and only repair this step and its dependent steps.',
    }


def update_shard_context(context, *, result=None, error=None):
    updated = dict(context)
    if result is not None:
        updated['latest_result'] = {key: result[key] for key in RESULT_SUMMARY_FIELDS if key in result}
        if witness := result.get('selection_witness'):
            updated['latest_result']['selection_gaps'] = witness.get('deficits', {})
    if error is not None:
        updated['latest_error'] = str(error)[:1200]
    return updated
