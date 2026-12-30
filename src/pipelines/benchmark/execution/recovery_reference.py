"""Stable recovery references shared by decision projection and request validation."""
from hashlib import blake2s
import json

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
    if (task['operation'] == 'revise_execution_plan'
            and completion.get('binding') in ('evidence_by_step', 'question_evidence_by_step')):
        binding = completion['binding']
    if (not binding or not state.get('run_path') or completion.get('binding') != binding
            or completion.get('step') != task['target_step']
            or completion.get('tool') != 'benchforge_pipeline_run'):
        return None
    key = [state['run_path'], state.get('source_plan'), state.get('contract_rev'),
           task['id'], task['target_step'], task['scope'], task['checks'], completion.get('automatic_bindings')]
    if completion.get('submission'):
        key.append(completion['submission'])
    encoded = json.dumps(logical_value(key), sort_keys=True, separators=(',', ':')).encode()
    return 'work-' + blake2s(encoded, digest_size=10).hexdigest()
