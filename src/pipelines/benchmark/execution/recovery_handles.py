"""Resolve versioned recovery references inside the original run lock."""
from hashlib import blake2s
import json
from pathlib import Path

from storage.operation_outputs import logical_value


BINDINGS = {
    'collect_evidence': 'evidence_by_step',
    'author_questions': 'question_evidence_by_step',
    'repair_questions': 'question_evidence_by_step',
    'resolve_question_evidence': 'question_evidence_by_step',
    'repair_item_presentation': 'item_repairs',
    'supply_counterfactuals': 'question_quality_controls',
    'replay_questions': 'replay_deficient_step',
    'replace_collection_evidence': 'replay_deficient_step',
    'revise_question_evidence': 'replay_deficient_step',
}


def work_reference(state, task):
    """A short lookup key, stable while this run and the actionable scope stay the same."""
    completion = task['completion']
    binding = BINDINGS.get(task['operation'])
    if (not binding or not state.get('run_path') or completion.get('binding') != binding
            or completion.get('step') != task['target_step']
            or completion.get('tool') != 'benchforge_pipeline_run'):
        return None
    key = [state['run_path'], state.get('source_plan'), state.get('contract_rev'),
           task['id'], task['target_step'], task['scope'], task['checks'], completion.get('automatic_bindings')]
    encoded = json.dumps(logical_value(key), sort_keys=True, separators=(',', ':')).encode()
    return 'work-' + blake2s(encoded, digest_size=10).hexdigest()


def _expand(task, request):
    target = task['target_step']
    completion = task['completion']
    binding = completion['binding']
    if 'value' not in request:
        if task['operation'] == 'replay_questions':
            return binding, {'step': target}
        automatic = completion.get('automatic_bindings') or {}
        replay = automatic.get('replay_deficient_step')
        if (isinstance(replay, dict) and set(replay) == {'step', 'question_evidence'}
                and replay['step'] == target and replay['question_evidence'] in ('auto:native', 'auto:choice')):
            return 'replay_deficient_step', dict(replay)
        raise ValueError('This recovery task requires a value. See its completion binding in pipeline_status.')
    value = request['value']
    if binding == 'evidence_by_step':
        if not isinstance(value, list) or not value:
            raise ValueError('Recovery requires an array of incremental S3 JSONL paths or camera episode groups')
        return binding, {target: value}
    if binding in ('item_repairs', 'question_quality_controls'):
        items = task['scope'].get('items') or []
        if not isinstance(value, dict) or not value or not value.keys() <= set(items):
            raise ValueError('Use only item IDs listed in this recovery task')
        return binding, {target: value} if binding == 'item_repairs' else value
    if not isinstance(value, str) or Path(value).suffix.lower() != '.jsonl':
        raise ValueError('Use the revised workspace JSONL path as the recovery value')
    if binding == 'question_evidence_by_step':
        return binding, {target: value}
    field = {'replace_collection_evidence': 'evidence', 'revise_question_evidence': 'question_evidence'}.get(
        task['operation'])
    if not field:
        raise ValueError('This replay uses its original receipt without a replacement value')
    return binding, {'step': target, field: value}


def resolve_recovery(plan, state, submitted):
    """Resolve all handles before applying any existing validation or replay operation."""
    from pipelines.benchmark.execution.decision_state import refresh_recovery_view

    if (not plan.get('assessment') or state.get('release')
            or state.get('state') not in ('needs_input', 'needs_evidence')
            or (state.get('stage_review') or {}).get('can_continue') is False):
        raise ValueError('Recovery requires a pending production receipt. Read pipeline_status for this run.')
    decision = refresh_recovery_view(plan, state).get('decision') or {}
    revision = decision.get('state_rev')
    if (type(revision) is not int or revision != state.get('state_rev')
            or decision.get('workflow_state') != state.get('state')
            or decision.get('contract_rev') != state.get('contract_rev') or decision.get('in_flight')):
        raise ValueError('Recovery state changed or is still running. Read pipeline_status for this run.')
    tasks = (decision.get('recovery_work') or {}).get('tasks') or []
    requests = submitted if isinstance(submitted, list) else [submitted]
    if not requests or len(requests) > len(tasks):
        raise ValueError('Use one recovery reference per pending task in the current run')
    result = {}
    targets = set()
    for request in requests:
        if (not isinstance(request, dict) or set(request) - {'task_id', 'state_rev', 'value'}
                or not isinstance(request.get('task_id'), str) or not request['task_id']):
            raise ValueError('Use bindings.recovery with task_id, state_rev and optional value')
        if type(request.get('state_rev')) is not int or request['state_rev'] != revision:
            raise ValueError(f'Stale recovery reference. Read pipeline_status at state_rev {revision}.')
        matches = [task for task in tasks if task.get('task_id') == request['task_id']]
        if len(matches) != 1 or work_reference(state, matches[0]) != request['task_id']:
            raise ValueError('Unknown or ambiguous recovery reference. Use recovery_work from this run.')
        task = matches[0]
        binding, update = _expand(task, request)
        if task['target_step'] in targets or (result and binding not in result):
            raise ValueError('Batch only distinct recovery targets with the same binding')
        targets.add(task['target_step'])
        if binding == 'replay_deficient_step':
            result.setdefault(binding, []).append(update)
        else:
            changes = result.setdefault(binding, {})
            if update.keys() & changes.keys():
                raise ValueError('Conflicting recovery updates for a shared target')
            changes.update(update)
    if 'replay_deficient_step' in result:
        replays = result.pop('replay_deficient_step')
        return {'replay_deficient_step': replays[0]} if len(replays) == 1 else {'replay_deficient_steps': replays}
    return result
