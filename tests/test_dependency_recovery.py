"""Formal partial receipts schedule scoped work and preserve native replay."""
from copy import deepcopy
from pathlib import Path
import json

import pytest

from capabilities.dataset_authoring.evidence_dependency import evidence_finding
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.production import package, question_asset_paths
from capabilities.dataset_authoring.quantity import evaluate_allocation, scoped_quantity_rules
from capabilities.dataset_authoring.replay_cache import CollectionReplay
from pipelines.benchmark.design.supply_solver import shard_quantity
from pipelines.benchmark.execution.decision_state import transition
from pipelines.benchmark.execution.production_stages import validate_collection
from pipelines.benchmark.execution.recovery_tasks import step_tasks
from pipelines.benchmark.execution.ready_queue import refresh_ready_queue
from pipelines.benchmark.execution.source_collection import observation_identity, require_collected_question_sources
from pipelines.benchmark.execution.targeted_replay import prepare_replay
from storage.file_versions import file_version


def test_partial_recovery_lists_unbound_rows_and_ignores_stale_versions(tmp_path):
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    source, partial = tmp_path/'observations.jsonl', tmp_path/'authored.jsonl'
    source.write_text(''.join(json.dumps({'row_id': key, 'template_id': 'motion'}) + '\n' for key in 'abc'))
    partial.write_text(json.dumps({'evidence_row_id': 'b'}))
    parent = {'evidence': str(source), 'evidence_version': file_version(source)}
    result = {'state': 'needs_evidence', 'items': 1, 'submitted_rows': 1, 'required_items': 3,
              'shortfall': {'motion': 2}, 'accepted_collection': str(source), 'evidence': str(partial),
              'submitted_evidence': str(partial), 'evidence_version': file_version(partial)}
    plan = {'steps': [{'id': 'collect', 'uses': 'collection.validate'},
                      {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}]}
    state = {'steps': {'collect': {'state': 'completed', 'result': parent},
                       'write': {'state': 'needs_evidence', 'result': result}}}
    task, = readiness_tasks(plan, state)
    assert task['scope']['evidence_rows'] == ['a', 'c']
    partial.write_text('{}')
    task, = readiness_tasks(plan, state)
    assert task['scope']['evidence_rows'] == []


def test_partial_replay_distinguishes_observation_deficits_from_unwritten_questions(tmp_path):
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    tid = 'C77-T03'
    source, partial = tmp_path/'observations.jsonl', tmp_path/'partial.jsonl'
    rows = [{'row_id': name, 'template_id': tid, 'provenance': origin} for name, origin in [
        ('used', {}), ('partial', {'native_episode_id': 'current'}), ('draft', {})]]
    source.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    partial.write_text(json.dumps({'evidence_row_id': 'used'}))
    parent = {'evidence': str(source), 'evidence_version': file_version(source)}
    result = {'state': 'needs_evidence', 'stage': 'S4', 'items': 1, 'submitted_rows': 1,
              'required_items': 3, 'shortfall': {tid: 2}, 'accepted_collection': str(source),
              'evidence': str(partial), 'submitted_evidence': str(partial), 'evidence_version': file_version(partial)}
    plan = {'steps': [{'id': 'collect', 'uses': 'collection.validate'},
                      {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}]}
    state = {'steps': {'collect': {'state': 'completed', 'result': parent},
                       'write': {'state': 'needs_evidence', 'result': result}}}
    collect, author = readiness_tasks(plan, state)
    assert collect['source_replacement']['step'] == 'collect'
    assert collect['dependencies'][0]['missing_prior']
    assert collect['scope']['evidence_rows'] == ['partial']
    assert author['scope']['evidence_rows'] == ['draft']
    assert collect['scope']['missing'] == author['scope']['missing'] == {tid: 1}
    source.write_text('{}')
    task, = readiness_tasks(plan, state)
    assert 'source_replacement' not in task


