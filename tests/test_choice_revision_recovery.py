"""Exercise choice repair boundaries on both sides of the S4 freeze."""
import json
from unittest.mock import Mock

import pytest

from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.production import repaired_question_spec
from capabilities.dataset_authoring.quality import choice_shortcut_issues
from pipelines.benchmark.execution.recovery_tasks import step_tasks
from pipelines.benchmark.execution.targeted_replay import prepare_replay


WRITE = {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}}
PACKAGE = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}}


def test_fixed_ids_require_new_ledger_even_after_saved_order_repairs():
    row = {'item_id': 'i', 'reason': 'question_evidence_rejected', 'check': 'option_identifier_shortcut'}
    result = {'state': 'needs_input', 'rejections': [row], 'recovery': {'binding': 'item_repairs'}}
    task, = step_tasks(WRITE, result)
    assert task['completion']['binding'] == 'question_evidence_by_step'
    assert 'parameter_bindings' in task['corrections'][0]['fix']
    row['check'] = 'option_position_shortcut'
    task, = step_tasks(WRITE, result)
    assert task['completion']['binding'] == 'item_repairs'
    options = ['A: east', 'B: west']
    assert repaired_question_spec({'options': options}, {'options': options[::-1]})['options'] == options[::-1]
    with pytest.raises(ValueError, match='only reorder'):
        repaired_question_spec({'options': options}, {'options': ['A: west', 'B: east']})


def test_batch_shortcut_is_used_even_when_local_shard_is_small():
    question = {'template_id': 'T', 'item_id': 'i', 'output_kind': 'choice',
                'question_presentation': {'options': ['A', 'B']}}
    issues = choice_shortcut_issues([question], {}, shortcuts={('T', 2): ('identifier', ('A',), 9)})
    assert issues['i']['check'] == 'option_identifier_shortcut'
    assert not choice_shortcut_issues([question], {}, shortcuts={})


@pytest.mark.parametrize('finding', [
    {'check': 'option_identifier_shortcut'},
    {'check': 'item_presentation_rejected',
     'issue': 'Item repair may only reorder existing choices with their original identifiers'},
    {'check': 'review_finding', 'findings': [{'contract': 'duplicate_options', 'target': 'options.1',
                                             'evidence': 'Repeated path', 'impact': 'Not distinct'}]},
])
def test_choice_replay_requires_a_new_question_ledger_and_preserves_s3(tmp_path, finding):
    report = tmp_path / 'item_quality.json'
    report.write_text(json.dumps({'issues': [{'item_id': 'i', **finding}]}))
    ledger = tmp_path / 'corrected.jsonl'
    ledger.write_text('{}')
    result = {'state': 'needs_input', 'item_quality': str(report), 'quality_findings': [
        {'check': finding['check'], 'item_id': 'i'}, {'check': 'option_position_shortcut', 'item_id': 'i'}]}
    task, = step_tasks(PACKAGE, result)
    assert task['completion']['requires'] == ['question_evidence']
    assert task['target_step'] == 'questions'
    plan = {'assessment': {'enabled': True}, 'steps': [
        {'id': 'collection', 'uses': 'collection.validate'}, WRITE, PACKAGE]}
    state = {'steps': {'collection': {'state': 'completed'}, 'questions': {'state': 'completed'},
                       'package': {'state': 'needs_input', 'result': result}}}
    with pytest.raises(ValueError, match='does not authorize'):
        prepare_replay(plan, state, {'step': 'questions'}, tmp_path, Mock())
    with pytest.raises(ValueError, match='does not authorize'):
        prepare_replay(plan, state, {'step': 'collection', 'evidence': str(ledger),
                                     'question_evidence': str(ledger)}, tmp_path, Mock())
    changes = prepare_replay(plan, state, {'step': 'questions', 'question_evidence': str(ledger)}, tmp_path, Mock())
    assert changes == {'question_evidence_by_step': {'questions': str(ledger)}}
    assert state['steps'] == {'collection': {'state': 'completed'}}


@pytest.mark.parametrize('tid,parameters,fact', [
    ('C53-T01', {'map': {'edges_directed': [['a', 'b']], 'private': 'hidden'},
                 'routes': {'A': ['a', 'b']}}, 'edges_directed'),
    ('C53-T03', {'position': [0, 0], 'heading': 90, 'route': [[0, 0], [1, 0]]}, 'route'),
])
def test_given_route_inputs_are_bound_once_during_authoring(tid, parameters, fact):
    template = {'id': tid, 'parameters': [], 'output_kind': 'choice'}
    row = {'parameters': parameters, 'question_spec': {'context': [], 'options': ['A', 'B']}}
    for _ in range(2):
        prepare_parameters(template, row, authored_options=True)
    line, = row['question_spec']['context']
    assert fact in line and 'hidden' not in line and 'choice_id' not in line
