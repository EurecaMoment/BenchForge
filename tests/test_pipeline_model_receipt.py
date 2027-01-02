import json

from server.cli import _operation_receipt


def test_large_preflight_preserves_full_saved_receipt_and_reason_counts(tmp_path):
    source_versions = {f'/work/media/{i:04d}.json': ['source' * 300, i] for i in range(1000)}
    issues = [{'check': 'question_and_answer', 'template_id': 'C43-T01', 'item_id': f'q{i}',
               'record': i, 'issue': 'missing public attachment' if i < 950 else 'invalid display type'}
              for i in range(1000)]
    result = {'stage': 'S3', 'state': 'needs_evidence', 'preflight_only': True, 'ready': False,
              'required_items': 1000, 'items': 0, 'shortfall': {'C43-T01': 1000},
              'source_versions': source_versions, 'issues': issues, 'next': 'Preflight the corrected file.',
              'annotation_repair': {'source_kinds': ['program'], 'derivation_field': 'provenance.derivation',
                                    'templates': {'C43-T01': {'native_contract': ['complete']}}}}
    artifact = tmp_path / 'result.json'
    artifact.write_text(json.dumps(result))
    value = {'artifact_dir': str(tmp_path), 'operation_id': 'test', **result}

    assert json.loads(_operation_receipt(value))['result_in_artifact'] is True
    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert model['full_receipt_in'] == str(artifact)
    assert model['shortfall'] == {'C43-T01': 1000}
    assert model['next'] == result['next']
    assert model['source_version_count'] == len(source_versions)
    assert model['issue_counts'] == {'question_and_answer': 1000}
    assert [(row['reason'], row['count'], row['sample']['item_id']) for row in model['issue_reasons']] == [
        ('missing public attachment', 950, 'q0'), ('invalid display type', 50, 'q950')]
    assert model['annotation_repair']['template_count'] == 1
    assert len(json.dumps(model)) < 4096
    assert json.loads(artifact.read_text()) == result
    assert value['source_versions'] == source_versions and value['issues'] == issues


