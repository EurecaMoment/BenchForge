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


def test_automatic_route_revision_rebinds_frozen_oracle_without_mutating_source(tmp_path):
    from capabilities.dataset_authoring.fixed_constraints import grid_route
    from storage.file_versions import file_version

    params = {'map': {'nodes': ['x', 'y', 'z'], 'edges_directed': [['x', 'y']]},
              'start': 'x', 'goal': 'y', 'routes': {'one': ['x', 'y'], 'two': ['x', 'z']}}
    spec = {'stem': 'Choose the traversable route from x to y.', 'context': [],
            'conditions': ['Use allowed steps.'], 'response': 'Submit a route ID.',
            'parameter_bindings': params, 'media_labels': ['Scene reference'],
            'options': ['one: x -> y', 'two: x -> z']}
    answer = tmp_path / 'answer.json'
    answer.write_text(json.dumps({'_benchforge_derived_answer': {'choice_id': 'one'}}))
    source = tmp_path / 'evidence.jsonl'
    record = {'template_id': 'C53-T01', 'oracle_version': 'c53-t01/v1', 'media': ['frame.png'],
              'question_spec': spec, 'parameters': params, 'answer_selector': '/_benchforge_derived_answer',
              'provenance': {'path': str(answer), 'kind': 'program'}, '_collection_admission': {'oracle_executed': True}}
    source.write_text(''.join(json.dumps(dict(record, evidence_row_id=str(i))) + '\n' for i in range(12)))
    receipt = {'validation_contract': 'benchforge.collection-validation/v2', 'state': 'completed',
               'items': 12, 'source_versions': {str(answer): file_version(answer)},
               'evidence': str(source), 'evidence_version': file_version(source)}
    documents = Mock()
    documents.load.return_value = receipt
    result = {'state': 'needs_evidence', 'question_collection': 'steps/questions/question-collection.json',
              'rejections': [{'check': 'option_identifier_shortcut', 'template_id': 'C53-T01'}]}
    task, = step_tasks(WRITE, result)
    request = task['completion']['automatic_bindings']['replay_deficient_step']
    state = {'steps': {'questions': {'state': 'needs_evidence', 'result': result}}}
    plan = {'assessment': {'enabled': True}, 'steps': [WRITE, PACKAGE]}
    changes = prepare_replay(plan, state, request, tmp_path, documents)
    draft = tmp_path / changes['question_evidence_by_step']['questions']
    rows = list(map(json.loads, draft.read_text().splitlines()))
    assert [row['evidence_row_id'] for row in rows] == list(map(str, range(12)))
    assert {grid_route(row['parameters'])['choice_id'] for row in rows} == {'one', 'two'}
    for row in rows:
        assert row['parameters']['routes'][grid_route(row['parameters'])['choice_id']] == ['x', 'y']
        assert row['derive_answer'] and 'answer_selector' not in row and 'path' not in row['provenance']
        assert row['question_spec']['parameter_bindings'] == row['parameters']
    assert file_version(source) == receipt['evidence_version']
    answer.write_text(json.dumps({'_benchforge_derived_answer': {'choice_id': 'two'}}))
    receipt['source_versions'][str(answer)] = file_version(answer)
    with pytest.raises(ValueError, match='must agree'):
        prepare_replay(plan, state, request, tmp_path, documents)
    assert list(draft.parent.glob('*.jsonl')) == [draft]


def test_frozen_ordered_sequence_revision_replays_formal_duplicate_finding(tmp_path):
    from capabilities.dataset_authoring.stock_scene_variants import target_history
    from storage.file_versions import file_version

    params = {'object': 'bag', 'history': [
        {'time': i, 'bag': place, 'box': 'desk' if i else 'table'}
        for i, place in enumerate(['desk', 'table', 'desk', 'plant'])]}
    spec = {'stem': 'Which ordered sequence describes the bag?', 'context': [],
            'conditions': ['Collapse consecutive repeats.', 'Select exactly one option ID.'],
            'response': 'Submit exactly one option ID.', 'parameter_bindings': params,
            'media_labels': ['Scene reference'], 'options': [key + ': desk -> table -> desk -> plant'
                                                             for key in 'ABCD']}
    answer = tmp_path / 'answer.json'
    answer.write_text(json.dumps({'_benchforge_derived_answer': target_history(params)}))
    source = tmp_path / 'frozen.jsonl'
    record = {'template_id': 'C74-T03', 'oracle_version': 'c74-t03/v1', 'media': ['frame.png'],
              'evidence_row_id': 'source', 'question_spec': spec, 'parameters': params,
              'answer_selector': '/_benchforge_derived_answer', '_collection_admission': {'oracle_executed': True},
              'provenance': {'path': str(answer), 'kind': 'simulation'}}
    source.write_text(json.dumps(record))
    docs = Mock()
    docs.load.return_value = {'validation_contract': 'benchforge.collection-validation/v2', 'state': 'completed',
                              'items': 1, 'source_versions': {str(answer): file_version(answer)},
                              'evidence': str(source), 'evidence_version': file_version(source)}
    finding = {'check': 'review_finding', 'template_id': 'C74-T03', 'item_id': 'i'}
    report = tmp_path / 'item_quality.json'
    report.write_text(json.dumps({'issues': [{**finding, 'findings': [
        {'contract': 'duplicate_options', 'target': 'options.1', 'evidence': 'Same order', 'impact': 'Two answers'}]}]}))
    result = {'state': 'needs_input', 'item_quality': str(report), 'quality_findings': [finding]}
    task, = step_tasks(PACKAGE, result)
    request = task['completion']['automatic_bindings']['replay_deficient_step']
    state = {'steps': {'questions': {'state': 'completed', 'result': {'question_collection': 'saved.json'}},
                       'package': {'state': 'needs_input', 'result': result}}}
    plan = {'assessment': {'enabled': True}, 'steps': [WRITE, PACKAGE]}
    changes = prepare_replay(plan, state, request, tmp_path, docs)
    draft = json.loads((tmp_path / changes['question_evidence_by_step']['questions']).read_text())
    assert draft['evidence_row_id'] == 'source' and draft['parameters'] == params
    assert 'sequence' in draft['question_spec']['response']
    assert len({value.split(': ')[1] for value in draft['question_spec']['options']}) == 4
    assert json.loads(source.read_text()) == record