def test_rejected_draft_does_not_hide_retained_observation_dependency(tmp_path):
    from pipelines.benchmark.execution.documents import RunDocuments
    from pipelines.benchmark.execution.decision_state import refresh_recovery_view
    from pipelines.benchmark.execution.recovery_handles import resolve_recovery

    tid = 'C77-T03'
    source = tmp_path / 'observations.jsonl'
    partial = tmp_path / 'questions.jsonl'
    source.write_text(''.join(json.dumps({'row_id': key, 'template_id': tid,
                      'provenance': {'native_episode_id': key}}) + '\n' for key in ['a', 'b']))
    partial.write_text(json.dumps({'evidence_row_id': 'a'}))
    parent = {'evidence': str(source), 'evidence_version': file_version(source), 'per_template': {tid: 2}}
    admitted = {'state': 'needs_evidence', 'stage': 'S4', 'items': 1, 'submitted_rows': 1,
                'required_items': 2, 'shortfall': {tid: 1}, 'accepted_collection': str(source),
                'evidence': str(partial), 'submitted_evidence': str(partial), 'evidence_version': file_version(partial)}
    docs = RunDocuments(tmp_path / 'run')
    receipt = '.step-receipts/' + '1' * 32 + '.json'
    docs.save(receipt, {'state': 'needs_evidence', 'result': admitted})
    rejected = {'state': 'needs_evidence', 'stage': 'S4', 'items': 0, 'required_items': 2,
                'accepted_collection': str(source), 'shortfall': {tid: 2},
                'retained_questions': {'items': 1, 'receipt': receipt},
                'issues': [{'record': 1, 'check': 'annotation_fields', 'evidence_row_id': 'a'}]}
    plan = {'assessment': {'annotations': {}}, 'requirement_contract': {'quantity': {'mode': 'exact'}},
            'inputs': {'selections': [{'template_ids': [tid], 'count': 2}]},
            'steps': [{'id': 'collect', 'uses': 'collection.validate'},
                      {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}},
                      {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}},
                      {'id': 'sibling', 'uses': 'collection.validate'}]}
    state = {'contract_rev': 1, 'state': 'needs_evidence', 'run_path': str(docs.root),
             'dispatch_budget': {'reserved': {}, 'spent': 1, 'limits': {}},
             'steps': {'collect': {'state': 'completed', 'result': parent},
                       'write': {'state': 'needs_evidence', 'result': rejected},
                       'sibling': {'state': 'completed'}}}
    decision = transition(plan, state, documents=docs)['decision']
    task, = decision['recovery_work']['tasks']
    assert task['operation'] == 'resolve_question_evidence'
    assert task['scope']['evidence_rows'] == ['b'] and task['scope']['missing'] == {tid: 1}
    assert decision['validated_questions'] == decision['delivered'] == 0
    assert state['steps']['write']['result'] == rejected
    assert refresh_recovery_view(plan, state, documents=docs)['decision']['recovery_work'] == decision['recovery_work']
    handle = {'state_rev': state['state_rev'], 'task_id': task['task_id'], 'value': 'draft.jsonl'}
    assert resolve_recovery(plan, state, handle, documents=docs) == {
        'question_evidence_by_step': {'write': 'draft.jsonl'}}
    request = {'step': 'collect', 'evidence': str(source)}
    assert prepare_replay(plan, deepcopy(state), request, tmp_path, docs) == {
        'evidence_by_step': {'collect': str(source)}}
    partial.write_text('{}')
    stale = refresh_recovery_view(plan, state, documents=docs)['decision']['recovery_work']['tasks'][0]
    assert stale['operation'] == 'repair_questions' and 'source_replacement' not in stale
    with pytest.raises(ValueError, match='formal S5 finding'):
        prepare_replay(plan, state, request, tmp_path, docs)