def test_pipeline_status_preserves_step_state_stage_and_exact_small_issue(tmp_path):
    issue = {'check': 'parameters', 'issue': 'Missing input', 'details': {'required': ['evidence']}}
    result = {'stage': 'S3', 'source_versions': {'/work/frame.png': [512, 1]}, 'issues': [issue]}
    value = {'artifact_dir': str(tmp_path), 'state': 'needs_evidence',
             'steps': {'collection': {'state': 'needs_evidence', 'result': result}},
             'outputs': {'collection': result}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    step = model['steps']['collection']
    assert step['state'] == 'needs_evidence'
    assert step['result']['stage'] == 'S3'
    assert step['result']['source_version_count'] == 1
    assert step['result']['issues'] == [issue]
    assert model['outputs'] == {'collection': {'step_result': ['steps', 'collection', 'result']}}
    assert value['steps']['collection']['result']['source_versions'] == {'/work/frame.png': [512, 1]}


def test_many_nested_results_keep_all_step_states_and_the_active_repair(tmp_path):
    completed = {'state': 'completed', 'result': {'stage': 'S2', 'scenes': ['large' * 500] * 20}}
    repair = {'state': 'needs_evidence',
              'result': {'stage': 'S3', 'shortfall': {'C43-T01': 5}, 'next': 'Repair candidate evidence.'}}
    pilot = {'stage': 'S4', 'calibration_candidate': '/work/pilot/question-bank.json', 'dataset': '/work/s4'}
    value = {'artifact_dir': str(tmp_path), 'state': 'needs_evidence',
             'steps': {**{f'scene-{i}': completed for i in range(80)}, 'collection': repair,
                       'questions': {'state': 'completed', 'result': pilot}}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert model['receipt_details_omitted'] is True
    assert model['steps']['collection']['result'] == repair['result']
    assert model['steps']['scene-42'] == {'state': 'completed', 'result': {'stage': 'S2'}}
    assert model['steps']['questions']['result'] == pilot
    assert len(model['steps']) == len(value['steps'])
    assert model['full_receipt_in'] == str(tmp_path / 'result.json')


def test_model_receipt_keeps_shard_context_and_summarizes_durable_queue(tmp_path):
    queue = {'revision': 3, 'items': {f'step_{index}': {
        'state': 'completed', 'stage': 'S3', 'total_elapsed_seconds': 1.25,
    } for index in range(80)}}
    value = {'artifact_dir': str(tmp_path), 'state': 'running', 'ready_queue': queue,
             'active_shard_context': {'step_id': 'collection_2', 'stage': 'S3',
                                    'question_group_ids': ['group_2']}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert 'ready_queue' not in model
    assert model['ready_queue_summary']['counts'] == {'completed': 80}
    assert model['ready_queue_summary']['stage_elapsed_seconds'] == {'S3': 100.0}
    assert model['active_shard_context']['step_id'] == 'collection_2'


def test_compacted_receipt_keeps_action_and_target_without_changing_the_work_key(tmp_path):
    from pipelines.benchmark.execution.recovery_tasks import step_tasks
    from pipelines.benchmark.execution.decision_state import recovery_work

    step = {'id': 'questions_b', 'uses': 'templates.produce'}
    issues = [{'check': 'annotation_source', 'issue': 'Invalid JSON', 'record': n,
               'template_id': 'T', 'item_id': f'q{n}'} for n in range(1, 201)]
    result = {'state': 'needs_input', 'accepted_collection': 'collection.jsonl',
              'submitted_evidence': 'rows.jsonl', 'issues': issues}
    tasks = step_tasks(step, result)
    status = {'artifact_dir': str(tmp_path), 'decision': {'recovery_tasks': tasks},
              'state': 'needs_evidence', 'padding': 'x' * 50000}
    model = json.loads(_operation_receipt(status, model_receipt=True))
    correction, = model['repair_actions']
    assert correction['step'] == 'questions_b'
    assert correction['resume']['binding'] == 'question_evidence_by_step'
    assert correction['source'] == 'rows.jsonl'
    sample, = correction['examples']
    assert sample['count'] == 200 and sample['record'] == 1
    assert 'answer_selector' in sample['fix']
    assert 'fix' not in issues[0]
    counters = {'certified': 200, 'validated': 0, 'packaged': 0}
    previous = recovery_work(tasks, {}, **counters)
    tasks[0].pop('corrections')
    assert previous['tasks'][0]['corrections'][0]['count'] == 200
    updated = recovery_work(tasks, previous, **counters)
    assert updated['revision'] == previous['revision']
    assert 'corrections' not in updated['tasks'][0]


def test_prior_task_and_oversized_receipt_retain_correction(tmp_path):
    task = {'step': 'draft', 'operation': 'repair_questions', 'checks': ['annotation_source'],
            'completion': {'binding': 'question_evidence_by_step', 'step': 'draft'}}
    value = {'artifact_dir': str(tmp_path), 'decision': {'recovery_tasks': [task],
             'issues': {'draft': {'issue': 'Extra data'}}}, 'steps': {},
             'active_shard_context': {'detail': 'x' * 1100000}}
    model = json.loads(_operation_receipt(value, model_receipt=True))
    assert 'provenance.path' in model['repair_actions'][0]['examples'][0]['fix']
    assert 'count' not in model['repair_actions'][0]['examples'][0]
    assert 'result_path' in model


def test_choice_rejection_explains_zero_and_multiple_matches():
    import pytest
    from capabilities.dataset_authoring.route_graph import unique_choice

    choices = {'A': 1, 'B': 2}
    with pytest.raises(ValueError, match='0 options match.*Add'):
        unique_choice(choices, lambda value: value > 2)
    with pytest.raises(ValueError, match='2 options match.*Replace'):
        unique_choice(choices, lambda value: value <= 2)
    assert unique_choice(choices, lambda value: value == 1) == {'choice_id': 'A'}


def test_actionable_failures_precede_shortfalls_in_parallel_receipt(tmp_path):
    tasks = [{'operation': 'collect_evidence', 'scope': {'missing': {'T': 2}}, 'step': str(i)}
             for i in range(3)]
    tasks.append({'operation': 'repair_questions', 'step': 'items'})
    receipt = {'artifact_dir': str(tmp_path), 'decision': {'recovery_tasks': tasks,
               'issues': {'items': {'issue': 'Missing binding'}}}}
    actions = json.loads(_operation_receipt(receipt, model_receipt=True))['repair_actions']
    assert len(actions) == 3
    assert actions[0]['step'] == 'items'
    assert actions[1]['missing'] == {'T': 2}
    assert 'deficits' in actions[1]['fix']


def test_collection_corrections_distinguish_duplicate_rows_and_source_binding():
    from pipelines.benchmark.execution.recovery_tasks import correction_samples

    samples = correction_samples([
        {'check': 'duplicate_observation', 'issue': 'Duplicate', 'record': 3},
        {'check': 'collected_observation', 'issue': 'Missing source', 'record': 4},
        {'check': 'new_check', 'issue': 'Unrecognized condition', 'record': 5},
    ])
    assert 'different accepted view' in samples[0]['fix']
    assert 'task_id' in samples[1]['fix']
    assert 'same step' in samples[2]['fix']


def test_surplus_observations_do_not_renew_other_templates_recovery_budget():
    from pipelines.benchmark.execution.decision_state import transition

    plan = {'requirement_contract': {'quantity': {'mode': 'minimum'}},
            'inputs': {'selections': [{'template_ids': ['A', 'B'], 'count': 8}]},
            'steps': [{'id': 'collect', 'uses': 'collection.validate'}]}
    result = {'state': 'needs_evidence', 'per_template': {'A': 7, 'B': 1}, 'shortfall': {'B': 3}, 'required_items': 8}
    state = {'contract_rev': 1, 'steps': {'collect': {'state': 'needs_evidence', 'result': result}},
             'dispatch_budget': {'reserved': {}, 'spent': 1, 'limits': {}}}
    before = transition(plan, state)['decision']
    assert before['certified'] == 8
    assert before['certified_coverage'] == 5
    assert before['evidence_shortfall'] == {'B': 3}
    result['per_template']['A'] += 1
    after = transition(plan, state)['decision']
    assert after['certified'] == 9
    assert after['recovery_revision'] == before['recovery_revision']
    result['per_template']['B'] += 1
    result['shortfall']['B'] -= 1
    final = transition(plan, state)['decision']
    assert final['certified_coverage'] == 6
    assert final['recovery_revision'] > before['recovery_revision']


def test_optional_native_replay_requires_the_same_certified_collection(tmp_path):
    from copy import deepcopy
    from unittest.mock import Mock

    import pytest

    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks
    from pipelines.benchmark.execution.targeted_replay import prepare_replay
    from storage.file_versions import file_version

    source = tmp_path / 's3.jsonl'
    source.write_text(json.dumps({'row_id': 'r', 'template_id': 'C01-T01'}) + '\n')
    receipt = {'state': 'completed', 'validation_contract': 'benchforge.observation-collection/v1',
               'evidence': str(source), 'evidence_version': file_version(source)}
    documents = Mock()
    documents.load.side_effect = AssertionError("S3 result.json is a projection, not a database document")
    plan = {'assessment': True, 'inputs': {'seed': 12, 'selections': [
        {'template_ids': ['C01-T01'], 'count': 1}]}, 'steps': [
            {'id': 'obs', 'uses': 'collection.validate'},
            {'id': 'items', 'uses': 'templates.produce', 'arguments': {
                'evidence': '$obs.evidence', 'selections': '$inputs.selections'}}]}
    state = {'steps': {'obs': {'state': 'completed', 'result': receipt},
                       'items': {'state': 'needs_input', 'result': {
                           'state': 'needs_input', 'authoring_required': True}}}}
    from pipelines.benchmark.execution.native_draft import initial_draft_steps

    pending = {**state, 'state': 'needs_evidence', 'execution_mode': 'production'}
    approved = {**plan, 'requirement_contract': {'items': 1}}
    assert initial_draft_steps(approved, pending) == {'items'}
    assert not initial_draft_steps(plan, pending)
    assert not initial_draft_steps(approved, {**pending, 'dispatch_budget': {'reserved': {'obs': 1}}})
    assert not initial_draft_steps(approved, {**pending, 'native_draft_sources': {'items': str(source)}})
    assert not initial_draft_steps(approved, {**pending, 'bindings': {'question_evidence': 'custom.jsonl'}})
    state['native_draft_sources'] = {'items': str(source)}
    state['native_draft_outcomes'] = {'items': {'source': str(source), 'state': 'preparation_failed'}}
    task, = readiness_tasks(plan, state)
    request = task['completion']['automatic_bindings']['replay_deficient_step']
    stale = deepcopy(state)
    changes = prepare_replay(plan, state, request, tmp_path, documents, automatic=True)
    assert state['native_draft_outcomes']['items']['state'] == 'prepared'
    assert 'automatic_bindings' not in readiness_tasks(plan, state)[0]['completion']
    with open(changes['question_evidence_by_step']['items']) as stream:
        assert json.load(stream) == {'evidence_row_id': 'r', 'native_question': True,
                                     'question_spec': {'difficulty': {'seed': 12, 'slot': 0}}}
    source.write_text('{}\n')
    with pytest.raises(ValueError, match='Refresh'):
        prepare_replay(plan, stale, request, tmp_path, documents, automatic=True)
    assert stale['native_draft_outcomes']['items']['state'] == 'preparation_failed'
    assert 'automatic_bindings' not in readiness_tasks(plan, stale)[0]['completion']
    documents.load.assert_not_called()
    state['steps']['items']['state'] = 'completed'
    with pytest.raises(ValueError, match='unfinished'):
        prepare_replay(plan, state, request, tmp_path, documents)


def test_status_repairs_obsolete_actions_without_creating_an_execution(tmp_path):
    from copy import deepcopy
    from pipelines.benchmark.execution.runner import status
    from storage.artifacts import write

    report = tmp_path / 'quality.json'
    finding = {'item_id': 'item_1', 'check': 'item_presentation_rejected'}
    write(report, {'issues': [{**finding, 'issue':
                              'Item repair may only reorder existing choices with their original identifiers'}]})
    result = {'state': 'needs_input', 'item_quality': str(report), 'quality_findings': [finding]}
    plan = {'assessment': True, 'requirement_contract': {'quantity': {'mode': 'minimum'}},
            'inputs': {'selections': [{'template_ids': ['A'], 'count': 1}]},
            'steps': [{'id': 'q', 'uses': 'templates.produce'},
                      {'id': 'pkg', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}]}
    old = {'schema': 'benchforge.decision/v2', 'state_rev': 7, 'contract_rev': 1,
           'next_action': 'dispatch_recovery', 'recovery_revision': 3}
    state = {'state': 'needs_evidence', 'state_rev': 7, 'contract_rev': 1,
             'steps': {'pkg': {'state': 'needs_input', 'result': result}},
             'decision': deepcopy(old), 'dispatch_budget': {'reserved': {}, 'spent': 0, 'limits': {}}}
    write(tmp_path / 'state.json', state)
    write(tmp_path / 'plan.json', plan)
    view = status({'run': str(tmp_path)})['decision']
    assert view == status({'run': str(tmp_path)})['decision']
    assert view['state_rev'] == 7
    assert view['recovery_work']['revision'] == 4
    assert view['recovery_tasks'][0]['operation'] == 'revise_question_evidence'
    assert json.loads((tmp_path / 'state.json').read_text()) == state


def test_automatic_draft_keeps_partial_success_and_never_loops_on_a_frozen_source():
    from pipelines.benchmark.execution.targeted_replay import certified_replays

    plan = {'assessment': True, 'steps': [
        {'id': 'observations', 'uses': 'collection.validate'},
        {'id': 'q', 'uses': 'templates.produce', 'arguments': {'evidence': '$observations.evidence',
            'selections': [{'template_ids': ['C01-T01'], 'count': 3}]}}]}
    result = {'accepted_collection': 'v1', 'items': 0, 'issues': [{'check': 'annotation_fields'}]}
    source = {'evidence': 'v1'}
    state = {'execution_mode': 'production', 'state': 'needs_evidence', 'steps': {
        'observations': {'state': 'completed', 'result': source},
        'q': {'state': 'needs_evidence', 'result': result}}}
    assert certified_replays(plan, state) == [{'step': 'q', 'question_evidence': 'auto:native'}]
    state['native_draft_sources'] = {'q': 'v1'}
    assert not certified_replays(plan, state)
    result['accepted_collection'] = source['evidence'] = 'v2'
    assert certified_replays(plan, state)
    result['items'] = 1
    assert not certified_replays(plan, state)
    state['state'] = 'paused'
    result['items'] = 0
    assert not certified_replays(plan, state)


def test_native_recovery_preserves_versioned_rows_slots_and_unconsumed_inputs(tmp_path):
    from unittest.mock import Mock

    import pytest

    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks
    from pipelines.benchmark.execution.targeted_replay import certified_replays, prepare_replay
    from storage.file_versions import file_version

    source = tmp_path / 'observations.jsonl'
    source.write_text(''.join(json.dumps({'row_id': key, 'template_id': 'C01-T01'}) + '\n' for key in 'abc'))
    receipt = {'state': 'completed', 'validation_contract': 'benchforge.observation-collection/v1',
               'evidence': str(source), 'evidence_version': file_version(source)}
    docs = Mock()
    docs.load.return_value = receipt
    plan = {'assessment': True, 'inputs': {'seed': 12, 'selections': [
        {'template_ids': ['C01-T01'], 'count': 3}]}, 'steps': [
            {'id': 'obs', 'uses': 'collection.validate'},
            {'id': 'items', 'uses': 'templates.produce', 'arguments': {
                'evidence': '$obs.evidence', 'selections': '$inputs.selections'}}]}
    prior = tmp_path / 'authored.jsonl'
    accepted = {'evidence_row_id': 'c', 'question_spec': {'difficulty': {'slot': 1, 'seed': 12},
                                                        'stem': 'Keep this accepted question.'}}
    previous = json.dumps(accepted) + '\n{}\n'
    prior.write_text(previous)
    result = {'state': 'needs_evidence', 'accepted_collection': str(source), 'evidence': str(prior),
              'submitted_evidence': str(prior), 'evidence_version': file_version(prior), 'submitted_rows': 2,
              'items': 1, 'required_items': 3, 'issues': [{'record': 2, 'check': 'annotation_fields'}]}
    state = {'execution_mode': 'production', 'state': 'needs_evidence', 'steps': {
        'obs': {'state': 'completed', 'result': receipt},
        'items': {'state': 'needs_evidence', 'result': result}}}
    state['bindings'] = {'question_evidence_by_step': {'items': 'new-unvalidated.jsonl'}}
    assert not certified_replays(plan, state)
    state['bindings']['question_evidence_by_step']['items'] = str(prior)
    request, = certified_replays(plan, state)
    changes = prepare_replay(plan, state, request, tmp_path, docs, automatic=True)
    with open(changes['question_evidence_by_step']['items']) as stream:
        rows = [json.loads(line) for line in stream]
    assert rows[1] == accepted
    assert [row['evidence_row_id'] for row in rows] == ['a', 'c', 'b']
    assert [row['question_spec']['difficulty']['slot'] for row in rows] == [0, 1, 2]
    assert prior.read_text() == previous
    assert not certified_replays(plan, state)
    assert all('automatic_bindings' not in task['completion'] for task in readiness_tasks(plan, state))
    state.pop('native_draft_sources')
    prior.write_text(previous + '{}\n')
    with pytest.raises(ValueError, match='Refresh'):
        prepare_replay(plan, state, request, tmp_path, docs, automatic=True)
    assert not certified_replays(plan, state)


def test_native_retry_after_rejected_explicit_shard_and_legacy_preparation_failure(tmp_path):
    from time import monotonic
    from unittest.mock import patch

    from pipelines.benchmark.execution import runner
    from pipelines.benchmark.execution.documents import RunDocuments
    from pipelines.benchmark.execution.targeted_replay import certified_replays, prepare_replay
    from storage.file_versions import file_version

    source = tmp_path / 's3.jsonl'
    source.write_text(json.dumps({'row_id': 'a', 'template_id': 'C14-T01'}) + '\n')
    receipt = {'state': 'completed', 'validation_contract': 'benchforge.observation-collection/v1',
               'evidence': str(source), 'evidence_version': file_version(source)}
    authored = tmp_path / 'submitted.jsonl'
    authored.write_text('{}\n')
    plan = {'assessment': True, 'inputs': {'seed': 12, 'selections': [
        {'template_ids': ['C14-T01'], 'count': 1}]}, 'steps': [
            {'id': 'obs', 'uses': 'collection.validate'},
            {'id': 'items', 'uses': 'templates.produce', 'arguments': {
                'evidence': '$obs.evidence', 'selections': '$inputs.selections'}}]}
    docs = RunDocuments(tmp_path)
    docs.save('plan.json', plan)
    docs.save('steps/obs/result.json', receipt)
    result = {'state': 'needs_evidence', 'stage': 'S4', 'accepted_collection': str(source),
              'evidence': str(authored), 'submitted_evidence': str(authored),
              'evidence_version': file_version(authored), 'shortfall': {'C14-T01': 1},
              'issues': [{'record': 1, 'check': 'derived_annotation'}], 'items': 0}
    bindings = {'question_evidence_by_step': {'items': str(authored)}}
    state = {'execution_mode': 'production', 'state': 'needs_evidence', 'bindings': bindings,
             'ready_queue': {'items': {'items': {'state': 'waiting'}}},
             'native_draft_sources': {'items': str(source)}, 'steps': {
                 'obs': {'state': 'completed', 'result': receipt},
                 'items': {'state': 'needs_evidence', 'result': result}}}
    args = {'plan': str(tmp_path / 'plan.json'), 'run': str(tmp_path), '_workspace': str(tmp_path),
            '_soft_deadline': monotonic() + 60, 'bindings': bindings}
    with patch.object(runner, '_run_locked_impl', return_value=state) as execute:
        runner._run_locked(args, tmp_path, None, None)
        assert execute.call_count == 2
        assert execute.call_args_list[0].args[0]['bindings'] == bindings
        assert execute.call_args_list[1].args[0]['bindings'] == {}
        assert execute.call_args_list[1].kwargs['native_targets'] == {'items'}
    request, = certified_replays(plan, state)
    changes = prepare_replay(plan, state, request, tmp_path, docs, automatic=True)
    assert state['native_draft_outcomes']['items']['ledger'] == changes['question_evidence_by_step']['items']
    assert not certified_replays(plan, state)
    assert authored.read_text() == '{}\n'
    state.pop('native_draft_outcomes')
    for updates in ({'issues': []}, {'shortfall': {}}, {'stage_review': {'can_continue': False}},
                    {'submitted_evidence': str(source)}):
        rejected = {**state, 'steps': {**state['steps'], 'items': {
            'state': 'needs_evidence', 'result': {**result, **updates}}}}
        with patch.object(runner, '_run_locked_impl', return_value=rejected) as execute:
            runner._run_locked(args, tmp_path, None, None)
            assert execute.call_count == 1


def test_native_repair_keeps_unaffected_positions_and_certified_holes(tmp_path):
    from pathlib import Path

    from pipelines.benchmark.execution.native_draft import write_native_draft
    from storage.file_versions import file_version

    source = tmp_path / 'observations.jsonl'
    source.write_text(''.join(json.dumps({'row_id': key, 'template_id': 'C14-T01'}) + '\n'
                              for key in ('extra', 'a', 'b', 'c', 'd')))
    ledger = tmp_path / 'questions.jsonl'
    rows = [{'evidence_row_id': 'a'}, {'evidence_row_id': 'd', 'question': 'rejected'},
            {'evidence_row_id': 'c'}, {'evidence_row_id': 'b', 'question': 'rejected'}]
    ledger.write_text('\n\n'.join(map(json.dumps, rows)) + '\n')
    receipt = {'state': 'completed', 'validation_contract': 'benchforge.observation-collection/v1',
               'evidence': str(source), 'evidence_version': file_version(source)}
    result = {'state': 'needs_evidence', 'accepted_collection': str(source),
              'submitted_evidence': str(ledger), 'evidence': str(ledger), 'evidence_version': file_version(ledger),
              'required_items': 4, 'items': 2, 'submitted_rows': 4, 'issues': [{'record': 3}, {'record': 7}]}
    step = {'id': 'items', 'uses': 'templates.produce', 'question_group_slot_start': 6,
            'arguments': {'selections': '$inputs.selections', 'evidence': '$obs.evidence'}}
    plan = {'inputs': {'seed': 12, 'selections': [{'template_ids': ['C14-T01'], 'count': 4}]}, 'steps': [step]}
    state = {'steps': {'obs': {'state': 'completed', 'result': receipt}, 'items': {'result': result}}}

    def replay():
        path = Path(write_native_draft(tmp_path, step, plan, state))
        return [json.loads(line) for line in path.read_text().splitlines()]

    draft = replay()
    assert [row['evidence_row_id'] for row in draft] == ['a', 'd', 'c', 'b']
    assert draft[0] == rows[0] and draft[2] == rows[2]
    for slot in (1, 3):
        assert draft[slot] == {'native_question': True, 'evidence_row_id': rows[slot]['evidence_row_id'],
                               'question_spec': {'difficulty': {'seed': 12, 'slot': slot + 6}}}

    rows[2]['question_spec'] = {'difficulty': {'seed': 12, 'slot': 7}}
    ledger.write_text(json.dumps(rows[0]) + '\n\n{broken\n\n' + json.dumps(rows[2]) +
                      '\n\n' + json.dumps({'evidence_row_id': 'c'}) + '\n')
    result['evidence_version'] = file_version(ledger)
    draft = replay()
    assert draft[0] == rows[0] and draft[2] == rows[2]
    assert draft[1]['question_spec']['difficulty']['slot'] == 6
    assert draft[3]['question_spec']['difficulty']['slot'] == 9
    assert len({row['evidence_row_id'] for row in draft}) == len(draft) == 4


def test_native_completion_preserves_valid_prefix_and_requires_new_progress(tmp_path):
    from pathlib import Path

    from pipelines.benchmark.execution.native_draft import rejected_draft_steps
    from pipelines.benchmark.execution.targeted_replay import certified_replays, prepare_replay
    from storage.file_versions import file_version

    source = tmp_path / 'observations.jsonl'
    source.write_text(''.join(json.dumps({'row_id': key, 'template_id': 'C24-T03'}) + '\n'
                              for key in ('a', 'b', 'c', 'd', 'spare')))
    receipt = {'state': 'completed', 'validation_contract': 'benchforge.observation-collection/v1',
               'evidence': str(source), 'evidence_version': file_version(source)}
    prior = tmp_path / 'questions.jsonl'
    prefix = [{'evidence_row_id': 'd', 'question_spec': {'difficulty': {'seed': 7, 'slot': 3}}},
              {'evidence_row_id': 'b', 'question_spec': {'stem': 'Existing approved question'}}]
    prior.write_text(''.join(json.dumps(row) + '\n' for row in prefix))
    result = {'state': 'needs_evidence', 'stage': 'S4', 'accepted_collection': str(source),
              'submitted_evidence': str(prior), 'evidence': str(prior), 'evidence_version': file_version(prior),
              'required_items': 4, 'items': 2, 'submitted_rows': 2, 'shortfall': {'C24-T03': 2}}
    step = {'id': 'items', 'uses': 'templates.produce',
            'arguments': {'selections': '$inputs.selections', 'evidence': '$obs.evidence'}}
    plan = {'assessment': True, 'inputs': {'seed': 7, 'selections': [
        {'template_ids': ['C24-T03'], 'count': 4}]}, 'steps': [step]}
    submitted = {'items': str(prior)}
    state = {'execution_mode': 'production', 'state': 'needs_evidence',
             'steps': {'obs': {'state': 'completed', 'result': receipt},
                       'items': {'state': 'needs_evidence', 'result': result}},
             'ready_queue': {'items': {'items': {'state': 'waiting'}}},
             'bindings': {'question_evidence_by_step': submitted},
             'native_draft_sources': {'items': str(source)},
             'native_draft_outcomes': {'items': {'source': str(source), 'state': 'prepared', 'ledger': 'old.jsonl'}}}
    assert rejected_draft_steps(plan, state, submitted, tmp_path) == {'items'}
    request, = certified_replays(plan, state)
    changes = prepare_replay(plan, state, request, tmp_path, None, automatic=True)
    draft = Path(changes['question_evidence_by_step']['items'])
    rows = list(map(json.loads, draft.read_text().splitlines()))
    assert rows[:2] == prefix
    assert [row['evidence_row_id'] for row in rows[2:]] == ['a', 'c']
    assert {row['question_spec']['difficulty']['slot'] for row in rows[2:]} == {0, 2}
    assert not certified_replays(plan, state)
    other = tmp_path / 'renamed.jsonl'
    other.write_bytes(prior.read_bytes())
    submitted['items'] = str(other)
    result.update(submitted_evidence=str(other), evidence=str(other), evidence_version=file_version(other))
    assert not certified_replays(plan, state)
    result.update(items=3, submitted_rows=3, shortfall={'C24-T03': 1})
    assert certified_replays(plan, state) == [request]
    result['shortfall'] = {'C24-T03': 2}
    assert not certified_replays(plan, state)


def test_legacy_duplicate_ids_stay_ambiguous_with_distinct_replay_addresses(tmp_path):
    from pipelines.benchmark.execution.source_collection import addressable_observations

    rows = [{'row_id': 'old'}, {'row_id': 'old'}, {'item_id': 'observation-row-2'},
            {'row_id': 'unique'}, {}]
    resolved = list(addressable_observations(rows))
    assert len({row['row_id'] for row in resolved}) == len(rows)
    assert all(row['row_id'] != 'old' for row in resolved)
    assert resolved[2]['row_id'] == 'observation-row-2'
    assert resolved[3] == rows[3]
    assert resolved == list(addressable_observations(resolved))


def test_regressed_questions_reuse_only_a_current_version_of_the_same_source(tmp_path):
    from types import SimpleNamespace

    from pipelines.benchmark.execution.native_draft import retain_partial, retained_input
    from storage.file_versions import file_version

    ledger = tmp_path / 'questions.jsonl'
    ledger.write_text('{}')
    accepted = {'stage': 'S4', 'items': 3, 'required_items': 4, 'state': 'needs_evidence',
                'evidence': str(ledger), 'evidence_version': file_version(ledger),
                'accepted_collection': 'frozen-1'}
    earlier = {'result': accepted}
    docs = SimpleNamespace(step_receipts={'questions': ('path', earlier)}, load=lambda key: earlier)
    failed = {**accepted, 'items': 0}
    retain_partial(failed, accepted, docs, 'questions')
    assert failed['items'] == 0
    assert retained_input(failed, docs) == accepted
    other = {**failed, 'accepted_collection': 'frozen-2'}
    assert retained_input(other, docs) == other
    ledger.write_text('changed')
    assert retained_input(failed, docs) == failed


def test_collection_update_allows_only_independent_native_drafts():
    from pipelines.benchmark.execution.native_draft import independent_drafts

    plan = {'steps': [
        {'id': name, 'uses': 'templates.produce', 'arguments': {'evidence': '$' + name + '_source.evidence'}}
        for name in ('left', 'right', 'third')
    ]}
    drafts = [{'step': name, 'question_evidence': 'auto:native'} for name in ('left', 'right', 'third')]
    requests = [*drafts, {'step': 'right'}]
    bindings = {'evidence_by_step': {'left_source': 'new.jsonl'}}
    assert independent_drafts(plan, requests, bindings) == drafts[1:]
    bindings['question_evidence_by_step'] = {'third': 'edited.jsonl'}
    assert independent_drafts(plan, requests, bindings) == [drafts[1]]


def test_pending_context_and_matching_completions_reference_the_exact_snapshot(tmp_path):
    from copy import deepcopy

    completion = {'tool': 'run', 'step': 'sample', 'binding': 'by_step',
                  'preflight': {'request': {'candidates': [{'task_id': 'source', 'revision': 2}]}}}
    task = {'id': 'sample/collect', 'operation': 'collect_evidence', 'step': 'sample',
            'completion': completion, 'scope': {'missing': {'T': 1}, 'items': ['q9'], 'rows': [3]}}
    packet = {'step_id': 'sample', 'template_ids': ['T'], 'step_arguments': {'evidence': 'rows'},
              'template_contracts': [{'id': 'T', 'replay_contract': 'x' * 60000}],
              'latest_result': {'state': 'needs_evidence', 'shortfall': {'T': 1}}}
    value = {'artifact_dir': str(tmp_path), 'state_rev': 87, 'pending_shard_contexts': [packet],
             'decision': {'state_rev': 87, 'recovery_work': {'revision': 6, 'tasks': [task]},
                          'recovery_tasks': [task]}}
    initial = deepcopy(value)
    (tmp_path / 'result.json').write_text(json.dumps(value))
    model = json.loads(_operation_receipt(value, model_receipt=True))
    assert len(json.dumps(model)) < 4096
    assert value == initial
    assert model['decision']['recovery_work'] == initial['decision']['recovery_work']
    assert model['state_rev'] == model['decision']['state_rev'] == 87
    assert model['decision']['recovery_tasks'][0]['scope'] == task['scope']
    context, = model['pending_shard_contexts']
    assert context['step_arguments'] == packet['step_arguments']
    assert context['latest_result'] == packet['latest_result']
    assert context['context_in_full_receipt'] == ['pending_shard_contexts', 0]
    for row in (model['repair_actions'][0], model['decision']['recovery_tasks'][0]):
        node = model
        for key in row['completion_in_this_receipt']:
            node = node[key]
        assert node == completion
    assert model['repair_actions'][0]['resume']['binding'] == 'by_step'


def test_changed_ambiguous_and_legacy_recovery_retain_inline_parameters():
    from server.pipeline_receipt import reference_model_details

    task = {'step': 'a', 'operation': 'collect_evidence',
            'completion': {'tool': 'run', 'binding': 'by_step', 'preflight': {'revision': 7}}}
    stale = dict(task, completion={'preflight': {'revision': 6}})
    for tasks in ([], [stale], [task, task]):
        receipt = {'decision': {'recovery_work': {'tasks': tasks}, 'recovery_tasks': [task]}}
        assert reference_model_details(receipt) == receipt


def test_large_contiguous_scope_round_trips_and_sparse_identifiers_survive(tmp_path):
    rows = list(range(5, 9005))
    sparse = rows[:80] + rows[83:98]
    items = ['item-a', 'item-b']
    task = {'step': 'repair', 'scope': {'rows': rows, 'items': items}, 'dependencies': [{'id': i} for i in rows]}
    other = {'step': 'other', 'scope': {'rows': sparse}}
    work = {'revision': 4, 'tasks': [{'step': task['step'], 'scope': task['scope']}, other]}
    receipt = {'artifact_dir': str(tmp_path), 'decision': {'recovery_tasks': [task, other], 'recovery_work': work}}
    (tmp_path / 'result.json').write_text(json.dumps(receipt))
    text = _operation_receipt(receipt, model_receipt=True)
    assert len(text.encode()) < 4096
    decision = json.loads(text)['decision']
    for projected in (decision['recovery_tasks'], decision['recovery_work']['tasks']):
        compact = projected[0]['scope']['rows']
        start, end = compact['inclusive_range']
        assert compact['length'] == len(rows)
        assert list(range(start, end + 1)) == rows
        assert projected[0]['scope']['items'] == items
        assert projected[1] == other
    assert decision['recovery_tasks'][0]['dependencies_in_full_receipt'] == [
        'decision', 'recovery_tasks', 0, 'dependencies']
    assert work['tasks'][0]['scope']['rows'] == rows
