"""Turn committed validation deficits into scoped work on the same run."""
from collections import Counter, defaultdict
import re

from capabilities.benchmark_design.stages import COLLECTION_OPERATIONS, awaits_job
from capabilities.dataset_authoring.control_files import CONTROL_ROLES, read_control_file
from capabilities.evaluation.benchmark.control_diagnostics import control_cause, prior_role_causes
from pipelines.benchmark.execution.bindings import binding_roots
from pipelines.benchmark.execution.measurement_feasibility import requires_source_change
from pipelines.benchmark.execution.targeted_replay import (
    CONTROL_CHECKS as _CONTROL_CHECKS, choice_requires_question_revision, review_requires_evidence_repair,
)


_QUESTION_CHECKS = {
    'annotation_fields', 'annotation_source', 'collection_binding', 'derived_annotation', 'oracle_replay',
    'native_episode', 'public_files', 'public_observation', 'question_and_answer', 'question_evidence_rejected',
    'question_group_member', 'question_group_members', 'question_supply', 'template_parameters',
}
_PRESENTATION_CHECKS = {
    'answer_instructions', 'blind_answer_disagreement', 'evidence_necessity_review',
    'option_position_shortcut', 'review_finding', 'item_presentation_rejected',
}


_CORRECTIONS = {
    'option_identifier_shortcut': (
        'Submit the complete revised JSONL at a new path. Keep S3 evidence_row_id and row order. '
        'Vary the candidate ID mapping and display order independently across rows. Update parameters, '
        'question_spec.parameter_bindings and options together. Recompute truth with the registered oracle.'),
    'option_position_shortcut': (
        'Change display order across the affected items, keeping every original option ID and full text.'),
    'duplicate_navigation': ('Keep one recording of each problem. Use the next discovery target, another '
                             'eligible actor or a different approved scene. For history, retain both visits '
                             'as evidence for the same item.'),
    'duplicate_observation': ('Keep the accepted row. Select a different accepted view or sequence for '
                              'the duplicate slot, preserving the template.'),
    'collected_observation': ('Check provenance against the accepted scene receipt. Use its task_id and '
                              'revision with the actual source kind and retained frame references.'),
    'public_view_binding': 'Match the ordered camera views to the accepted capture and its retained frame IDs.',
    'query_truth_feasibility': 'Choose a query computable from accepted observations with the registered oracle.',
    'jsonl_syntax': 'Write one JSON object per line. Correct the indicated line and validate the file again.',
    'annotation_fields': ('Fill the listed fields on the question row. For supported automatic oracle replay '
                          'use derive_answer=true, omit answer_selector and bind the frozen observation.'),
    'annotation_source': ('Use provenance.path for a single JSON answer source and answer_selector for its '
                          'JSON pointer. Use evidence_row_id to reference the accepted observation separately.'),
    'derived_annotation': ('Replay the registered oracle on the frozen inputs. Check provenance.derivation '
                           'against annotation_repair.templates for the indicated template before resubmitting.'),
    'collection_binding': ('Copy evidence_row_id from exactly one accepted observation in this shard. '
                           'Omit task_id, revision and media to inherit the certified source. Keep the measurement '
                           'in template_id. Put extra public files in question_assets.'),
    'template_parameters': 'Use the allocated template schema to correct only the indicated parameters.',
    'public_observation': ('Align question_spec.observation_inputs with the public media roles in the template. '
                           'Index media and assets separately from zero.'),
    'question_and_answer': ('Revalidate the public wording and options against the registered answer program. '
                            'Preserve the accepted evidence and recompute the answer.'),
    'native_episode': ('Bind the registered trajectory and ordered observations to their accepted scene revision.'),
    'counterfactual_control': ('Supply the changed and invariant controls against the same frozen item and rerun review.'),
}


# Only public presentation diagnostics may replace a generic rejection code.
# Other detail strings may contain verifier-only evidence or expected answers.
_PRESENTATION_DETAILS = {
    'Item repair may only reorder existing choices with their original identifiers':
        'Submit every frozen option exactly once with its original identifier and full text. '
        'Only the order may change. Use the item ID in bindings.item_repairs.',
    'Select existing observation inputs and preserve their calibration metadata':
        'Reuse the original observation input entries. Change only their public labels.',
}


def _native_geometry_fix(issue):
    dependency = issue.get('dependency')
    if not isinstance(dependency, dict) or dependency.get('kind') != 'native_scene_geometry':
        return None
    from capabilities.dataset_authoring.stock_object_views import SEMANTIC_REQUIREMENTS

    attribute = dependency.get('attribute')
    requirement = SEMANTIC_REQUIREMENTS.get(attribute) if isinstance(attribute, str) else None
    if requirement and dependency.get('source_count') == 0:
        if dependency.get('unverified'):
            return f'Check unreadable accepted layers first. No verified {requirement} yet.'
        return (f'No selected revision has a verified {requirement}. '
                'Do not resubmit those views. Revise the execution plan within the user contract: '
                'use a compatible authorized source or a different feasible measurement of the same capability.')
    sources = dependency.get('examples')
    examples = []
    if isinstance(sources, list):
        for item in sources[:3]:
            if not isinstance(item, dict) or type(item.get('revision')) is not int:
                continue
            task = item.get('task_id')
            if isinstance(task, str) and task and all(ch.isalnum() or ch in '._-' for ch in task):
                examples.append(f"{task} revision {item['revision']}")
    fix = ('Use a selected revision with registered native USD and evidence. '
           'Check item supply and view diversity. If insufficient, revise the plan within the user contract. ')
    if examples:
        if requirement:
            fix += f'Required target: {requirement}. '
        return fix + 'Geometry inventory examples: ' + ', '.join(examples)
    if dependency.get('source_count') == 0:
        return fix + 'No selected revision has both artifacts.'
    return fix.rstrip()


def correction_samples(issues):
    """Keep actionable examples per failed check without copying entire rejected rows."""
    samples = {}
    for issue in issues:
        check = issue.get('check') or issue.get('reason')
        message = issue.get('issue') or issue.get('error') or issue.get('reason')
        if check == 'option_identifier_shortcut':
            message = 'Correct option IDs are predictable across the batch. Revise the source-bound question ledger.'
        elif check == 'item_presentation_rejected' and choice_requires_question_revision(issue):
            message = 'The proposed options change frozen candidate bindings.'
        elif check == 'review_finding' and issue.get('recovery') == 'revise_question_evidence':
            message = 'A sealed review requires a revised question ledger on the accepted observations.'
        detail = issue.get('detail')
        if check == 'question_evidence_rejected' and isinstance(detail, str) and detail in _PRESENTATION_DETAILS:
            message = detail
        if not isinstance(check, str) or not isinstance(message, str):
            continue
        key = (check, message)
        if key in samples:
            samples[key]['count'] += 1
            continue
        if len(samples) >= 3:
            continue
        sample = {field: issue[field] for field in ('record', 'item_id', 'template_id', 'evidence_row_id',
                                                    'slot_id', 'owner_stage', 'field')
                  if isinstance(issue.get(field), (str, int))}
        sample.update(check=check, reason=message[:480], count=1)
        action = _native_geometry_fix(issue) or issue.get('next') or _PRESENTATION_DETAILS.get(message) or _CORRECTIONS.get(
            check, 'Use the listed check and the saved receipt to revise the affected input. '
                   'Resume the same step with its stated binding after the input changes.')
        if isinstance(action, str):
            sample['fix'] = action[:360]
        samples[key] = sample
    return list(samples.values())


def _findings(result):
    for field in ('issues', 'rejections', 'quality_findings'):
        for issue in result.get(field) or ():
            if isinstance(issue, dict):
                yield issue


def control_roles(row):
    """Normalize a validator finding. A requested role alone proves nothing about its peer."""
    if row.get('check') not in _CONTROL_CHECKS:
        return [], []
    required = row.get('required')
    verified = row.get('verified_roles')
    missing = [role for role in CONTROL_ROLES if isinstance(required, (list, tuple)) and role in required]
    passed = [role for role in CONTROL_ROLES if isinstance(verified, (list, tuple))
              and role in verified and role not in missing]
    if len(passed) == len(CONTROL_ROLES):
        # A rejected pair can never certify the joint effect.
        passed = []
    return missing or [role for role in CONTROL_ROLES if role not in passed], passed