def test_control_rejection_recovered_from_same_item_without_sealed_content(tmp_path):
    from pipelines.benchmark.execution.recovery_tasks import control_feedback

    report = tmp_path / 'quality.json'
    check = {'item_id': 'one', 'check': 'template_controls', 'required': ['changed', 'invariant']}
    report.write_text(json.dumps({'issues': [
        {**check, 'issue': 'changed: private source details'},
        {**check, 'item_id': 'other', 'issue': 'invariant: private other details'}]}))
    step = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    task, = step_tasks(step, {'state': 'needs_input', 'quality_findings': [check], 'item_quality': str(report)})
    sample, = task['corrections']
    assert sample['item_id'] == 'one' and 'Recheck changed.' in sample['reason']
    assert 'private' not in str(sample) and 'invariant must succeed' in sample['fix']
    assert not control_feedback({'check': 'review_finding', 'issue': 'sealed'})
    repeated = control_feedback({**check, 'issue': 'Counterfactual controls need distinct evidence or parameter bindings. invariant: repeats the original.'})
    assert 'Recheck invariant.' in repeated['issue']
    for message, field in [('expected native replay provenance', 'provenance.path'),
                           ('A parameters object and a question_spec object are required', 'question_spec'),
                           ('template_id must match', 'template_id')]:
        feedback = control_feedback({**check, 'issue': f'changed: {message} private detail'})
        assert field in feedback['issue'] and 'private' not in str(feedback)
        assert 'question_quality_controls' in feedback['next'] and len(feedback['next']) <= 360


def test_partial_questions_schedule_only_missing_bindings():
    plan = {
        'requirement_contract': {'quantity': {'mode': 'exact'}},
        'inputs': {'selections': [{'template_ids': ['shape'], 'count': 5}]},
        'steps': [{'id': 'collect', 'uses': 'collection.validate'},
                  {'id': 'write', 'uses': 'templates.produce'}],
    }
    state = {
        'contract_rev': 1, 'state': 'needs_input',
        'dispatch_budget': {'reserved': {}, 'spent': 1, 'limits': {}},
        'steps': {
            'collect': {'state': 'completed', 'result': {'per_template': {'shape': 5}}},
            'write': {'state': 'needs_input', 'result': {
                'state': 'needs_input', 'per_template': {'shape': 4},
                'shortfall': {'shape': 1}, 'accepted_collection': 'observations.jsonl',
                'issues': [{'check': 'derived_annotation', 'record': 5, 'evidence_row_id': 'fifth',
                            'dependency': {'kind': 'public_view_binding', 'index': 1, 'available': 1}}],
            }},
        },
    }
    decision = transition(plan, state)['decision']
    assert decision['certified'] == 5 and decision['validated_questions'] == 4
    assert decision['authored'] == 0 and decision['delivered'] == 0
    assert decision['question_shortfall'] == {'shape': 1}
    assert decision['next_action'] == 'repair'
    task, = decision['recovery_tasks']
    assert task['operation'] == 'resolve_question_evidence'
    assert task['scope']['evidence_rows'] == ['fifth']
    assert task['scope']['rows'] == [5]
    assert task['completion']['binding'] == 'question_evidence_by_step'
    work = decision['recovery_work']
    assert work['revision'] == 1
    state['steps']['write']['result']['submitted_evidence'] = 'new-filename.jsonl'
    assert transition(plan, state)['decision']['recovery_work'] == work
    state['stage_review'] = {'can_continue': False}
    blocked = transition(plan, state)['decision']
    assert blocked['recovery_tasks'] == []
    assert 'recovery_work' not in blocked
    state.pop('stage_review')
    assert transition(plan, state)['decision']['recovery_work']['revision'] == 2


