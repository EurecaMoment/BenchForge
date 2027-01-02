"""Exercise rejected S5 deltas across formal rebindings and queue restarts."""
import json

import pytest

from capabilities.dataset_authoring.item_bindings import record_binding
from pipelines.benchmark.execution.decision_policy import track_repair_progress
from pipelines.benchmark.execution.decision_state import transition
from pipelines.benchmark.execution.recovery_handles import resolve_recovery
from pipelines.benchmark.execution.recovery_reference import bound_slots
from tests.test_recovery_handles import control_recovery


@pytest.fixture
def package(tmp_path):
    plan, state = control_recovery(tmp_path, tmp_path)
    plan['steps'][1]['arguments']['evidence'] = '$collect.evidence'
    state['state'] = 'needs_input'

    def reject(*rows, **submission):
        result = {'state': 'needs_input', 'quality_findings': list(rows)}
        track_repair_progress(state, plan['steps'][-1], result, submission=submission, workspace=tmp_path)
        state['steps']['publish']['result'] = result
        view = transition(plan, state)['decision']
        restored = json.loads(json.dumps(state))
        state.clear()
        state.update(restored)
        return (view.get('recovery_work') or {}).get('tasks', [])

    return plan, state, reject


def gap(item, *roles):
    return {'item_id': item, 'check': 'template_controls', 'required': list(roles)}


def test_exhausted_source_handoff_is_once_and_preserves_sibling(package, tmp_path):
    _, state, reject = package
    slots = bound_slots(state, 'draft')
    slots['goal:1']['evidence_id'] = 'certified'
    scope = {'run': 'pipeline:' + (tmp_path / 'run').as_posix(), 'step': 'draft', 'slots': slots}
    state['steps']['draft']['result']['production_binding'] = record_binding(tmp_path, scope, {})
    control = gap('A', 'changed')
    for _ in range(4):
        task, = reject(control, gap('B', 'changed'), question_quality_controls={'A': {'changed': {'item_id': 'B'}}})
    assert task['scope']['items'] == ['B']
    handoff, = reject(control)
    assert handoff['operation'] == 'revise_question_evidence'
    assert handoff['scope']['write_set'] == {'C15-T01': ['goal:1']}
    assert not reject(control)


@pytest.mark.parametrize('order', ['AB', 'BA'])
@pytest.mark.parametrize('transport', ['inline', 'batch', 'pair', 'item_repairs'])
def test_only_attempted_target_uses_retry_budget(package, tmp_path, order, transport):
    plan, state, reject = package
    target, sibling = order
    pair = {'changed': {'item_id': sibling}}
    controls = {target: pair}
    findings = [gap(item, 'changed') for item in order]
    if transport == 'batch':
        (tmp_path / 'batch.json').write_text(json.dumps(controls))
        controls = 'batch.json'
    if transport == 'pair':
        (tmp_path / 'pair.json').write_text(json.dumps(controls))
        controls = {target: {'path': 'pair.json'}}
    if transport == 'item_repairs':
        submission = {'item_repairs': {'draft': {target: {'stem': 'Revised wording'}}}}
        findings = [{'item_id': item, 'check': 'blind_answer_disagreement'} for item in order]
    else:
        submission = {'question_quality_controls': controls}
    for turn in range(4):
        findings.reverse()
        task, = reject(*findings, findings[0], **submission)
        if turn < 3:
            assert task['scope']['items'] == ['A', 'B']
    assert task['scope']['items'] == [sibling]
    assert task['scope']['write_set'] == {'C15-T01': ['goal:1' if sibling == 'A' else 'goal:2']}
    assert len(state['steps']['publish']['result']['quality_findings']) == 3
    value = {sibling: pair if transport != 'item_repairs' else {'stem': 'A new question'}}
    resolved = resolve_recovery(plan, state, {'task_id': task['task_id'], 'state_rev': state['state_rev'],
                                              'value': value})
    assert task['completion']['binding'] in resolved