_CONTROL_REMEDIES = {
    'repeated_binding': 'The counterfactual repeats the base or the other control.',
    'pair_format': 'Use one JSON object keyed by changed and invariant. Check duplicate keys and the target item ID.',
    'wrong_effect': 'The replay did not produce the required effect.',
    'measurement_format': 'Preserve the original unit scale, coordinate frame and axis order in both controls.',
    'oracle_mismatch': ('The submitted answer disagrees with the registered solver. Use an existing S4 item_id '
                        'or recompute the answer from the revised parameters and certified evidence.'),
    'scene_lineage': 'Select controls in the same approved scene lineage.',
    'derivation': ('Supply provenance.derivation as a replay object with the registered inputs, '
                   'or omit it when the accepted source supports automatic derivation.'),
    'evidence_format': 'Bind provenance.path to the native JSON evidence document. Put image files in media.',
    'observation_inputs': 'Index media and assets separately from zero. Keep every referenced public attachment.',
    'provenance': 'Verify provenance.task_id, provenance.revision (integer) and provenance.path against the accepted source.',
    'question_spec': 'A replay needs both parameters and question_spec objects from the bound observation.',
    'template_id': 'Use the same template_id as the frozen S4 item.',
    'source_item': 'Use a frozen S4 item_id with replay input or a path to its native record.',
    'role_mismatch': 'Match the intervention kind to the submitted role.',
    'intervention': 'Declare the changed inputs in intervention.parameters and explain intervention.reason.',
    'missing_record': 'Supply a source-bound replay record.',
    'source_validation': 'The submitted replay did not pass source validation. Check the item quality report.',
}


def _control_remedy(cause):
    code = cause.get('code')
    field = cause.get('field')
    if code == 'public_parameter' and isinstance(field, str) and re.fullmatch(r'parameters\.[A-Za-z_]\w{0,63}', field):
        name = field.partition('.')[2]
        reason = f'Bind {field} and question_spec.parameter_bindings.{name} to the same public value.'
        return reason, {'code': code, 'field': field}
    if not isinstance(code, str) or code not in _CONTROL_REMEDIES:
        code = 'source_validation'
    field = {'derivation': 'provenance.derivation', 'evidence_format': 'provenance.path',
             'observation_inputs': 'question_spec.observation_inputs'}.get(code)
    return _CONTROL_REMEDIES[code], {'code': code, **({'field': field} if field else {})}


def control_feedback(row):
    """Expose only current role failures. A rejected replacement may have a valid fallback."""
    if row.get('check') not in _CONTROL_CHECKS:
        return {}
    required, verified = control_roles(row)
    facts = {'required': required, **({'verified_roles': verified} if verified else {})}
    detail = row.get('issue')
    causes = row.get('role_diagnostics')
    if row.get('pair_conflict'):
        facts['pair_conflict'] = True
        reason = 'The controls repeat one another. Choose independent evidence or parameter bindings.'
    else:
        if not isinstance(causes, dict):
            if not isinstance(detail, str):
                return facts
            causes = prior_role_causes(detail)
        reasons, diagnostics = [], {}
        for role in required:
            cause = causes.get(role)
            if not isinstance(cause, dict):
                continue
            message, diagnostics[role] = _control_remedy(cause)
            reasons.append(f'Recheck {role}. {message}')
            if field := diagnostics[role].get('field'):
                facts.setdefault('field', field)
        if diagnostics:
            facts['role_diagnostics'] = diagnostics
            reason = ' '.join(reasons)
        elif causes or not isinstance(detail, str):
            reason = 'Supply source-bound records for ' + ' and '.join(required) + '.'
        else:
            reason, diagnostic = _control_remedy(control_cause(detail))
            if field := diagnostic.get('field'):
                facts['field'] = field
    return {**facts, 'issue': reason,
            'next': 'Keep three distinct bindings. With the original answer or actions, changed must fail '
                    'and invariant must succeed. Each role can use {"item_id":"<other frozen S4 item>"} or '
                    'a complete native replay. Save large changed/invariant pairs as a workspace JSON file. '
                    'Pass question_quality_controls={"<item_id>":{"path":"<pair.json>"}} inside bindings.'}


def _restore_quality_actions(result, findings):
    """Recover scoped corrections missing from earlier compact receipts."""
    report = result.get('item_quality')
    pending = {(row.get('item_id'), row.get('check')) for row in findings
               if (row.get('check') in ('item_presentation_rejected', 'review_finding')
                   or row.get('check') in _CONTROL_CHECKS)
               and not row.get('recovery') and not row.get('issue')}
    if not pending or not isinstance(report, str):
        return findings
    from storage.artifacts import read
    from storage.operation_outputs import physical_path

    try:
        audit = read(physical_path(report))
    except (ValueError, OSError):
        return findings
    if not isinstance(audit, dict) or not isinstance(audit.get('issues'), list):
        return findings
    actions = {}
    for row in audit['issues']:
        if not isinstance(row, dict):
            continue
        key = row.get('item_id'), row.get('check')
        if key not in pending:
            continue
        if choice_requires_question_revision(row):
            actions[key] = {'recovery': 'revise_question_evidence'}
        elif feedback := control_feedback(row):
            actions[key] = feedback
    return [{**row, **actions.get((row.get('item_id'), row.get('check')), {})} for row in findings]


def _shortfalls(result):
    shortfall = result.get('shortfall')
    if isinstance(shortfall, dict):
        return shortfall
    accepted = result.get('per_template') or {}
    requested = result.get('requested_per_template') or {}
    return {template: count - accepted.get(template, 0) for template, count in requested.items()
            if count > accepted.get(template, 0)}