def test_mixed_question_repairs_partition_each_template_once():
    from server.pipeline_receipt import pipeline_model_receipt

    step = {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}
    plan = {'steps': [{'id': 'collect', 'uses': 'collection.validate'}, step]}
    dependency = {'check': 'public_observation', 'template_id': 'A', 'record': 1,
                  'dependency': {'kind': 'missing_input'}, 'issue': 'No matching observation'}
    repair = {'check': 'question_and_answer', 'template_id': 'A', 'record': 2, 'issue': 'Unclear query'}
    receipt = {'state': 'needs_evidence', 'accepted_collection': 'ledger.jsonl',
               'shortfall': {'A': 2, 'B': 1},
               'issues': [dependency, repair, dict(repair), dict(repair, template_id='B', record=3)]}
    tasks = step_tasks(step, receipt, plan=plan)
    assert [task['scope']['missing'] for task in tasks] == [{'A': 1}, {'A': 1, 'B': 1}]
    assert receipt['shortfall'] == {'A': 2, 'B': 1}
    model = pipeline_model_receipt({'artifact_dir': 'op', 'decision': {'recovery_tasks': tasks}})
    collect, revise = model['repair_actions']
    assert collect['missing'] == {'A': 1} and revise['missing'] == {'A': 1, 'B': 1}
    assert collect['source_replacement']['step'] == 'collect'
    assert 'replay_deficient_step' in collect['examples'][0]['fix']
    assert 'source_replacement' not in revise
    assert step_tasks(step, receipt)[0]['source_replacement']['step'] == 'collect'
    plan['steps'].append(dict(step, id='other'))
    assert 'source_replacement' not in step_tasks(step, receipt, plan=plan)[0]


@pytest.mark.parametrize('other', [1, 2, None])
def test_ambiguous_mixed_rows_keep_only_the_global_shortfall(other):
    receipt = {'state': 'needs_evidence', 'accepted_collection': 'ledger.jsonl', 'shortfall': {'A': 3},
               'issues': [{'record': 1, 'template_id': 'A', 'dependency': {'kind': 'missing_input'}},
                          {'record': other, 'template_id': 'A', 'check': 'public_observation'}]}
    tasks = step_tasks({'id': 'write', 'uses': 'templates.produce'}, receipt)
    assert len(tasks) == 2 and all(task['scope']['missing'] == {} for task in tasks)
    assert tasks[0]['scope']['rows'] == [1]
    assert receipt['shortfall'] == {'A': 3}


def test_collection_does_not_wait_for_question_outputs():
    step = {'id': 'collect', 'uses': 'collection.validate'}
    task, = step_tasks(step, {'state': 'needs_evidence', 'shortfall': {'shape': 1}})
    assert task['completion']['binding'] == 'evidence_by_step'
    assert task['sources'] == {}


def test_initial_collection_deficit_uses_the_frozen_shard_quota(tmp_path):
    step = {'id': 'collect', 'uses': 'collection.validate'}
    arguments = {'evidence_template': 'shape', 'question_group_count': 3,
                 'validation_contract': 'benchforge.observation-collection/v1'}
    environment = {'inputs': {'selections': [{'template_ids': ['shape'], 'count': 5}]}}
    receipt = validate_collection(arguments, tmp_path, environment, None)
    assert receipt['schema'] == 'benchforge.observation-collection/v1'
    assert receipt['required_items'] == 3
    assert receipt['items'] == 0 and receipt['wait_for'] == 'input_revision'
    task, = step_tasks(step, receipt)
    assert task['scope']['missing'] == {'shape': 3}
    assert task['dispatch'] == {'tool': 'benchforge_prepare', 'action': 'deficits'}
    assert task['completion']['binding'] == 'evidence_by_step'


def test_scoped_quantity_preserves_group_bounds_until_union():
    batch = {'route': 6, 'cost': 2}
    selection = [{'template_ids': [tid], 'count': count} for tid, count in batch.items()]
    rules = {'mode': 'minimum', 'bounds': {'floor': 8, 'cap': 8},
             'per_template': {'route': {'mode': 'minimum', 'floor': 6, 'cap': 6}}}
    environment = {'inputs': {'selections': selection}, '_requirement_contract': {'quantity': rules}}
    shard = {'route': 3}
    assert shard_quantity(environment, shard, shard)['delivery_satisfied']
    assert not shard_quantity(environment, shard, {'route': 2})['delivery_satisfied']
    assert scoped_quantity_rules(rules, shard, batch) == {
        'mode': 'minimum', 'per_template': {'route': {'mode': 'minimum'}}}
    assert scoped_quantity_rules(rules, {'route': 6}, batch)['per_template'] == rules['per_template']
    assert evaluate_allocation(batch, batch, **scoped_quantity_rules(rules, batch, batch))['delivery_satisfied']
    assert not evaluate_allocation({'route': 5, 'cost': 2}, batch, **rules)['delivery_satisfied']


