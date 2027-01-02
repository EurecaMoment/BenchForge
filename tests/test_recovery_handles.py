"""Versioned dispatch uses the same authoritative receipt as ordinary production."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from pipelines.benchmark.execution import runner
from pipelines.benchmark.execution.decision_state import transition
from pipelines.benchmark.execution.recovery_handles import resolve_recovery
from server.cli import _operation_receipt


def production(tmp_path):
    plan = {
        'requirement_contract': {'quantity': {'mode': 'exact'}, 'limits': {}},
        'assessment': {'dataset': {}},
        'inputs': {'selections': [{'template_ids': ['C15-T01'], 'count': 2}]},
        'steps': [{'id': 'collect', 'uses': 'collection.validate', 'arguments': {
            'validation_contract': 'benchforge.observation-collection/v1', 'evidence_template': 'C15-T01',
            'scene_sources': [{'task_id': 'scene', 'revision': 1}]}}],
    }
    state = {'contract_rev': 1, 'state': 'needs_evidence',
             'run_path': str(tmp_path / 'run'), 'source_plan': str(tmp_path / 'plan.json'),
             'dispatch_budget': {'reserved': {}, 'spent': 1, 'limits': {}},
             'steps': {'collect': {'state': 'needs_evidence', 'result': {
                 'stage': 'S3', 'state': 'needs_evidence', 'shortfall': {'C15-T01': 2},
                 'per_template': {}, 'items': 0, 'required_items': 2}}}}
    transition(plan, state)
    return plan, state


def test_authoring_closes_only_the_same_pending_observation_once(tmp_path):
    plan, state = production(tmp_path)
    link = {'observation_step': 'collect', 'template_id': 'C15-T01', 'evidence_row_id': 'r1', 'evidence_id': 'a'}
    proof = {'pending': 2, 'rows': [dict(link, status='pending'),
                                     dict(link, status='pending', evidence_row_id='r2')]}
    state['steps']['collect'] = {'state': 'completed', 'result': {'measurement_feasibility': proof}}
    plan['steps'].append({'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}})
    completions = {'one': link, 'two': link,
                   'three': dict(link, observation_step='other', evidence_row_id='r2'),
                   'four': {'item_id': 'draft', 'actions': ['verify_oracle']}}
    state['steps']['write'] = {'state': 'completed', 'result': {'completed_measurements': completions}}
    counts = transition(plan, state)['decision']['measurement_feasibility']
    assert counts['completed_in_authoring'] == counts['pending'] == 1
    proof['rows'][0]['evidence_id'] = 'replacement'
    counts = transition(plan, state)['decision']['measurement_feasibility']
    assert counts['pending'] == 2 and counts['ready'] == 0


def test_pipeline_receipt_round_trip_rejects_stale_or_cross_run_handles(tmp_path, monkeypatch):
    plan, state = production(tmp_path)
    path = tmp_path / 'plan.json'
    path.write_text(json.dumps(plan))
    directory = tmp_path / 'operations' / 'request'
    directory.mkdir(parents=True)
    monkeypatch.setattr(runner, 'load_policy', lambda *_: {'execution_mode': 'exploration'})
    worker = Mock(return_value=state['steps']['collect']['result'])
    monkeypatch.setattr(runner, 'execute_step', worker)

    def execute(run, **bindings):
        return runner.pipeline_run({'plan': str(path), 'run': str(tmp_path / run), 'bindings': bindings}, directory)

    first = execute('run')
    other = execute('other')
    model = json.loads(_operation_receipt({**first, 'artifact_dir': str(directory)}, model_receipt=True))
    task, = model['decision']['recovery_work']['tasks']
    request = {'task_id': task['task_id'], 'state_rev': model['decision']['state_rev'], 'value': ['new.jsonl']}
    assert other['state_rev'] == request['state_rev']
    assert other['decision']['recovery_work']['tasks'][0]['task_id'] != request['task_id']
    ledger = tmp_path / 'new.jsonl'
    ledger.write_text('{"template_id":"C15-T01"}')
    with pytest.raises(ValueError, match='Unknown or ambiguous'):
        execute('other', recovery=request)
    with pytest.raises(ValueError, match='Stale recovery'):
        execute('run', recovery={**request, 'state_rev': True})
    with pytest.raises(ValueError, match='independently'):
        execute('run', recovery=request, item_repairs={})
    with pytest.raises(ValueError, match='optional value'):
        execute('run', recovery={**request, 'step': 'another'})
    assert worker.call_count == 2
    updated = execute('run', recovery=request)
    assert updated['state_rev'] > request['state_rev']
    assert 'recovery' not in updated['bindings']
    assert worker.call_count == 3
    assert worker.call_args.args[0]['id'] == 'collect'
    candidate = Path(worker.call_args.args[1]['evidence'])
    assert json.loads(candidate.read_text()) == json.loads(ledger.read_text())
    with pytest.raises(ValueError, match='Stale recovery'):
        execute('run', recovery=request)
    assert worker.call_count == 3


def test_handle_remains_valid_only_while_its_own_dependencies_are_current(tmp_path):
    plan, state = production(tmp_path)
    work = state['decision']['recovery_work']['tasks'][0]
    request = {'state_rev': state['state_rev'], 'task_id': work['task_id'], 'value': ['new.jsonl']}
    state['ready_queue'] = {'items': {'unrelated': {'state': 'completed', 'attempt': 5}}}
    transition(plan, state)
    assert resolve_recovery(plan, state, request) == {'evidence_by_step': {'collect': ['new.jsonl']}}
    state['ready_queue']['items']['collect'] = {'state': 'waiting', 'attempt': 2}
    transition(plan, state)
    assert work['route_id'] == state['decision']['recovery_work']['tasks'][0]['route_id']
    with pytest.raises(ValueError, match='Stale recovery'):
        resolve_recovery(plan, state, request)


def test_legacy_receipt_refresh_and_batch_resolution(tmp_path):
    plan, state = production(tmp_path)
    second = deepcopy(plan['steps'][0])
    second['id'] = 'second'
    plan['steps'].append(second)
    state['steps']['second'] = deepcopy(state['steps']['collect'])
    transition(plan, state)
    requests = [{'state_rev': state['state_rev'], 'task_id': task.pop('task_id'), 'value': ['one.jsonl']}
                for task in state['decision']['recovery_work']['tasks']]
    assert resolve_recovery(plan, state, requests) == {
        'evidence_by_step': {'collect': ['one.jsonl'], 'second': ['one.jsonl']}}
    with pytest.raises(ValueError, match='distinct recovery'):
        resolve_recovery(plan, state, requests[:1] * 2)
    state['steps']['collect']['result']['shortfall']['C15-T01'] = 1
    with pytest.raises(ValueError, match='Unknown or ambiguous'):
        resolve_recovery(plan, state, requests[0])


def test_paused_reserve_changes_recovery_shape_and_rejects_old_handle(tmp_path):
    plan, state = production(tmp_path)
    task = state['decision']['recovery_work']['tasks'][0]
    old = task['task_id']
    state['candidate_progress'] = {'collect': {'lane': 'fallback', 'stopped': True}}
    plan['evidence_supply'] = {'C15-T01': {'answer_program': 'c15-t01/v1'}}
    transition(plan, state)
    task = state['decision']['recovery_work']['tasks'][0]
    assert task['task_id'] != old
    assert task['completion']['submission'] == 'complete_ledger'
    assert 'Submit an array' not in task['completion']['value']
    ref = {'task_id': task['task_id'], 'state_rev': state['state_rev'], 'value': 'corrected.jsonl'}
    assert resolve_recovery(plan, state, ref) == {'evidence_by_step': {'collect': 'corrected.jsonl'}}
    with pytest.raises(ValueError, match='complete corrected'):
        resolve_recovery(plan, state, {**ref, 'value': ['new.jsonl']})
    with pytest.raises(ValueError, match='Unknown or ambiguous'):
        resolve_recovery(plan, state, {**ref, 'task_id': old})


def test_wrong_scene_recovery_only_lists_accepted_revisions(tmp_path):
    plan, state = production(tmp_path)
    plan['steps'].insert(0, {'id': 'scenes', 'uses': 'scene.acceptance'})
    plan['inputs']['scene_selection'] = {'selected': [{'id': 'other', 'revision': 0}]}
    accepted = [{'task_id': 'scene', 'revision': 1}]
    state['steps']['scenes'] = {'state': 'completed', 'result': {'scene_sources': accepted}}
    state['steps']['collect']['result']['issues'] = [
        {'record': 1, 'issue': 'Observation references a scene outside the accepted S2 revisions'}]
    transition(plan, state)
    completion = state['decision']['recovery_work']['tasks'][0]['completion']
    assert completion['accepted_sources'] == accepted
    assert 'S2 acceptance' in completion['value']


def test_replay_and_affected_items_are_constrained_by_the_receipt(tmp_path):
    plan, state = production(tmp_path)
    plan['steps'].extend([{'id': 'draft', 'uses': 'templates.produce'},
                          {'id': 'publish', 'uses': 'data.package', 'arguments': {'dataset': '$draft.dataset'}}])
    state['steps']['publish'] = {'state': 'needs_input', 'result': {'state': 'needs_input', 'quality_findings': [
        {'item_id': 'A', 'check': 'program_check', 'recovery': 'replay_certified_s4'},
        {'item_id': 'B', 'check': 'blind_answer_disagreement'}]}}
    transition(plan, state)
    tasks = {task['operation']: {'state_rev': state['state_rev'], 'task_id': task['task_id']}
             for task in state['decision']['recovery_work']['tasks']}
    assert resolve_recovery(plan, state, tasks['replay_questions']) == {'replay_deficient_step': {'step': 'draft'}}
    changes = {'B': {'stem': 'Corrected'}}
    repair = tasks['repair_item_presentation']
    assert resolve_recovery(plan, state, {**repair, 'value': changes}) == {'item_repairs': {'draft': changes}}
    with pytest.raises(ValueError, match='only item IDs'):
        resolve_recovery(plan, state, {**repair, 'value': {'A': {'stem': 'Out of scope'}}})
    state['release'] = {'verified': True}
    with pytest.raises(ValueError, match='pending production'):
        resolve_recovery(plan, state, tasks['replay_questions'])


def test_pending_capture_does_not_hide_an_actionable_sibling(tmp_path):
    plan, state = production(tmp_path)
    pending = deepcopy(state['steps']['collect'])
    pending['result'].update(pending_runs=['job'], issue='Capture in progress')
    state['steps']['busy'] = pending
    plan['steps'].append({**plan['steps'][0], 'id': 'busy'})
    decision = transition(plan, state)['decision']
    assert [task['step'] for task in decision['recovery_tasks']] == ['collect']
    state['steps']['collect'] = {'state': 'completed'}
    assert transition(plan, state)['decision']['next_action'] == 'await_receipt'


def test_preflight_scopes_batch_submissions_by_item_and_role(tmp_path, monkeypatch):
    from pipelines.benchmark.execution.recovery_tasks import readiness_tasks

    monkeypatch.chdir(tmp_path)
    step = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
    product = {'item_ids': ['A', 'B'], 'counterfactual_preflight': {'issues': [
        {'item_id': key, 'check': 'template_controls', 'required': ['changed', 'invariant']} for key in 'AB']}}
    state = {'steps': {'q': {'state': 'completed', 'result': product}},
             'bindings': {'question_quality_controls': 'controls.json'}}
    (tmp_path / 'controls.json').write_text(json.dumps({
        'A': {'changed': {'item_id': 'D'}, 'invariant': {'item_id': 'E'}}, 'B': {'changed': {'item_id': 'F'}}}))
    task, = readiness_tasks({'steps': [step]}, state)
    assert task['scope']['required_controls'] == {'B': ['invariant']}
    assert task['scope']['items'] == ['B']


def control_recovery(tmp_path, dataset):
    from capabilities.dataset_authoring.item_bindings import record_binding

    plan, state = production(tmp_path)
    tid = 'C15-T01'
    plan['requirement_contract']['bindings'] = [{'objective_id': 'goal', 'template_id': tid, 'target': 2}]
    plan['measurement_slots'] = {'goal:1': tid, 'goal:2': tid}
    plan['steps'].extend([
        {'id': 'draft', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
        {'id': 'publish', 'uses': 'data.package', 'arguments': {'dataset': '$draft.dataset'}}])
    for name in ('questions.jsonl', 'authority.jsonl'):
        (dataset / name).write_text(''.join(json.dumps({'item_id': key, 'source': 'truth'}) + '\n' for key in 'AB'))
    for name in ('truth', 'protocols.json', 'quality_report.json', 'sft.jsonl'):
        (dataset / name).write_text('{}')
    scope = {'run': 'pipeline:' + Path(state['run_path']).as_posix(), 'step': 'draft',
             'slots': {'goal:1': {'template_id': tid, 'item_id': 'A'}, 'goal:2': {'template_id': tid, 'item_id': 'B'}}}
    binding = record_binding(dataset, scope, {})
    state['steps'].update(collect={'state': 'completed'}, draft={'state': 'completed', 'result': {
        'dataset': str(dataset), 'production_binding': binding}}, publish={'state': 'needs_input', 'result': {
            'state': 'needs_input', 'quality_findings': [{'item_id': 'B', 'check': 'template_controls',
                'verified_roles': ['changed'], 'required': ['invariant']}]}})
    return plan, state


def test_control_recovery_uses_only_the_verified_item_slot(tmp_path):
    plan, state = control_recovery(tmp_path, tmp_path)
    tid = 'C15-T01'
    task, = transition(plan, state)['decision']['recovery_work']['tasks']
    assert task['scope']['measurement_slots'] == {tid: ['goal:2']}
    assert task['scope']['required_controls'] == {'B': ['invariant']}
    (tmp_path / 'truth').write_text('replaced')
    stale, = transition(plan, state)['decision']['recovery_work']['tasks']
    assert stale['scope']['items'] == ['B']
    assert 'measurement_slots' not in stale['scope']
    assert stale['task_id'] != task['task_id']


def test_scoped_status_and_locked_execution_share_the_verified_binding(monkeypatch, request):
    from tempfile import TemporaryDirectory

    from database.access import AccessScope
    from pipelines.benchmark.execution import documents
    from service_access.access_scope import TrustedAccess, access_context
    from storage.operation_outputs import logical_value, persistent_run_view

    directory = TemporaryDirectory()
    request.addfinalizer(directory.cleanup)
    tmp_path = Path(directory.name).resolve()
    workspace = tmp_path / 'workspace'
    run = workspace / 'run'
    run.mkdir(parents=True)
    config = {'artifacts': str(tmp_path / 'artifacts')}
    access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))
    monkeypatch.setattr(documents, 'engine_for', lambda: None)
    with access_context(access):
        with persistent_run_view(run, config) as private:
            assert not private.exists()
            private.mkdir(parents=True)
            plan, state = control_recovery(workspace, private)
            transition(plan, state)
            saved = logical_value({'plan.json': plan, 'state.json': state})
        task, = saved['state.json']['decision']['recovery_work']['tasks']
        assert task['scope']['measurement_slots'] == {'C15-T01': ['goal:2']}
        handle = {'state_rev': state['state_rev'], 'task_id': task['task_id'],
                   'value': {'B': {'invariant': {'item_id': 'A'}}}}

        def read_document(engine, scope, key, name):
            assert scope == access.scope and key == documents.run_document_key(run)
            return {'document': saved[name], 'revision': 1}

        monkeypatch.setattr(documents, 'read_document', read_document)
        (run / 'truth').write_text('untrusted projection')
        status = runner.status({'run': str(run)}, config=config)
        assert status['decision']['recovery_work'] == saved['state.json']['decision']['recovery_work']
        assert '.benchforge-private' not in json.dumps(status)
        assert not (run / 'state.json').exists()
        with persistent_run_view(run, config) as private:
            docs = documents.RunDocuments(private, project=False)
            loaded = docs.load('state.json')
            assert loaded['run_path'] == str(private)
            assert resolve_recovery(plan, loaded, handle, documents=docs) == {
                'question_quality_controls': handle['value']}
            (private / 'truth').write_text('changed')
            with pytest.raises(ValueError, match='Unknown or ambiguous'):
                resolve_recovery(plan, loaded, handle, documents=docs)
        stale, = runner.status({'run': str(run)}, config=config)['decision']['recovery_work']['tasks']
        assert 'measurement_slots' not in stale['scope']
        with pytest.raises(PermissionError, match='outside'):
            runner.status({'run': str(tmp_path)}, config=config)


def test_automatic_replay_uses_frozen_target_and_rejects_ambiguous_tasks(tmp_path, monkeypatch):
    from pipelines.benchmark.execution import native_draft

    plan, state = production(tmp_path)
    question = {'id': 'draft', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}
    plan['steps'].append(question)
    state['steps']['draft'] = {'state': 'needs_input', 'result': {'state': 'needs_input',
                              'accepted_collection': 'rows.jsonl', 'authoring_required': True}}
    monkeypatch.setattr(native_draft, 'draft_source', lambda *_: 'source.jsonl')
    transition(plan, state)
    task = next(task for task in state['decision']['recovery_work']['tasks'] if task['step'] == 'draft')
    ref = {'task_id': task['task_id'], 'state_rev': state['state_rev']}
    assert resolve_recovery(plan, state, ref) == {
        'replay_deficient_step': {'step': 'draft', 'question_evidence': 'auto:native'}}
    assert resolve_recovery(plan, state, {**ref, 'value': 'corrected.jsonl'}) == {
        'question_evidence_by_step': {'draft': 'corrected.jsonl'}}
    with pytest.raises(ValueError, match='JSONL'):
        resolve_recovery(plan, state, {**ref, 'value': 'auto:choice'})
    plan['steps'].append(question)
    with pytest.raises(ValueError, match='ambiguous'):
        resolve_recovery(plan, state, ref)

def test_unique_control_handle_and_single_question_ledger():
    from pipelines.benchmark.execution.recovery_handles import _expand

    task = {'target_step': 'questions', 'scope': {'items': ['row']},
            'completion': {'binding': 'question_quality_controls'}}
    pair = {'changed': {'item_id': 'other'}, 'invariant': {'item_id': 'third'}}
    assert _expand(task, {'value': pair}) == ('question_quality_controls', {'row': pair})
    task['scope']['items'].append('another')
    with pytest.raises(ValueError, match='item IDs'):
        _expand(task, {'value': pair})
    task['completion']['binding'] = 'question_evidence_by_step'
    assert _expand(task, {'value': ['a.jsonl']}) == ('question_evidence_by_step', {'questions': 'a.jsonl'})
    with pytest.raises(ValueError, match='JSONL'):
        _expand(task, {'value': ['a.jsonl', 'b.jsonl']})