def _task(step, operation, result, issues=(), *, source_step=None, binding=None):
    identifier = step['id']
    target = source_step or identifier
    task = {
        'id': f'{identifier}/{operation}',
        'step': identifier,
        'operation': operation,
        'target_step': target,
        'scope': {
            'items': sorted({row['item_id'] for row in issues if isinstance(row.get('item_id'), str)}),
            'rows': sorted({row['record'] for row in issues if type(row.get('record')) is int}),
            'groups': step.get('question_group_ids', []),
            'evidence_rows': sorted({row['evidence_row_id'] for row in issues
                                     if isinstance(row.get('evidence_row_id'), str)}),
            'missing': _shortfalls(result),
        },
        'checks': sorted({check for row in issues if isinstance(check := row.get('check') or row.get('reason'), str)}),
        'dependencies': [dict(row['dependency'], **{
            key: row[key] for key in ('item_id', 'record', 'evidence_row_id', 'template_id', 'slot_id')
            if row.get(key) is not None
        }) for row in issues if isinstance(row.get('dependency'), dict)],
        'required': {row['item_id']: row['required'] for row in issues
                     if isinstance(row.get('item_id'), str) and row.get('required')},
        'sources': {name: result[name] for name in (
            'evidence', 'accepted_collection', 'submitted_evidence', 'item_quality', 'dataset', 'report',
            'collection_path', 'annotations_path',
        ) if isinstance(result.get(name), str)},
        'completion': {'tool': 'benchforge_pipeline_run', 'binding': binding, 'step': target},
    }
    if operation == 'revise_question_evidence':
        task['completion']['value'] = (
            'Use the original S4 step and a new question_evidence JSONL beside the original ledger. '
            'Submit changed rows by unique question_id or (template_id, evidence_row_id). '
            'Use the complete ledger if identity or the original version is unavailable. Keep accepted S3 '
            'rows, update bindings and public facts together, then rerun the oracle and independent review.')
    if binding == 'question_evidence_by_step' and result.get('slot_reservations') and result.get('shortfall'):
        task['completion']['value'] = (
            'Submit local S4 rows with slot_id from scope.write_set and evidence_row_id or candidate_ref '
            'from the active S3 receipt. The framework keeps admitted rows and revalidates dependent groups.')
    if operation in ('repair_questions', 'revise_question_evidence', 'repair_item_presentation'):
        from pipelines.benchmark.execution.choice_revision import choice_revision_available

        if choice_revision_available(issues):
            task['completion']['automatic_bindings'] = {
                'replay_deficient_step': {'step': target, 'question_evidence': 'auto:choice'}}
            task['completion']['value'] = (
                'Run benchforge_pipeline_run with automatic_bindings as bindings to build a verified '
                'choice or ordered-sequence draft from frozen observations. Use the manual ledger if automatic checks fail.')
    if samples := correction_samples(issues):
        task['corrections'] = samples
    public_gaps = [row for row in issues if row.get('recovery') == 'bind_public_inputs']
    if public_gaps:
        task['completion']['measurement_work'] = {
            'count': len(public_gaps),
            'examples': [{key: row[key] for key in (
                'template_id', 'record', 'evidence_row_id', 'evidence_id', 'missing_roles') if key in row}
                for row in public_gaps[:8]],
            'actions': ['bind_public_inputs'],
        }
        task['completion']['value'] = (
            'Repair the missing public roles on the named rows in question_spec.observation_inputs. '
            'Keep the certified frames. Add grounded overlays in question_assets or bind supported '
            'automatic publication parameters. ' + task['completion'].get('value', ''))
    if operation == 'collect_evidence':
        task['dispatch'] = {'tool': 'benchforge_prepare', 'action': 'deficits'}
    if operation == 'supply_counterfactuals':
        # One item can have separate findings per role. Preserve both in stable order.
        required = defaultdict(set)
        verified = defaultdict(set)
        for row in issues:
            if isinstance(row.get('item_id'), str):
                missing, passed = control_roles(row)
                required[row['item_id']].update(missing)
                verified[row['item_id']].update(passed)
        task['required'] = {item: [role for role in CONTROL_ROLES if role in required[item]]
                            for item in task['scope']['items']}
        task['scope']['required_controls'] = task['required']
        retained = {item: sorted(roles - required[item]) for item, roles in verified.items() if roles - required[item]}
        if retained:
            task['scope']['verified_controls'] = retained
        task['completion'].update(
            key='item_id',
            value='Repair scope.required_controls under each item ID. Keep verified roles in the pair. '
                  'Use frozen S4 item references or native replays with parameters and question_spec. '
                  'For file inputs, submit the complete updated pair.',
        )
    return task


def _split_question_gaps(tasks, groups):
    """Only partition a shard deficit when distinct rejected rows account for it exactly."""
    total = tasks[0]['scope']['missing']
    for task in tasks:
        # The whole deficit remains in decision.question_shortfall. Repeating it
        # on each action tells the caller to refill the same positions twice.
        task['scope']['missing'] = {}
    owners = {}
    portions = [Counter() for _ in groups]
    for index, findings in enumerate(groups):
        for finding in findings:
            row, template = finding.get('record'), finding.get('template_id')
            if row is None and isinstance(finding.get('evidence_row_id'), str) and finding['evidence_row_id']:
                row = finding['evidence_row_id']
            elif type(row) is not int or row < 1:
                return
            if not isinstance(template, str) or template not in total:
                return
            if row in owners:
                if owners[row] != (index, template):
                    return
                continue
            owners[row] = (index, template)
            portions[index][template] += 1
    if sum(portions, Counter()) == total:
        for task, counts in zip(tasks, portions):
            task['scope']['missing'] = dict(counts)


def _collection_source(plan, question_step):
    """Only propose source replay for a single, unshared, frozen collection."""
    members = {entry['id']: entry for entry in (plan or {}).get('steps', [])}
    question = members.get(question_step, {})
    sources = binding_roots(question.get('arguments', {}).get('evidence'))
    if len(sources) != 1 or members.get(sources[0], {}).get('uses') not in COLLECTION_OPERATIONS:
        return None
    consumers = [entry for entry in members.values() if entry['uses'] == 'templates.produce'
                 and sources[0] in binding_roots(entry.get('arguments', {}))]
    return sources[0] if len(consumers) == 1 else None


# Only publish fixed field-level instructions. Raw diagnostics can include
# filenames, private answer data and other producer-only information.
_CANDIDATE_FIELDS = {
    'No question group is allocated to this template in this shard': (
        'question_group', 'The shard has no allocated question group for this template.',
        'Omit question_group on ungrouped rows. Use row_id for a local candidate identifier.'),
    'Source question_group must match exactly one allocated member': (
        'question_group', 'The group or member ID does not match its frozen allocation.',
        'Use the exact allocated group id and member_id for this template. Omit question_group on ungrouped rows.'),
    'Source question_group requires the planned id and member_id': (
        'question_group', 'The group binding does not identify a planned member.',
        'Use the frozen question_group.id and question_group.member_id pair from this shard. '
        'Omit question_group if the plan assigns no group to the row.'),
    'Public media must be a supported image or video, not a private source file': (
        'media', 'The supplied media is not a public image or video.',
        'Use accepted RGB or registered video references as media. Keep author-only evidence out of public inputs.'),

    'Observation provenance requires task_id and revision, which must be a nonnegative integer': (
        'provenance', 'Missing or invalid scene identity.',
        'Set provenance.task_id to the accepted S2 task ID and provenance.revision to its nonnegative '
        'integer revision. A nested observation or an unrelated run ID does not supply these fields.'),
    'Observation references a scene outside the accepted S2 revisions': (
        'provenance', 'The scene and revision are outside the accepted selection.',
        'Select the exact task_id and revision pair from the accepted scene receipts.'),
    'Observation provenance has an unsupported source kind. Use provenance.kind from '
    'the accepted receipt: simulation, program or official. Keep its task_id and revision.': (
        'provenance.kind', 'Unsupported evidence source kind.',
        'Copy provenance.kind from the accepted receipt (simulation, program or official). '
        'Keep the view modality separate from the source kind.'),
    'The index needs an approved public capture or a complete retained frame reference. '
    'Use media with exact accepted RGB paths, view_index for one static view, '
    'an ordered view_indices list for multiple static views, or a complete retained_frames list.': (
        'view_indices', 'The row has no resolvable public view or retained frame.',
        'For static captures use top-level view_index or ordered view_indices, not nested provenance.observations. '
        'For trajectories use complete registered retained_frames. Preserve the approved source.'),
    'Capture index media must be a list of file paths': (
        'media', 'Invalid media list.',
        'Supply an ordered array of accepted file paths. For indexed static RGB omit media and use '
        'view_index or view_indices.'),
    'view_indices must contain distinct nonnegative accepted static view indices': (
        'view_indices', 'Invalid ordered view selection.',
        'Use a nonempty array of distinct nonnegative integer indices from the accepted capture.'),
    'Conflicting single-view and ordered static view declarations': (
        'view_indices', 'The single and ordered view declarations conflict.',
        'For multiple static views use only view_indices in display order. Remove conflicting single-view references.'),
    'Episode frame index requires complete references to its registered native episode': (
        'retained_frames', 'Incomplete native frame references.',
        'Bind the registered episode and its ordered batch_id, job_id and view_id tuples from the frame receipts.'),
}