def test_attachment_input_normalizes_ordered_path_descriptors():
    assert question_asset_paths({
        'assets': ['accepted.png'],
        'question_assets': [{'path': 'graph.json', 'label': 'Graph'}, 'legend.png'],
    }) == ['accepted.png', 'graph.json', 'legend.png']
    with pytest.raises(ValueError, match='nonempty public file path'):
        question_asset_paths({'question_assets': [{'label': 'Unbound'}]})


def test_scoped_repair_preserves_new_validation_findings():
    receipt = {'state': 'needs_input', 'accepted_collection': 'observations.jsonl',
               'shortfall': {'route': 1}, 'issues': [
                   {'check': 'question_assets', 'record': 2, 'evidence_row_id': 'route-view'},
               ]}
    repair, = step_tasks({'id': 'write', 'uses': 'templates.produce'}, receipt)
    assert repair['scope']['rows'] == [2]
    assert repair['scope']['evidence_rows'] == ['route-view']
    assert repair['checks'] == ['question_assets']


def test_malformed_question_ledger_row_preserves_valid_siblings(tmp_path):
    record = {'template_id': 'route', 'media': ['view.png'],
              'provenance': {'task_id': 'scene', 'revision': 0}}
    ledger = tmp_path / 'draft.jsonl'
    row = json.dumps(record)
    ledger.write_text(f'{row}\n{{\n[]\n{row}\n', encoding='utf-8')
    collection = {'collected_observations': [observation_identity(record, tmp_path)]}
    excluded = []
    accepted = require_collected_question_sources(ledger, collection, excluded=excluded)
    assert [index for index, _ in accepted] == [1, 4]
    assert [finding['record'] for finding in excluded] == [2, 3]
    with pytest.raises(ValueError, match='S4 record 2'):
        require_collected_question_sources(ledger, collection)


def test_production_rejections_expose_template_deficit_and_report():
    item = 'item_00000002'
    receipt = {'state': 'needs_input', 'accepted_collection': 'observations.jsonl',
               'shortfall': 1, 'requested_per_template': {'route': 3}, 'per_template': {'route': 2},
               'report': 'quality_report.json',
               'rejections': [{'reason': 'question_evidence_rejected', 'item_id': item}]}
    task, = step_tasks({'id': 'write', 'uses': 'templates.produce'}, receipt)
    assert task['scope']['missing'] == {'route': 1}
    assert task['scope']['items'] == [item]
    assert task['checks'] == ['question_evidence_rejected']
    assert task['sources']['report'] == 'quality_report.json'


def test_counterfactual_work_identifies_item_keyed_completion():
    step = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    item = 'item_00000002'
    receipt = {'state': 'needs_input', 'quality_findings': [
        {'check': 'template_controls', 'item_id': item, 'required': ['changed', 'invariant']}]}
    task, = step_tasks(step, receipt)
    assert task['scope']['items'] == [item]
    assert task['completion']['binding'] == 'question_quality_controls'
    assert task['completion']['key'] == 'item_id'


