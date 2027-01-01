"""Stable recovery references shared by decision projection and request validation."""
from hashlib import blake2s
import json

from capabilities.dataset_authoring.item_bindings import verify_binding
from storage.operation_outputs import logical_path, logical_value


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


def bound_slots(state, step):
    """Use the same frozen S4 identities for retry accounting and recovery handles."""
    receipt = state.get('steps', {}).get(step, {})
    result = receipt.get('result') or {}
    if receipt.get('state') != 'completed' or not result.get('production_binding') or not state.get('run_path'):
        return {}
    try:
        # Bindings record the published identity, even while files are staged privately.
        run = 'pipeline:' + logical_path(state['run_path']).as_posix()
        binding = verify_binding(result['dataset'], result['production_binding'], run=run, step=step)
    except (KeyError, OSError, ValueError):
        # Keep the finding's explicit item IDs when the previous binding has expired.
        return {}
    return binding['scope'].get('slots', {})


def _key(prefix, value):
    encoded = json.dumps(logical_value(value), sort_keys=True, separators=(',', ':')).encode()
    return prefix + blake2s(encoded, digest_size=10).hexdigest()


def route_reference(task):
    """A change of obligation or actionable strategy starts a different search.

    Keep file names, attempt IDs, aggregate counters and diagnostic wording
    out of this key. A repeated submission still requires fresh write access.
    """
    scope = task['scope']
    completion = task['completion']
    replay = (completion.get('automatic_bindings') or {}).get('replay_deficient_step') or {}
    keys = ('items', 'groups', 'required_controls', 'evidence_rows', 'measurement_slots',
            'missing', 'evidence_ids', 'write_set', 'recheck_set')
    target = {key: scope[key] for key in keys if scope.get(key)}
    if (task['operation'] != 'collect_evidence' and not scope.get('evidence_rows') and scope.get('rows')):
        target['rows'] = scope['rows']
    mode = replay.get('question_evidence')
    return _key('route-', [task['id'], task['target_step'], task['operation'], target,
                           task['checks'], completion.get('binding'), completion.get('submission'),
                           (completion.get('dispatch_batch') or {}).get('feature_id'),
                           (completion.get('preflight') or {}).get('action'),
                           mode if isinstance(mode, str) and mode.startswith('auto:') else None])


def work_reference(state, task):
    """A short lookup key, stable while this run and the actionable scope stay the same."""
    completion = task['completion']
    binding = BINDINGS.get(task['operation'])
    if (task['operation'] == 'revise_execution_plan'
            and completion.get('binding') in ('evidence_by_step', 'question_evidence_by_step')):
        binding = completion['binding']
    if (not binding or not state.get('run_path') or completion.get('binding') != binding
            or completion.get('step') != task['target_step']
            or completion.get('tool') != 'benchforge_pipeline_run'):
        return None
    key = [state['run_path'], state.get('source_plan'), state.get('contract_rev'),
           task['id'], task['target_step'], task['scope'], task['checks'], completion.get('automatic_bindings')]
    if completion.get('alternatives'):
        key.append(completion['alternatives'])
    if completion.get('submission'):
        key.append(completion['submission'])
    queue = state.get('ready_queue', {}).get('items', {})
    for name in sorted({task['step'], task['target_step']}):
        entry = queue.get(name, {})
        receipt = state.get('steps', {}).get(name, {})
        result = receipt.get('result') or {}
        key.append([name, entry.get('execution_id'), entry.get('attempt'),
                    (receipt.get('artifact') or {}).get('artifact_id'),
                    result.get('collection_revision'), (result.get('production_binding') or {}).get('revision'),
                    (entry.get('input_version') or {}).get('dependencies')])
    return _key('work-', key)