def _candidate_findings(result):
    # Keep reserved candidates out of acceptance and expose only public repair
    # instructions. Diagnostics can contain private oracle output and file paths.
    for row in (result.get('candidate_pool') or {}).get('diagnostics', ()):
        if not isinstance(row, dict):
            continue
        check = row.get('check')
        if check not in _CORRECTIONS and check != 'native_episode':
            check = 'collected_observation'
        message = 'Candidate failed ' + check
        fix = _CORRECTIONS.get(check, 'Use a registered native episode and its complete retained frame references.')
        detail = row.get('issue')
        field = None
        if check == 'query_truth_feasibility' and (geometry_fix := _native_geometry_fix(row)):
            field = 'provenance'
            message = 'The accepted revision lacks the native geometry required by this oracle.'
            fix = geometry_fix
        elif (check == 'query_truth_feasibility' and isinstance(detail, str)
              and detail.startswith('This query needs the accepted native USD from the same capture revision')):
            field = 'provenance'
            message = 'The accepted revision lacks the native geometry required by this oracle.'
            fix = ('Use item supply to select a compatible revision with registered native geometry and evidence. '
                   'If insufficient, revise the plan within the user contract.')
        elif (check == 'native_episode' and isinstance(detail, str)
              and detail.startswith('Set provenance.native_episode_id to the registered episode')):
            field = 'provenance.native_episode_id'
            message = 'The observation lacks a registered native episode for its scene revision.'
            fix = ('Use the episode returned by collect_trajectories, or register completed jobs first. '
                   'Copy the episode ID and retained frames from that receipt, keeping its task_id and revision.')
        elif (check == 'native_episode' and isinstance(detail, str)
              and 'needs frozen public parameters and executed movement through STOP' in detail):
            field = 'native_episode_id'
            message = 'The required executed navigation episode is missing.'
            fix = ('Use navigation preflight, launch and collect. When HISTORY_REGISTERED is returned, '
                   'continue with the supplied second launch. Bind the resulting s3_collection.evidence, '
                   'including its parameters and provenance.derivation.')
        elif check == 'collected_observation' and isinstance(detail, str):
            if hint := _CANDIDATE_FIELDS.get(detail):
                field, message, fix = hint
            elif detail.startswith('No certified retained frame matches the declared batch, job and view IDs.'):
                field = 'retained_frames'
                message = 'The supplied frame identity is absent from the registered capture.'
                fix = ('Use batch_id, job_id and view_id from the same native receipt. For static RGB '
                       'use ordered view_indices and omit retained_frames when the template allows static inputs.')
            elif detail.startswith('Public media entry ') and ' is not an accepted capture RGB.' in detail:
                field = 'media'
                message = 'Media does not match the approved capture.'
                fix = ('For static RGB use accepted view_index or ordered view_indices without media. '
                       'For a trajectory bind the registered frames. Put derived overlays in separately declared public assets.')
            elif detail.startswith('Duplicate observation cannot fill another collection slot.'):
                check = 'duplicate_observation'
                message = 'A different slot already uses this observation.'
                fix = _CORRECTIONS[check]
        if row.get('issue') == 'A sensor-only capture index requires an explicit public registered sensor observation':
            message = 'Empty media without a certified public sensor observation.'
            fix = ('For static RGB, omit media and supply view_index or ordered view_indices with '
                   'provenance.task_id and revision. For sensor data, bind registered episode assets.')
        yield {'record': row.get('record'), 'template_id': row.get('template_id'),
               **({'field': field} if field else {}), 'check': check, 'issue': message, 'next': fix}


def awaits_external_input(step, result):
    """A capture or external service can change its receipt without a new submission."""
    return bool((awaits_job(step) and not result.get('missing_binding')) or result.get('pending_runs')
                or result.get('wait_for') not in (None, 'input_revision'))


def step_tasks(step, result, *, plan=None):
    """Return work whose outputs can be submitted through existing pipeline bindings."""
    if (result.get('repair_stalled') or awaits_external_input(step, result)
            or result.get('state') not in ('needs_evidence', 'needs_input', 'check_failed')):
        return []
    operation = step['uses']
    missing = result.get('missing_binding')
    if isinstance(missing, str) and missing.startswith('$inputs.') and missing[8:]:
        return [_task(step, 'supply_binding', result, binding=missing[8:])]
    findings = list(_findings(result))
    if not findings and isinstance(result.get('issue'), str) and result['issue'].strip():
        if operation in COLLECTION_OPERATIONS:
            findings = [{'check': 'observation_source', 'issue': result['issue']}]
        elif operation == 'templates.produce' and not result.get('authoring_required') and not missing:
            return [_task(step, 'repair_questions', result, [{'check': 'question_and_answer', 'issue': result['issue']}],
                          binding='question_evidence_by_step')]
    if operation in COLLECTION_OPERATIONS:
        findings.extend(_candidate_findings(result))
        if not (findings or result.get('shortfall') or result.get('required_items')
                or result.get('state') == 'needs_evidence' and result.get('stage') == 'S3'):
            return []
        return [_task(step, 'collect_evidence', result, findings, binding='evidence_by_step')]
    if operation == 'templates.produce':
        collisions = [row for row in findings if row.get('check') == 'duplicate_observation']
        if collisions and (source := _collection_source(plan, step['id'])):
            task = _task(step, 'replace_collection_evidence', result, collisions,
                         source_step=source, binding='replay_deficient_step')
            task['completion'].update(requires=['evidence'], value=(
                'Submit one replacement per conflicting S3 observation in frozen ledger order, or the '
                'complete corrected S3 ledger. Rebind S4 to the newly certified rows.'))
            return [task]
        if result.get('question_collection') and findings and any(
                str(row.get('check', '')).startswith('duplicate_') for row in findings):
            return [_task(step, 'repair_questions', result, findings, binding='question_evidence_by_step')]
        if any(choice_requires_question_revision(row) for row in findings):
            return [_task(step, 'repair_questions', result, findings, binding='question_evidence_by_step')]
        if ((result.get('recovery') or {}).get('binding') == 'item_repairs'
                or not (result.get('accepted_collection') or result.get('authoring_required'))):
            rejected = [row for row in result.get('rejections') or ()
                        if isinstance(row, dict) and row.get('reason') == 'question_evidence_rejected'
                        and row.get('item_id')]
            if rejected:
                return [_task(step, 'repair_item_presentation', result, rejected, binding='item_repairs')]
            return []
        if result.get('authoring_required'):
            return [_task(step, 'author_questions', result, binding='question_evidence_by_step')]
        missing_dependencies = [row for row in findings if isinstance(row.get('dependency'), dict)]
        repairs = [row for row in findings if not isinstance(row.get('dependency'), dict) and
                   ((row.get('check') or row.get('reason')) in _QUESTION_CHECKS or
                    any(row.get(key) is not None for key in ('item_id', 'record', 'evidence_row_id')))]
        tasks = []
        if missing_dependencies:
            task = _task(step, 'resolve_question_evidence', result, missing_dependencies,
                         binding='question_evidence_by_step')
            sources = binding_roots(step.get('arguments', {}).get('evidence'))
            source = _collection_source(plan, step['id'])
            if plan is None and len(sources) == 1:
                source = next(iter(sources))
            if source:
                task['source_replacement'] = {
                    'tool': 'benchforge_pipeline_run', 'binding': 'replay_deficient_step',
                    'step': source, 'requires': ['evidence'],
                }
                for sample in task.get('corrections', []):
                    sample['fix'] = (
                        'Use a supported accepted observation. If new evidence is required, submit '
                        f'bindings.replay_deficient_step with step={source} and evidence pointing to the '
                        'complete revised S3 ledger. Preserve valid rows, then bind S4 to the accepted media.')
            tasks.append(task)
        if repairs or not tasks and result.get('shortfall'):
            tasks.append(_task(step, 'repair_questions', result, repairs, binding='question_evidence_by_step'))
        if missing_dependencies and repairs:
            _split_question_gaps(tasks, (missing_dependencies, repairs))
        return tasks
    if operation != 'data.package':
        return []
    return _package_tasks(step, result, findings, plan)


def package_action(result, row):
    """Classify the validated finding before offering another attempt on its binding."""
    check = row.get('check')
    if row.get('recovery') == 'replay_certified_s4':
        return 'replay_questions', 'replay_deficient_step'
    if (row.get('recovery') == 'revise_question_evidence' or choice_requires_question_revision(row)
            or review_requires_evidence_repair(row)
            or (check in ('program_check', 'public_binding') and result.get('item_quality'))):
        return 'revise_question_evidence', 'replay_deficient_step'
    if check in ('source_receipt', 'scene_quota') and result.get('item_quality'):
        return 'replace_collection_evidence', 'replay_deficient_step'
    if check in _CONTROL_CHECKS:
        return 'supply_counterfactuals', 'question_quality_controls'
    if check in _PRESENTATION_CHECKS and row.get('item_id'):
        return 'repair_item_presentation', 'item_repairs'