@pytest.mark.parametrize('role,other', [('changed', 'invariant'), ('invariant', 'changed')])
def test_one_rejected_role_leaves_other_role_available(package, role, other):
    _, _, reject = package
    for _ in range(4):
        reject(gap('B', role, other), question_quality_controls={'B': {role: {'item_id': 'A'}}})
    assert not reject(gap('B', role))
    task, = reject(gap('B', other))
    assert task['scope']['required_controls'] == {'B': [other]}
    assert {row['step'] for row in task['completion']['alternatives']} == {'draft', 'collect'}
    task, = reject({'item_id': 'B', 'check': 'blind_answer_disagreement'})
    assert task['operation'] == 'repair_item_presentation'


def test_rebinding_moves_debt_by_slot_until_its_certified_source_changes(package, tmp_path):
    _, state, reject = package
    for _ in range(3):
        reject({**gap('B', 'changed'), 'slot_id': 'goal:1', 'evidence_id': 'untrusted'})
    slots = bound_slots(state, 'draft')
    slots['goal:1']['item_id'], slots['goal:2']['item_id'] = 'B', 'A'

    def freeze():
        scope = {'run': 'pipeline:' + (tmp_path / 'run').as_posix(), 'step': 'draft', 'slots': slots}
        product = state['steps']['draft']['result']
        product['production_binding'] = record_binding(tmp_path, scope, {})

    freeze()
    assert not reject(gap('A', 'changed'))
    task, = reject(gap('B', 'changed'))
    assert task['scope']['measurement_slots'] == {'C15-T01': ['goal:1']}
    slots['goal:2']['evidence_id'] = 'newly-certified'
    freeze()
    task, = reject(gap('A', 'changed'))
    assert task['scope']['measurement_slots'] == {'C15-T01': ['goal:2']}


@pytest.mark.parametrize('control_submission', [False, True])
def test_mixed_repairs_on_same_slot_do_not_consume_each_other(package, control_submission):
    _, _, reject = package
    control = gap('A', 'changed')
    wording = {'item_id': 'A', 'check': 'blind_answer_disagreement'}
    if control_submission:
        submission = {'question_quality_controls': {'A': {'changed': {'item_id': 'B'}}}}
        expected = 'repair_item_presentation'
    else:
        submission = {'item_repairs': {'draft': {'A': {'stem': 'Revised wording'}}}}
        expected = 'supply_counterfactuals'
    for _ in range(4):
        tasks = reject(control, wording, **submission)
    task, = tasks
    assert task['operation'] == expected
    assert task['scope']['measurement_slots'] == {'C15-T01': ['goal:1']}


def test_stale_binding_cannot_charge_a_verified_slot(package, tmp_path):
    _, state, reject = package
    (tmp_path / 'truth').write_text('expired')
    for _ in range(4):
        tasks = reject({**gap('A', 'changed'), 'slot_id': 'goal:2'})
    assert not tasks
    task, = reject({**gap('B', 'changed'), 'slot_id': 'goal:2'})
    assert task['scope']['items'] == ['B']
    assert 'write_set' not in task['scope']
    state['contract_rev'] += 1
    assert reject(gap('A', 'changed'))


@pytest.mark.parametrize('delta', [{'affected_items': ['old-B']}, {'replaced_evidence_rows': ['frame-B']}])
def test_upstream_replay_counts_only_replaced_slots(package, delta):
    _, state, reject = package
    state['quality_slots'] = {'draft': {'links': {
        'goal:1': {'item_id': 'old-A', 'evidence_row_id': 'frame-A'},
        'goal:2': {'item_id': 'old-B', 'evidence_row_id': 'frame-B'},
    }}}
    for revision in range(1, 5):
        state['replay_step_revisions'] = {'publish': revision}
        state.setdefault('targeted_replays', []).append({'revision': revision, **delta})
        task, = reject(gap('B', 'changed'), gap('A', 'changed'))
    assert task['scope']['items'] == ['A']
    # The next ordinary retry cannot inherit the last replay's narrow scope.
    for _ in range(3):
        assert reject(gap('A', 'changed'))
    assert not reject(gap('A', 'changed'))