@pytest.mark.parametrize('cause', ['dependency', 'supply', 'source_receipt'])
def test_committed_observation_dependency_authorizes_evidence_only_repair(tmp_path, cause):
    class Documents:
        def save(self, name, value):
            pass

        def load(self, name, default=None):
            return {'question_evidence': 'previous_questions.jsonl'}

    plan = {
        'assessment': {'annotations': {}},
        'requirement_contract': {'quantity': {'mode': 'exact'}},
        'steps': [
            {'id': 'collect', 'uses': 'collection.validate'},
            {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}},
            {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}},
            {'id': 'sibling', 'uses': 'collection.validate'},
        ],
    }
    state = {'steps': {
        'collect': {'state': 'completed'},
        'write': {'state': 'needs_evidence', 'result': {
            'state': 'needs_evidence', 'stage': 'S4',
            'issues': [{'check': 'derived_annotation', 'dependency': {'kind': 'public_view_binding'}}],
        }},
        'sibling': {'state': 'completed'},
    }}
    if cause == 'supply':
        result = state['steps']['write']['result']
        result.pop('issues')
        result['selection_witness'] = {'deficits': {'shape': 1}}
    if cause == 'source_receipt':
        report = tmp_path / 'item_quality.json'
        report.write_text(json.dumps({'issues': [{'check': 'source_receipt'}]}))
        state['steps']['write'] = {'state': 'completed'}
        state['steps']['package'] = {'state': 'needs_input', 'result': {'item_quality': str(report)}}
    evidence = tmp_path / 'observations.jsonl'
    evidence.write_text('{}\n')
    changed = prepare_replay(plan, state, {'step': 'collect', 'evidence': str(evidence)},
                             tmp_path, Documents())
    assert changed == {'evidence_by_step': {'collect': str(evidence)}}
    assert state['steps'] == {'sibling': {'state': 'completed'}}


def test_frozen_measurements_override_stalled_question_retry_only_with_pinned_proof(tmp_path):
    from pipelines.benchmark.execution.recovery_tasks import scoped_step_tasks
    from storage.file_versions import file_version

    source = tmp_path / 'episode'
    source.mkdir()
    episode = source / 'episode.json'
    episode.write_text(json.dumps({
        'schema': 'benchforge.registered-native-trajectory/v2', 'id': 'episode', 'succeeded': True,
        'source_task_id': 'scene', 'source_revision': 0,
        'trajectory': [{'step': i, 'jobs': {'sensor_capture': f'job{i}'},
                        'bodies': [{'prim_path': '/a'}]} for i in (1, 2)]}))
    ledger = tmp_path / 'verified.jsonl'
    row = {'row_id': 'one', 'template_id': 'C16-T03', 'provenance': {
        'native_episode_id': 'episode', 'task_id': 'scene', 'revision': 0,
        'retained_frames': [{'batch_id': 'episode', 'job_id': f'job{i}'} for i in (1, 2)]}}
    ledger.write_text(json.dumps(row) + '\n')
    parent = {'state': 'completed', 'evidence': str(ledger), 'evidence_version': file_version(ledger),
              'source_versions': {str(episode): file_version(episode)}}
    step = {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}
    plan = {'steps': [{'id': 'collect', 'uses': 'collection.validate'}, step],
            'evidence_supply': {'C16-T03': {'answer_program': 'c16-t03/v1'}}}
    state = {'steps': {'collect': {'state': 'completed', 'result': parent}}}
    result = {'state': 'needs_input', 'stage': 'S4', 'repair_stalled': True,
              'accepted_collection': str(ledger), 'shortfall': {'C16-T03': 1}}
    task, = scoped_step_tasks(step, result, plan, state, None)
    assert task['target_step'] == 'collect' and task['operation'] == 'replace_collection_evidence'
    assert task['scope']['evidence_rows'] == ['one']
    episode.write_text('{}')
    assert not scoped_step_tasks(step, result, plan, state, None)
    result['issues'] = [{'check': 'derived_annotation', 'template_id': 'C68-T02',
                         'dependency': {'kind': 'native_container_geometry'}, 'evidence_row_id': 'slot'}]
    result['shortfall'] = {'C68-T02': 1}
    task, = scoped_step_tasks(step, result, plan, state, None)
    assert task['target_step'] == 'collect' and task['scope']['evidence_rows'] == ['slot']