def _exhausted_reviews(state, result):
    """Only the matching DSH queue and public packet can signal an exhausted review.

    This is a scheduling hint. The upstream writer still checks the committed
    quality report and the signed slot map. No queue event is a passing proof.
    """
    import json
    from pathlib import Path
    from storage.artifacts import read
    from storage.operation_outputs import logical_path

    if not (state.get('run_path') and state.get('source_plan') and result.get('item_quality')):
        return []
    run = logical_path(state['run_path'])
    queue = run / '.benchforge-s5-review-queue.json'
    try:
        if queue.is_symlink() or not queue.is_file():
            return []
        saved = read(queue)
        if (not isinstance(saved, dict) or saved.get('schema') != 'benchforge.s5-review-queue/v1'
                or json.loads(saved['targetKey']) != {'run': str(run), 'plan': str(logical_path(state['source_plan']))}):
            return []
        report = logical_path(result['item_quality'])
        stat = report.stat()
        revision = f'{stat.st_mtime_ns}:{stat.st_size}'
        exhausted = set()
        for key, job in saved['jobs']:
            if job.get('reportRevision') != revision:
                continue
            if (job.get('state') == 'review_retry_exhausted' or
                    job.get('state') in ('review_missing', 'review_format_invalid') and job.get('exhausted') is True):
                packet = json.loads(key)
                exhausted.add((packet['dataset'], packet['item_id'], packet.get('omit')))
        if not exhausted:
            return []
        routes = result.get('item_review_datasets') or {}
        failed = []
        for issue in read(report)['issues']:
            if issue.get('check') != 'independent_review':
                continue
            item = issue['item_id']
            dataset = str(logical_path(Path(routes.get(item) or result['dataset'])))
            for label in issue.get('required', ()):
                omit = None if label == 'full' else int(str(label).removeprefix('omit:'))
                if (dataset, item, omit) in exhausted:
                    failed.append({**issue, 'recovery': 'revise_question_evidence'})
                    break
        return failed
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Missing/partial notifications leave the independent review pending.
        return []


def _package_tasks(step, result, findings, plan):
    """Resolve S5 findings to the narrowest authorized upstream input."""
    roots = binding_roots(step.get('arguments', {}).get('dataset'))
    if len(roots) != 1:
        return []
    source_step = next(iter(roots))
    classified = defaultdict(list)
    exhausted = {tuple(pair) for pair in result.get('exhausted_repairs', ())}
    upstream = {tuple(pair) for pair in result.get('upstream_repairs', ())}
    for row in _restore_quality_actions(result, findings):
        pair = row.get('item_id'), row.get('check')
        if pair in exhausted:
            if (pair in upstream and plan and plan.get('measurement_slots') and
                    (row.get('check') in _CONTROL_CHECKS or review_requires_evidence_repair(row)
                     or row.get('check') in ('blind_answer_disagreement', 'independent_review'))):
                classified['revise_question_evidence', 'replay_deficient_step'].append(row)
            continue
        if action := package_action(result, row):
            classified[action].append(row)
    # Source revalidation supersedes presentation-only edits for the same item.
    revision = ('revise_question_evidence', 'replay_deficient_step')
    presentation = ('repair_item_presentation', 'item_repairs')
    if revision in classified and presentation in classified:
        revised_items = {row.get('item_id') for row in classified[revision]}
        retained = [row for row in classified.pop(presentation) if row.get('item_id') not in revised_items]
        if retained:
            classified[presentation] = retained
    tasks = []
    for (kind, binding), issues in sorted(classified.items()):
        target = source_step
        if kind == 'replace_collection_evidence':
            target = _collection_source(plan, source_step)
            if target is None:
                continue
        task = _task(step, kind, result, issues, source_step=target, binding=binding)
        if kind == 'replace_collection_evidence':
            task['completion']['requires'] = ['evidence']
        elif kind == 'revise_question_evidence':
            task['completion']['requires'] = ['question_evidence']
        tasks.append(task)
    return tasks


def _quality_routes(task, plan, state):
    """Offer scoped alternatives to a local repair on a frozen question shard."""
    eligible = _CONTROL_CHECKS | {'blind_answer_disagreement', 'independent_review'}
    if task['operation'] == 'revise_question_evidence':
        eligible = eligible | {'review_finding'}
    if not eligible.intersection(task['checks']) or not task['scope']['items']:
        return
    question = task['target_step']
    receipt = state.get('steps', {}).get(question, {})
    product = receipt.get('result') or {}
    revision = (product.get('production_binding') or {}).get('revision')
    if receipt.get('state') != 'completed' or not revision:
        return
    task['scope']['binding_revision'] = revision
    if not plan.get('measurement_slots') or not plan.get('assessment'):
        return
    source = _collection_source(plan, question)
    routes = [('revise_question_evidence', question, 'question_evidence')]
    if source and state['steps'].get(source, {}).get('state') == 'completed':
        routes.append(('replace_collection_evidence', source, 'evidence'))
    task['completion']['alternatives'] = [
        {'operation': operation, 'tool': 'benchforge_pipeline_run', 'binding': 'replay_deficient_step',
         'step': step, 'requires': [field], 'items': task['scope']['items']}
        for operation, step, field in routes]


def _collection_preview(task, plan, state):
    """Build a preflight request from approved scene versions in the active collection."""
    from capabilities.scene_library.operation_access import TRAJECTORY_OPERATIONS, missing_operations

    missing = task['scope']['missing']
    if len(missing) != 1:
        return
    template = next(iter(missing))
    supply = (plan.get('evidence_supply') or {}).get(template) or {}
    program = supply.get('answer_program')
    if program in ('c15-t01/v1', 'c15-t02/v1', 'c15-t03/v1'):
        from pipelines.benchmark.execution.camera_pairs import unique_camera_tracks

        motion = {'c15-t01/v1': 'pure translation without rotation',
                  'c15-t02/v1': 'a single rotation with fixed optical center',
                  'c15-t03/v1': 'dominant translation plus yaw about starting camera +Y without pitch or roll'}
        unit = ('Use a distinct trajectory ID for each item. '
                if unique_camera_tracks(plan.get('assessment') or {}) else '')
        task['completion']['value'] = (
            f"Keep accepted rows and fill {missing[template]} observations of {motion[program]}. " + unit +
            'Use registered native RGB pairs first. For missing tracks save approved camera plans, '
            'then invoke benchforge.prepare_trajectory_batch with request.routes containing up to eight '
            'independent {request_id, plan_path} entries. Optional validate_only:true checks all drafts '
            'in one call. Launch the returned eligible routes. Reuse stable IDs when resuming. '
            'Use camera_collection directly when the host reports completed camera tracks. '
            'Submit an array of {task_id, revision, native_episode_ids:[...]} groups or new JSONL paths '
            'for this step in bindings.evidence_by_step. S3 finds ordered pairs from authorized recordings, '
            'merges prior observations and verifies each source.')
        return
    body_motion = (supply.get('motion_source') == 'body' and supply.get('registered_trajectory')
                   and not supply.get('interactive_episode') and not supply.get('robot_locomotion'))
    if not body_motion and program not in ('c77-t01/v1', 'c77-t02/v1', 'c77-t03/v1'):
        return
    covered = {}
    for prior in state.get('steps', {}).values():
        for tid, scene, revision, body, category in (prior.get('result') or {}).get('navigation_targets', ()):
            if tid == template:
                covered.setdefault((scene, revision), set()).add((body, category))
    sources = {}
    for step in plan['steps']:
        if step.get('uses') != 'scene.acceptance':
            continue
        result = state.get('steps', {}).get(step['id'], {}).get('result') or {}
        for source in result.get('scenes') or ():
            if missing_operations(source, TRAJECTORY_OPERATIONS):
                continue
            if source.get('state') == 'accepted' and isinstance(source.get('task_id'), str) and type(source.get('revision')) is int:
                key = source['task_id'], source['revision']
                entry = {'task_id': key[0], 'revision': key[1]}
                if not body_motion and key in covered:
                    entry['exclude_targets'] = [list(pair) for pair in sorted(covered[key])]
                sources[key] = entry
    candidates = sorted(sources.values(), key=lambda row: len(row.get('exclude_targets', ())))
    if body_motion:
        completion = task['completion']
        from capabilities.task_catalog.execution_support import BODY_TRACK_MINIMUM

        minimum = supply.get('minimum_body_tracks') or BODY_TRACK_MINIMUM.get(template)
        inventory = (plan.get('item_supply') or {}).get('per_template', {}).get(template, {})
        probes = {(row['task_id'], row['revision']): row['state']
                  for row in inventory.get('motion_sources', ())}
        candidates = [row for row in candidates
                      if probes.get((row['task_id'], row['revision'])) != 'no_draft']
        candidates.sort(key=lambda row: probes.get((row['task_id'], row['revision'])) != 'draft_available')
        previews = [
            {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
             'request': {'body_preview': {'candidates': candidates[i:i+8],
                                          **({'references': minimum > 1} if minimum else {}),
                                          'batch_size': min(8, missing[template])}}}
            for i in range(0, len(candidates), 8)]
        if previews:
            completion['preflight'] = previews[0]
            if len(previews) > 1:
                completion['additional_preflights'] = previews[1:]
        if not previews and probes:
            completion['motion_route_required'] = True
            completion['value'] = (
                'The approved roster has no automatic motion draft. Reuse compatible registered recordings, '
                'validate a different authored route, or revise the plan within the contract and obtain S2 '
                'acceptance before launching a replacement source.')
            return
        track_rule = (f'Keep at least {minimum} distinct measured bodies across every public frame. '
                      if minimum else '')
        completion['value'] = (
            f"Collect {missing[template]} independent native body recordings. {supply.get('inputs', '')} "
            f'{track_rule}'
            'Reuse registered episodes first. For fixed-camera motion try preflight, then launch compatible '
            'routes and resume with the same request IDs. '
            'Use next_offset for more drafts. Author different routes as needed. If no drafts fit, check other '
            'approved scenes and revise the execution plan within the user contract. Static views cannot '
            'prove motion. Submit body_collection groups [{task_id, revision, native_episode_ids:[...]}] '
            'or JSONL paths in bindings.evidence_by_step.')
        return
    if candidates:
        def preflight(batch):
            return {'action': 'collect_trajectories', 'request': {'validate_only': True,
                    'navigation_preview': {'template_id': program.split('/')[0].upper(),
                                           'discover': True, 'batch_size': min(4, missing[template]), 'candidates': batch}}}

        completion = task['completion']
        completion['preflight'] = preflight(candidates[:8])
        completion['dispatch_batch'] = {
            'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
            'request': {'navigation_preview': completion['preflight']['request']['navigation_preview']},
        }
        completion['value'] = (
            'Use dispatch_batch to start compatible independent routes together. Resume the same batch '
            'for unfinished routes. Submit the new s3_collection.evidence paths as an array for this '
            'step in bindings.evidence_by_step. S3 merges earlier candidates and verifies every trajectory.')
        if len(candidates) > 8:
            task['completion']['additional_preflights'] = [
                preflight(candidates[i:i+8]) for i in range(8, len(candidates), 8)]


def scoped_step_tasks(step, result, plan, state, documents):
    """Use the same verified work scope on the step receipt and the decision."""
    from pipelines.benchmark.execution.delivery_contract import prior_allocation_conflicts
    from pipelines.benchmark.execution.targeted_replay import frozen_track_deficits, source_repair_scope

    stalled = result.get('repair_stalled')
    pinned, replaceable = set(), []
    if awaits_external_input(step, result):
        return []
    if isinstance(stalled, dict) and stalled.get('reroute_available') is False and not stalled.get('next_source'):
        return []
    if (step['uses'] == 'templates.produce' and result.get('state') in ('needs_input', 'needs_evidence')
            and (source := _collection_source(plan, step['id']))):
        parent = state['steps'].get(source, {})
        pinned, replaceable = source_repair_scope(plan, step['id'], parent, result, documents)
        defects = frozen_track_deficits(plan, parent.get('result') or {}, result)
        if not defects:
            defects = [row for row in result.get('issues') or () if isinstance(row, dict)
                       and requires_source_change(row.get('dependency') or {})]
        defects = [row for row in defects if row.get('evidence_row_id') not in pinned]
        if defects:
            task = _task(step, 'replace_collection_evidence', result, defects,
                         source_step=source, binding='replay_deficient_step')
            _collection_preview(task, plan, state)
            need = 'Select an approved observation satisfying each listed source requirement. '
            if any(row['dependency']['kind'] == 'native_body_tracks' for row in defects):
                need += 'Use reference_body_paths for synchronized measurements of the missing bodies. '
            task['completion'].update(
                requires=['evidence'], value=need + 'Replace only the affected observations. When scope.write_set '
                'and scope.evidence_rows are present, submit changed rows with replaces_evidence_row_id. '
                'Otherwise supply the complete corrected S3 JSONL through replay_deficient_step.evidence.')
            return [task]
    if result.get('state') == 'needs_plan_revision' and result.get('evidence_deficits'):
        task = _task(step, 'revise_execution_plan', result, binding='request_path')
        inventory = (plan.get('item_supply') or {}).get('per_template', {})
        task['scope']['missing'] = {tid: inventory.get(tid, {}).get('required_items', 1)
                                    for tid in result['evidence_deficits']}
        task['completion'].update(tool='benchforge_pipeline_plan', value=result['issue'] + '. ' + result['next'])
        return [task]
    if stalled:
        # A rejected draft can exhaust its own retries while another acquisition
        # route is still open. Escalate once per unchanged recovery scope.
        findings = list(_findings(result))
        if (isinstance(stalled, dict) and (plan.get('evidence_supply') or step['uses'] == 'data.package')
                and (findings or result.get('issue') or _shortfalls(result))):
            if step['uses'] == 'data.package' and result.get('state') in ('needs_input', 'needs_evidence'):
                repairs = _package_tasks(step, result, findings, plan)
                if repairs:
                    for repair in repairs:
                        completion = repair['completion']
                        completion.pop('automatic_bindings', None)
                        completion['value'] = (
                            'Use a different repair on the listed items only. Keep the accepted work and '
                            'submit through this binding. Repeating the rejected input will end this path. '
                            + completion.get('value', '')).strip()
                    return repairs
            reason = result.get('issue') or next((row.get('issue') for row in findings if row.get('issue')),
                                                 'The current evidence does not fill the remaining quota.')
            # A frozen run can change its execution strategy through a shard
            # binding. A new S1 request would try to replace the user contract.
            if step['uses'] in COLLECTION_OPERATIONS:
                task = _task(step, 'revise_execution_plan', result, findings, binding='evidence_by_step')
                task['completion']['value'] = (
                    'Choose a different authorized scene, view or trajectory for the missing slots. '
                    'Keep certified rows. Submit new paths in bindings.evidence_by_step.')
            elif step['uses'] == 'templates.produce':
                task = _task(step, 'revise_execution_plan', result, findings, binding='question_evidence_by_step')
                task['completion']['value'] = (
                    f'Pilot a different binding on a rejected row. Preserve accepted rows and submit the '
                    f'corrected ledger through bindings.question_evidence_by_step[{step["id"]}].')
                if (replaceable or
                        any((row.get('dependency') or row.get('check') == 'duplicate_observation')
                            and row.get('evidence_row_id') not in pinned for row in findings) or
                        (result.get('selection_witness') or {}).get('deficits')):
                    source = _collection_source(plan, step['id'])
                    if source and state['steps'].get(source, {}).get('state') == 'completed':
                        task['source_replacement'] = {
                            'tool': 'benchforge_pipeline_run', 'binding': 'replay_deficient_step',
                            'step': source, 'requires': ['evidence']}
                        if any('slot_id' not in row for row in replaceable):
                            task['scope']['candidate_sources'] = [
                                {key: row[key] for key in ('template_id', 'evidence_row_id', 'evidence_id')}
                                for row in replaceable if 'slot_id' not in row]
                            task['scope']['evidence_rows'] = sorted({row['evidence_row_id'] for row in replaceable})
                            task['completion']['value'] += (
                                ' A rejected draft shares an admitted observation. Choose from the unpinned '
                                'certified rows in scope.evidence_rows. These are candidates in no slot order.')
                        task['completion']['value'] += (
                            f' For a source deficit use bindings.replay_deficient_step with step={source} '
                            'and evidence pointing to the corrected S3 ledger. For a scoped replacement supply '
                            'replaces_evidence_row_id for each changed row. Keep the measurement fixed.')
            else:
                return []
            task['completion']['value'] += ' Keep measurement and quality fixed. Finding: ' + str(reason)[:240]
            return [task]
        return []
    if step['uses'] in COLLECTION_OPERATIONS and result.get('state') in ('needs_evidence', 'needs_plan_revision'):
        from pipelines.benchmark.execution.source_collection import closed_attribute_shortage

        scenes = next((state.get('steps', {}).get(row['id'], {}).get('result')
                       for row in plan['steps'] if row.get('uses') == 'scene.acceptance'), None)
        environment = {'inputs': plan.get('inputs', {}), 'accepted_scenes': scenes}
        findings = list(_findings(result))
        for row in (result.get('candidate_pool') or {}).get('diagnostics') or ():
            if isinstance(row, dict) and requires_source_change(row.get('dependency') or {}):
                findings.append({k: row[k] for k in ('template_id', 'check', 'record', 'dependency') if k in row})
        shortage = closed_attribute_shortage(environment, findings, _shortfalls(result))
        if shortage:
            task = _task(step, 'revise_execution_plan', result, findings, binding='request_path')
            task['completion'].update(
                tool='benchforge_pipeline_plan',
                value=f'No accepted source supplies {shortage}. Stop recapturing these assets. '
                      'Validate an execution repair within the approved selection and measurement contract. '
                      'Keep quantity and capability. If the contract has no compatible source or '
                      'alternative, report the exact prerequisite and stop this path.')
            return [task]
    if conflicts := prior_allocation_conflicts(plan, state, step, result):
        result = {**result, 'issues': conflicts, 'shortfall': dict(Counter(
            {row.get('item_id') or row['record']: row['template_id'] for row in conflicts}.values()))}
    pending = step_tasks(step, result, plan=plan)
    if len(pending) != 1 or pending[0]['operation'] != 'repair_questions' or not result.get('shortfall'):
        return pending
    source = _collection_source(plan, step['id'])
    parent = state['steps'].get(source, {})
    if parent.get('state') != 'completed':
        return pending
    from pipelines.benchmark.execution.native_draft import partial_bindings, unbound_findings

    proof, missing = partial_bindings(result, parent.get('result') or {}, documents)
    if not missing:
        return pending
    findings = unbound_findings(missing)
    if any('dependency' in row for row in findings):
        return step_tasks(step, {**proof, 'issues': findings}, plan=plan)
    if proof is not result:
        # An actionable error in the new draft takes precedence unless the
        # retained submission proves a missing upstream dependency.
        return pending
    pending[0]['scope']['evidence_rows'] = [row['row_id'] for row in missing]
    if not proof.get('slot_reservations'):
        pending[0]['completion']['value'] = (
            'Keep all admitted rows. Author only the listed missing evidence_row_id values, '
            'then submit the complete ledger in question_evidence_by_step.')
    return pending