def test_illegal_presentation_revision_returns_a_scoped_s5_task(tmp_path, monkeypatch):
    from capabilities.dataset_authoring import production

    root = tmp_path / 'dataset'
    root.mkdir()
    (root / 'quality_report.json').write_text(json.dumps({'execution_mode': 'production', 'shortfall': {}}))
    (root / 'protocols.json').write_text(json.dumps({'templates': [{'id': 'test-template'}]}))
    public = {'item_id': 'item-1', 'template_id': 'test-template', 'media': [], 'assets': [],
              'question_presentation': {
                  'stem': 'Describe the object.', 'response': 'Give a shape name.',
                  'context': [], 'conditions': ['Use the given shape.'], 'options': [], 'media_labels': [],
              }}
    authority = {'item_id': 'item-1', 'quality_input': {}, 'parameters': {}, 'answer': 'cube'}
    (root / 'questions.jsonl').write_text(json.dumps(public) + '\n')
    (root / 'authority.jsonl').write_text(json.dumps(authority) + '\n')
    monkeypatch.setattr(production, 'bind_frozen_public_query', lambda *args: None)
    output = tmp_path / 'package'
    output.mkdir()
    args = {'dataset': str(root), '_item_repairs': {'item-1': {'stem': 'Use /shared/run/view.png.'}}}
    result = package(args, output)
    assert result['state'] == 'needs_input'
    quality = json.loads(Path(result['item_quality']).read_text())
    assert quality['issues_by_check'] == {'item_presentation_rejected': 1}
    assert quality['issues'][0]['item_id'] == 'item-1'
    assert 'Internal paths' in quality['issues'][0]['issue']
    assert not (output / 'repaired-dataset').exists()
    step = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    result['quality_findings'] = quality['issues']
    task, = step_tasks(step, result)
    assert task['completion']['binding'] == 'item_repairs'
    assert task['target_step'] == 'write'
    assert task['scope']['items'] == ['item-1']