def _collection_recovery(task, plan, state, result):
    """Keep recovery in sync with the source set and the candidate lane enforced on submit."""
    _collection_preview(task, plan, state)
    completion = task['completion']
    pool = result.get('candidate_pool') or {}
    progress = (state.get('candidate_progress') or {}).get(task['target_step']) or pool
    notes = []
    if progress.get('stopped') and progress.get('lane') == 'fallback':
        completion['submission'] = 'complete_ledger'
        notes.append('Incremental attempts paused. Preflight one complete corrected JSONL ledger for this '
                     'step including prior certified rows. Submit its path as a string, not an array.')
    findings = [*_findings(result), *(pool.get('diagnostics') or ())]
    deficits = [row for row in findings if isinstance(row, dict)
                and requires_source_change(row.get('dependency') or {})]
    if deficits:
        completion['measurement_work'] = {
            'count': len(deficits), 'actions': ['replace_collection_evidence'],
            'examples': [{key: row[key] for key in ('template_id', 'record', 'dependency') if key in row}
                         for row in deficits[:8]],
        }
        notes.append('The listed sources lack required physical facts. Preserve admitted rows and '
                     'choose other accepted observations or collect the missing facts within the contract.')
    if any(isinstance(row, dict) and row.get('issue') == 'Observation references a scene outside the accepted S2 revisions'
           for row in findings):
        sources = [dict(task_id=row['task_id'], revision=row['revision'])
                   for spec in plan['steps'] if spec.get('uses') == 'scene.acceptance'
                   for row in (state['steps'].get(spec['id'], {}).get('result') or {}).get('scene_sources', [])
                   if isinstance(row.get('task_id'), str) and type(row.get('revision')) is int]
        if sources:
            completion['accepted_sources'] = sources
        notes.append('Check the S2 accepted task_id and revision before capture. A library selection alone '
                     'does not admit a source. Keep each episode bound to its original revision. '
                     'Use an admitted source or obtain a compatible plan repair and S2 acceptance first.')
    if notes:
        if completion.get('submission') == 'complete_ledger' and not completion.get('motion_route_required'):
            # Preview requests remain useful, but their ordinary incremental submission text is invalid.
            completion.pop('value', None)
        completion['value'] = ' '.join(notes + [completion.get('value', '')]).strip()


def _measurement_work(task, step, state):
    """Expose source options on repairs without replacing a more recent S4 finding."""
    completion = task['completion']
    rows = set(task['scope']['evidence_rows'])
    initial = task['operation'] == 'author_questions'
    if 'measurement_work' in completion or not initial and not rows:
        return
    sources = binding_roots(step.get('arguments', {}).get('evidence'))
    if len(sources) != 1:
        return
    source = state.get('steps', {}).get(sources[0], {})
    if source.get('state') != 'completed':
        return
    result = source.get('result') or {}
    proof = result.get('measurement_feasibility') or {}
    templates = task['scope']['missing']
    groups = step.get('question_group_ids')
    pending = [row for row in proof.get('rows', ())
               if (row['status'] == 'pending' if initial else row.get('source_options'))
               and (not rows or row['evidence_row_id'] in rows)
               and (not templates or row['template_id'] in templates)
               and (groups is None or row.get('group_id') in groups)]
    if not pending:
        return
    if not initial:
        completion['measurement_work'] = {
            'count': len(pending), 'actions': ['check_source_bindings'],
            'examples': [{key: row[key] for key in ('template_id', 'evidence_row_id', 'source_options')}
                         for row in pending[:8]],
            'evidence': result.get('evidence'), 'collection_revision': result.get('collection_revision'),
        }
        return
    actions = sorted({action for row in pending for action in row['pending']})
    completion['measurement_work'] = {
        'count': len(pending), 'examples': pending[:8], 'actions': actions,
        'evidence': result.get('evidence'), 'collection_revision': result.get('collection_revision'),
    }
    notes = ['Read _observation_admission.measurement_feasibility on each frozen row. '
             'Use its row_id as evidence_row_id or its evidence_id as candidate_ref. '
             'For static RGB use source=media with camera_index from the capture to derive the local index. '
             'Choose observations within the planned quotas.']
    if any(row.get('source_options') for row in pending):
        notes.append('source_options lists examples on these exact views. Use the certified values '
                     'for the selected view or choose another verified binding.')
    if all('native_question' not in row.get('authoring_modes', ()) for row in pending):
        notes.append('Use authored mode. Omit native_question and provide question_spec for each row.')
    else:
        notes.append('Use native_question=true only on rows listing that authoring mode. '
                     'Authored mode remains available on every row.')
    if 'bind_parameters' in actions:
        notes.append('Complete missing_parameters using the certified targets and public parameter bindings.')
    if 'revise_query' in actions:
        notes.append('Use query_revision.next to replace the failed draft parameters. '
                     'Replay the corrected measurement on the accepted row or select another allowed source.')
    if 'bind_public_inputs' in actions:
        notes.append('Bind missing_roles in question_spec.observation_inputs. Use verified automatic '
                     'publication or attach source-grounded evidence in question_assets.')
    if 'verify_oracle' in actions:
        notes.append('Use derive_answer=true with the certified oracle or bind an independently replayable answer.')
    completion['value'] = ' '.join(notes + [completion.get('value', '')]).strip()