def test_counterfactual_and_presentation_have_distinct_targets():
    step = {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    tasks = step_tasks(step, {'state': 'needs_input', 'quality_findings': [
        {'check': 'template_controls', 'item_id': 'control', 'required': ['invariant']},
        {'check': 'blind_answer_disagreement', 'item_id': 'wording'},
        {'check': 'public_binding', 'item_id': 'stale', 'recovery': 'replay_certified_s4'},
        {'check': 'review_finding', 'item_id': 'view', 'recovery': 'revise_question_evidence'},
    ]})
    targets = {task['operation']: (task['completion']['binding'], task['scope']['items']) for task in tasks}
    assert targets == {'supply_counterfactuals': ('question_quality_controls', ['control']),
                       'repair_item_presentation': ('item_repairs', ['wording']),
                       'replay_questions': ('replay_deficient_step', ['stale']),
                       'revise_question_evidence': ('replay_deficient_step', ['view'])}
    assert next(task for task in tasks if task['operation'] == 'supply_counterfactuals')['required'] == {
        'control': ['invariant'],
    }
    assert all(task['target_step'] == 'write' for task in tasks)


@pytest.mark.parametrize('layout', ['inline', 'batch', 'pair', 'wrapped', 'role'])
def test_control_revision_only_unblocks_its_package(tmp_path, layout):
    from pipelines.benchmark.execution.ready_queue import claim_step, package_controls_changed, settle_step

    def package(shard):
        return {'id': 'package_' + shard, 'uses': 'data.package',
                'arguments': {'dataset': '$write_' + shard + '.dataset'}}

    plan = {'requirement_contract': {}, 'steps': [
        {'id': 'write_a', 'uses': 'templates.produce'},
        {'id': 'write_b', 'uses': 'templates.produce'}, package('a'), package('b'),
    ]}
    state = {'steps': {
        f'write_{shard}': {'state': 'completed', 'result': {'item_ids': [shard]}}
        for shard in 'ab'
    }}
    def submit(target):
        ref = {'item_id': target}
        pair = {'changed': ref}
        controls = {'b': pair}
        if layout == 'batch':
            (tmp_path / 'batch.json').write_text(json.dumps(controls))
            controls = 'batch.json'
        elif layout in ('pair', 'wrapped'):
            (tmp_path / 'pair.json').write_text(json.dumps(pair if layout == 'pair' else controls))
            controls = {'b': {'path': 'pair.json'}}
        elif layout == 'role':
            (tmp_path / 'change.json').write_text(json.dumps(ref))
            controls = {'b': {'changed': {'path': 'change.json'}}}
        state['bindings'] = {'question_quality_controls': controls}

    path = tmp_path / 'plan.json'
    submit('old')
    refresh_ready_queue(plan, state, path, workspace=tmp_path)
    for shard in 'ab':
        name = 'package_' + shard
        entry = state['ready_queue']['items'][name]
        entry.update(state='waiting', last_attempt_input_version=entry['input_version'])
        state['steps'][name] = {'state': 'needs_input', 'result': {'wait_for': 'input_revision'}}
    submit('new')
    refresh_ready_queue(plan, state, path, workspace=tmp_path)
    queue = state['ready_queue']['items']
    assert queue['package_a']['state'] == 'waiting'
    assert queue['package_b']['state'] == 'ready'
    assert queue['write_b']['state'] == 'completed'

    claim_step(state, 'package_b', 'worker')
    step = plan['steps'][-1]
    assert not package_controls_changed(step, state, state['bindings'], tmp_path)
    submit('other')
    assert package_controls_changed(step, state, state['bindings'], tmp_path)
    refresh_ready_queue(plan, state, path, workspace=tmp_path)
    settle_step(state, 'package_b', 'waiting')
    queue = refresh_ready_queue(plan, state, path, workspace=tmp_path)['items']
    assert queue['package_b']['state'] == 'ready'


def test_control_file_repair_invalidates_a_duplicate_key_and_pins_the_claim(tmp_path):
    from pipelines.benchmark.execution.ready_queue import claim_step, package_controls_changed

    pair = tmp_path / 'pair.json'
    pair.write_text('{"changed":null,"changed":{"item_id":"other"}}')
    step = {'id': 'p', 'uses': 'data.package'}
    inputs = {'question_quality_controls': {'b': {'path': pair.name}}}
    plan = {'inputs': inputs, 'steps': [step]}
    state = {}
    refresh_ready_queue(plan, state, tmp_path / 'plan.json', workspace=tmp_path)
    claim_step(state, 'p', 'worker')
    assert not package_controls_changed(step, state, inputs, tmp_path)
    pair.write_text('{"changed":{"item_id":"other"}}')
    cache = {}
    assert package_controls_changed(step, state, inputs, tmp_path, cache=cache)
    pair.write_text('{"changed":{"item_id":"different"}}')
    assert cache[pair.resolve()]['changed']['item_id'] == 'other'


def test_role_revision_preserves_only_an_unambiguous_sibling():
    from pipelines.benchmark.execution.control_versions import merge_controls

    prior = {'a': {'changed': 'c.json', 'invariant': 'i.json'}, 'b': 'full.json'}
    assert merge_controls(prior, {'a': {'changed': 'new.json'}}) == {
        'a': {'changed': 'new.json', 'invariant': 'i.json'}, 'b': 'full.json'}
    assert merge_controls(prior, {'a': {'path': 'full.json'}})['a'] == {'path': 'full.json'}


def test_out_of_range_view_returns_a_dependency_without_guessing_camera_number():
    capture = object.__new__(Capture)
    capture.media = [Path('view_0.png')]
    try:
        capture.view(3)
    except ValueError as error:
        assert evidence_finding(error) == {
            'dependency': {'kind': 'public_view_binding', 'index': 3, 'available': 1},
        }
    else:
        raise AssertionError('An unbound public view must not be used')


def test_derived_replay_only_reuses_the_same_certified_dependency(tmp_path):
    public = tmp_path / 'public.png'
    native = tmp_path / 'geometry.json'
    public.write_text('same observation')
    native.write_text('native volume')
    before = {str(public): file_version(public)}
    receipt = {'artifacts': [str(native), str(public)]}
    replay = CollectionReplay(tmp_path, {})
    replay.remember('a', before, {str(native): file_version(native)}, {'truth': 3},
                    certified=replay.certified_files(receipt))
    assert replay.get('a', before) == {'truth': 3}
    native.write_text('new geometry revision')
    assert replay.get('a', before) is None
    replay.remember('untrusted', before, {str(native): file_version(native)}, {'truth': 4})
    assert replay.get('untrusted', before) is None