def _question_requirements(task, plan):
    """Keep the frozen input recipe visible when a repair becomes a plan revision."""
    from capabilities.dataset_authoring.observation_inputs import REPRESENTATIONS

    missing = task['scope']['missing']
    if not missing:
        return
    completion = task['completion']
    requirements = plan.get('evidence_supply') or {}
    public = {tid: requirements[tid]['public_inputs'] for tid in missing
              if requirements.get(tid, {}).get('public_inputs')}
    if public or 'public_observation' in task['checks']:
        completion['observation_inputs'] = {'representations': list(REPRESENTATIONS), 'templates': public}
        hint = ('question_spec.observation_inputs: use a label and zero-based index in media or assets. '
                'Use representation=image for images. Public JSON assets use ' + ', '.join(REPRESENTATIONS[1:])
                + ' according to their format. ')
        if len(missing) == 1 and public:
            roles = next(iter(public.values()))
            hint += ('Required roles: ' + (', '.join(roles['required_roles']) or 'none fixed')
                     + '. Allowed roles: ' + ', '.join(roles['allowed_roles']) + '. ')
        elif public:
            hint += 'Follow the roles in completion.observation_inputs.templates for each template. '
        completion['value'] = hint + completion.get('value', '')
    if len(missing) != 1:
        return
    template = next(iter(missing))
    supply = requirements.get(template, {})
    contract = next((row for row in plan.get('template_contracts', ()) if row.get('id') == template), {})
    parameters = [row['name'] for row in contract.get('parameters', ()) if row.get('name')]
    inputs = supply.get('inputs')
    hints = []
    if parameters:
        hints.append('Bind public parameters ' + ', '.join(parameters) + ' to the certified observation.')
    if isinstance(inputs, str) and inputs:
        hints.append(inputs)
    if hints:
        completion['value'] = f"{template}: {' '.join(hints)} " + completion.get('value', '')


def _control_preflight(step, result, state, supplied, cache):
    """Offer work on a frozen shard while siblings and blind review are in flight.

    The first real package decision supersedes these local findings. A supplied
    intervention belongs to S5 for verification, never to a preflight approval.
    """
    if result and not result.get('review_preflight'):
        return []
    roots = binding_roots(step.get('arguments', {}).get('dataset'))
    if len(roots) != 1:
        return []
    source = roots[0]
    receipt = state.get('steps', {}).get(source, {})
    if receipt.get('state') != 'completed':
        return []
    product = receipt.get('result') or {}
    if isinstance(supplied, str):
        from service_access.access_scope import current_access

        # A submitted batch can cover a sibling without containing this shard's target.
        access = current_access()
        try:
            supplied, _ = read_control_file(access.root_path if access else '.', supplied, cache)
        except (ValueError, OSError, RuntimeError):
            supplied = {}
    issues = []
    for row in (product.get('counterfactual_preflight') or {}).get('issues', ()):
        item = row.get('item_id')
        if not item or item not in product.get('item_ids', ()):
            continue
        proposal = supplied.get(item) if isinstance(supplied, dict) else None
        missing, _ = control_roles(row)
        if proposal and (not isinstance(proposal, dict) or proposal.get('path')):
            continue
        if isinstance(proposal, dict):
            missing = [role for role in missing if role not in proposal]
        if missing:
            issues.append({**row, **control_feedback({**row, 'required': missing})})
    if not issues:
        return []
    task = _task(step, 'supply_counterfactuals', product, issues, source_step=source,
                 binding='question_quality_controls')
    task['completion']['value'] = (
        'S4 preliminary gap. Reuse compatible sibling evidence or propose independent interventions. '
        'Keep blind review running. S5 verifies the final pair. ' + task['completion']['value'])
    return [task]


def readiness_tasks(plan, state, *, documents=None):
    """Preserve per-step action scope independently of the earliest unfinished stage."""
    from pipelines.benchmark.design.evidence_work import attach_source_actions
    if (state.get('release') or state.get('state') in
            ('paused', 'waiting_user', 'cancelled', 'plan_superseded', 'budget_exhausted', 'failed')
            or (state.get('stage_review') or {}).get('can_continue') is False):
        return []
    tasks = []
    controls = state.get('bindings', {}).get('question_quality_controls',
                                             plan.get('inputs', {}).get('question_quality_controls'))
    control_files = {}
    for step in plan['steps']:
        entry = state.get('ready_queue', {}).get('items', {}).get(step['id'], {})
        if entry.get('state') in ('completed', 'running', 'failed'):
            continue
        if str(entry.get('blocked_by', '')).startswith('budget.'):
            continue
        result = state.get('steps', {}).get(step['id'], {}).get('result') or {}
        if step['uses'] == 'data.package' and result.get('state') in ('needs_input', 'needs_evidence'):
            exhausted = _exhausted_reviews(state, result)
            if exhausted:
                result = {**result, 'quality_findings': [*(result.get('quality_findings') or ()), *exhausted]}
        pending = scoped_step_tasks(step, result, plan, state, documents)
        if step['uses'] == 'data.package' and not any(task['operation'] == 'supply_counterfactuals' for task in pending):
            pending.extend(_control_preflight(step, result, state, controls, control_files))
        for task in pending:
            if step['uses'] == 'data.package':
                _quality_routes(task, plan, state)
            if task.get('source_replacement'):
                # The DSH projection preserves the completion envelope on resume.
                task['completion']['source_replacement'] = task['source_replacement']
            attach_source_actions(task, plan, state)
            stalled = result.get('repair_stalled')
            alternative = stalled.get('next_source') if isinstance(stalled, dict) else None
            if alternative:
                actions = task['completion'].get('source_actions', [])
                if any(action['arguments'] == alternative for action in actions):
                    actions.sort(key=lambda action: action['arguments'] != alternative)
                    task['scope']['suggested_source'] = alternative
            if task['completion']['binding'] == 'evidence_by_step':
                _collection_recovery(task, plan, state, result)
            elif step['uses'] == 'templates.produce' and task['operation'] in (
                    'repair_questions', 'author_questions', 'resolve_question_evidence', 'revise_execution_plan'):
                _measurement_work(task, step, state)
                _question_requirements(task, plan)
                # Unfinished S4 rows can guide evidence selection, but cannot
                # serve as stable targets for a write to question_quality_controls.
                preview = result.get('counterfactual_preflight') or {}
                if preview.get('frozen') is False and preview.get('issues'):
                    task['completion']['control_preview'] = {
                        row['template_id']: control_roles(row)[0] for row in preview['issues']}
                    task['completion']['value'] = (
                        'Where feasible, use distinct observations in the same scene lineage for '
                        'control_preview. Submit controls by item ID only after S4 freezes the shard. '
                        + task['completion'].get('value', ''))
        if pending and step['uses'] == 'templates.produce' and not result.get('question_collection'):
            from pipelines.benchmark.execution.native_draft import draft_source

            if draft_source(step, plan, state):
                for task in pending:
                    if task['operation'] in ('repair_questions', 'resolve_question_evidence', 'author_questions'):
                        task['completion']['automatic_bindings'] = {
                            'replay_deficient_step': {'step': step['id'], 'question_evidence': 'auto:native'}}
        tasks.extend(pending)
    return tasks


def recovery_guidance(tasks):
    """Address the selected repair through the existing workbench continuation."""
    if not tasks:
        return ''
    return ('Execute the scoped task in decision.recovery_tasks in the same run without asking for '
            'confirmation within the approved contract. '
            'Use only its affected rows or item IDs. Keep successful rows and their observations. '
            'Try compatible accepted sources first. If a missing dependency requires additional accepted '
            'observations, use the listed source replacement for this shard. Resume using the stated binding. ')
