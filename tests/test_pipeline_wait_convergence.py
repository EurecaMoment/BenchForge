"""Exercise durable wait decisions with the real runner, queue and on-disk receipts."""
import json
from datetime import datetime, timezone
from urllib.error import HTTPError
from unittest.mock import Mock

import pytest

from pipelines.benchmark.execution import runner
from pipelines.benchmark.execution.ready_queue import MAX_RETRIES
from server.cli import _operation_receipt


@pytest.fixture
def execute(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'load_policy', lambda *_: {'execution_mode': 'exploration'})
    worker = Mock()
    monkeypatch.setattr(runner, 'execute_step', worker)

    def start(steps, **kwargs):
        path = tmp_path / 'plan.json'
        if not path.exists():
            path.write_text(json.dumps({'steps': steps, 'requirement_contract': {'limits': {}, 'quantity': {'mode': 'exact'}},
                'inputs': {'selections': [{'template_ids': ['C12-T01'], 'count': 1}],
                           'scene_sources': [{'task_id': 'scene', 'revision': 1}]}}))
        return runner.pipeline_run({'plan': str(path), 'run': str(tmp_path / 'run'), **kwargs}, tmp_path)

    return start, worker


def step(name, stage='S4'):
    return {'id': name, 'uses': 'test.fixture', 'review_stage': stage, 'arguments': {}}


def test_safe_checkpoint_resumes_once_and_publishes_due_decision(execute, monkeypatch, tmp_path):
    start, worker = execute
    worker.return_value = {'state': 'completed'}
    with monkeypatch.context() as context:
        clock = Mock(side_effect=[0, 2])
        context.setattr(runner, 'monotonic', clock)
        first = start([step('one'), step('two')], soft_timeout_seconds=1)
    assert first['checkpoint'] == 'soft_timeout'
    assert first['state'] == 'waiting'
    assert first['decision']['next_action'] == 'wait'
    assert first['decision']['due_at'] == first['due_at']
    assert datetime.fromisoformat(first['due_at']) > datetime.now(timezone.utc)
    assert first['decision']['in_flight'] == []
    assert worker.call_count == 1
    model = json.loads(_operation_receipt({**first, 'artifact_dir': str(tmp_path)}, model_receipt=True))
    assert model['checkpoint'] == 'soft_timeout'
    assert model['decision']['next_action'] == 'wait'
    second = start([])
    assert second['state'] == 'completed'
    assert 'checkpoint' not in second
    assert [call.args[0]['id'] for call in worker.call_args_list] == ['one', 'two']


@pytest.mark.parametrize('controls', [{'soft_timeout_seconds': invalid} for invalid in (0, 1801, True, 2.5)]
                         + [{'resume_infrastructure': 'true'}])
def test_reject_invalid_controls_before_dispatch(execute, controls):
    start, worker = execute
    with pytest.raises(ValueError):
        start([step('one')], **controls)
    worker.assert_not_called()


def test_infeasible_frozen_input_reopens_only_when_changed(execute, tmp_path):
    start, worker = execute
    ledger = tmp_path / 'inputs.jsonl'
    ledger.write_text('{}')
    worker.side_effect = [{'state': 'needs_input', 'stage': 'S4',
                           'selection_witness': {'solver_status': 'infeasible_proven', 'deficits': {'A': 1}}},
                          {'state': 'completed'}]
    first = start([step('one')], bindings={'evidence': str(ledger)})
    assert first['state'] == 'needs_input'
    for _ in range(2):
        blocked = start([])
        assert blocked['state'] == 'failed'
        assert blocked['failure_code'] == 'unchanged_inputs'
        assert worker.call_count == 1
    ledger.write_text('{"new": true}')
    assert start([])['state'] == 'completed'
    assert worker.call_count == 2


def test_repairable_proven_deficit_remains_dispatchable(execute):
    start, worker = execute
    worker.return_value = {'state': 'needs_evidence', 'stage': 'S3', 'required_items': 12, 'items': 4,
                           'shortfall': {'A': 8}, 'selection_witness': {'solver_status': 'infeasible_proven'}}
    start([{'id': 'collect', 'uses': 'collection.validate', 'arguments': {}}])
    waiting = start([])
    assert waiting['state'] == 'needs_evidence'
    assert waiting['decision']['next_action'] == 'dispatch_recovery'
    assert waiting['decision']['recovery_work']['tasks'][0]['operation'] == 'collect_evidence'
    assert worker.call_count == 1


def test_changed_files_do_not_reset_repeated_rejection(execute, tmp_path):
    start, worker = execute
    steps = [{'id': 'collect', 'uses': 'collection.validate', 'arguments': {'evidence': '$inputs.evidence'}}]
    worker.side_effect = lambda *_: {'stage': 'S3', 'state': 'needs_evidence', 'items': 0,
                                     'issue': 'Missing observations', 'shortfall': {'C12-T01': 1}}
    for attempt in range(3):
        path = tmp_path / f'submission{attempt}.jsonl'
        path.write_text(json.dumps({'comment': attempt}))
        result = start(steps, bindings={'evidence': str(path)})
    assert result['state'] == 'failed'
    assert result['failure_code'] == 'no_repair_progress'
    assert result['decision']['recovery_tasks'] == []
    assert start([])['state'] == 'failed'
    assert worker.call_count == 3
    worker.side_effect = None
    worker.return_value = {'state': 'completed', 'items': 1}
    path.write_text('{"valid":true}')
    assert start([])['state'] == 'completed'


def test_interleaved_packages_refresh_the_population_after_new_s4_commits(execute, monkeypatch):
    start, worker = execute
    steps = []
    for suffix in ('a', 'b'):
        steps.append({'id': suffix, 'uses': 'templates.produce', 'arguments': {}})
        steps.append({'id': 'pack_' + suffix, 'uses': 'data.package',
                      'arguments': {'dataset': '$' + suffix + '.dataset'}})
    populations = []

    def inspect_population(plan, products):
        populations.append([product['dataset'] for product in products])
        return {}

    monkeypatch.setattr(runner, 'scene_allocation_issues', inspect_population)
    worker.side_effect = lambda step, *_: {'state': 'completed', 'dataset': step['id']}
    start(steps)
    assert populations == [['a'], ['a', 'b']]


def test_auth_failure_requires_explicit_resume(execute):
    start, worker = execute
    worker.side_effect = [HTTPError('https://example.invalid', 401, 'Unauthorized', {}, None),
                          {'state': 'completed'}, {'state': 'completed'}]
    first = start([step('a'), step('b')])
    assert first['state'] == 'needs_infrastructure'
    assert first['decision']['next_action'] == 'needs_infrastructure'
    assert start([])['state'] == 'needs_infrastructure'
    assert worker.call_count == 1
    assert start([], resume_infrastructure=True)['state'] == 'completed'
    assert worker.call_count == 3


def test_transient_backoff_stops_at_retry_limit(execute, tmp_path):
    start, worker = execute
    worker.side_effect = TimeoutError('provider unavailable')
    path = tmp_path / 'run/state.json'
    for attempt in range(MAX_RETRIES):
        current = start([step('a')])
        if attempt < MAX_RETRIES - 1:
            assert current['state'] == 'waiting'
            assert current['decision']['next_action'] == 'wait'
            assert current['decision']['due_at']
            start([])
            assert worker.call_count == attempt + 1
            saved = json.loads(path.read_text())
            saved['ready_queue']['items']['a']['retry_at'] = '2000-01-01T00:00:00+00:00'
            path.write_text(json.dumps(saved))
    assert current['state'] == 'needs_infrastructure'
    assert current['failure_code'] == 'retry_exhausted'
    assert start([])['state'] == 'needs_infrastructure'
    assert worker.call_count == MAX_RETRIES


def test_interleaved_dispatch_drains_only_claimed_siblings(execute, monkeypatch, tmp_path):
    start, worker = execute
    data = tmp_path / 'frozen.jsonl'
    data.write_text('{}')
    worker.return_value = {'state': 'completed', 'evidence': str(data), 'collection_revision': 'v1',
                           'evidence_version': [data.stat().st_size, data.stat().st_mtime_ns]}

    def collection(name):
        return {'uses': 'collection.validate', 'id': name, 'arguments': {'evidence_template': 'C12-T01', 'scene_sources': []}}

    with monkeypatch.context() as context:
        context.setattr(runner, 'monotonic', Mock(side_effect=[0, 2]))
        first = start([collection('a'), step('b'), collection('c')], soft_timeout_seconds=1)
    assert first['checkpoint'] == 'soft_timeout'
    assert set(first['steps']) == {'a', 'c'}
    assert first['decision']['in_flight'] == []
    assert first['decision']['ready'] == ['b']
    assert start([])['state'] == 'completed'
    assert worker.call_count == 3


def test_model_configuration_and_input_failures_are_distinct():
    assert runner._infrastructure_failure(ValueError('The scene model token_env references unset variable MODEL')) == 'configuration'
    assert runner._infrastructure_failure(HTTPError('http://localhost', 400, 'invalid input', {}, None)) is None
    assert runner._infrastructure_failure(FileNotFoundError('missing ledger')) is None

@pytest.mark.parametrize('operation,result', [
    ('templates.produce', {'state': 'needs_input', 'rejections': [{'reason': 'unknown_rule'}]}),
    ('templates.produce', {'state': 'needs_evidence', 'wait_for': 'input_revision'}),
    ('data.package', {'state': 'needs_input', 'issues_by_check': {'new_quality_check': 1}}),
])
def test_unclassified_rejection_stops_without_touching_completed_sibling(execute, operation, result):
    start, worker = execute
    worker.side_effect = [{'state': 'completed'}, result, {'state': 'completed'}]
    first = start([step('accepted'), {'id': 'blocked', 'uses': operation, 'arguments': {}}])
    assert first['state'] == result['state']
    stopped = start([])
    assert stopped['state'] == 'failed'
    assert stopped['failure_code'] == 'unchanged_inputs'
    assert stopped['steps'] == first['steps']
    assert worker.call_count == 2
    repaired = start([], bindings={'evidence': 'new-ledger.jsonl'})
    assert repaired['state'] == 'completed'
    assert repaired['steps']['accepted'] == first['steps']['accepted']
    assert worker.call_count == 3


def test_unexplained_legacy_rejection_allows_one_recheck(execute):
    start, worker = execute
    worker.return_value = {'state': 'needs_input'}
    for _ in range(2):
        assert start([{'id': 'questions', 'uses': 'templates.produce'}])['state'] == 'needs_input'
    assert start([])['failure_code'] == 'unchanged_inputs'
    assert worker.call_count == 2


@pytest.mark.parametrize('external', [
    {'issues_by_check': {'independent_review': 1, 'unknown': 1}},
    {'quality_findings': [{'check': 'independent_review'}]},
    {'pending_runs': ['capture']},
    {'wait_for': 'external_service'},
])
def test_external_receipts_can_arrive_without_input_version_change(execute, external):
    start, worker = execute
    pending = {'state': 'needs_input', 'wait_for': 'input_revision', **external}
    worker.side_effect = [pending, pending, pending, {'state': 'completed'}]
    for _ in range(3):
        assert start([{'id': 'quality', 'uses': 'data.package'}])['state'] == 'needs_input'
    assert start([])['state'] == 'completed'


def test_package_resumes_on_requested_receipt_only(execute, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'operation_workspace', lambda _: tmp_path)
    start, worker = execute
    names = ['a' * 40 + '.json', 'b' * 40 + '.json']
    pending = {
        'state': 'needs_input',
        'issues_by_check': {'independent_review': 1, 'review_finding': 1},
        'quality_findings': [
            {'check': 'independent_review', 'required': ['full', 0], 'review_receipts': names},
            {'check': 'review_finding', 'item_id': 'another'},
        ],
    }
    folder = tmp_path / '.benchforge' / 'item-quality'
    folder.mkdir(parents=True)
    worker.side_effect = [pending, pending, {'state': 'completed'}]
    start([{'id': 'quality', 'uses': 'data.package', 'arguments': {}}])
    (folder / ('c' * 40 + '.json')).write_text('{}')
    for _ in range(3):
        waiting = start([])
        assert waiting['state'] == 'needs_input'
        assert waiting['ready_queue']['items']['quality']['blocked_by'] == 'independent_review'
    assert worker.call_count == 1
    # A changed binding bypasses the wait even before a review file arrives.
    start([], bindings={'question_quality_controls': 'revised.json'})
    assert worker.call_count == 2
    (folder / names[1]).write_text('{}')
    assert start([])['state'] == 'completed'
    assert worker.call_count == 3


def test_missing_input_binding_has_explicit_same_run_work(execute):
    start, worker = execute
    first = start([{**step('one'), 'arguments': {'spec': '$inputs.options.spec'}}])
    task, = first['decision']['recovery_work']['tasks']
    assert task['operation'] == 'supply_binding'
    assert task['completion']['binding'] == 'options.spec'
    assert start([])['decision']['recovery_work'] == first['decision']['recovery_work']
    worker.assert_not_called()
    worker.return_value = {'state': 'completed'}
    assert start([], bindings={'options': {'spec': 'filled'}})['state'] == 'completed'


def test_choice_rejection_and_quality_checks_target_only_authorized_sources():
    from pipelines.benchmark.execution.recovery_tasks import step_tasks
    collection = {'id': 'collect', 'uses': 'collection.validate'}
    write = {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}
    package = {'id': 'pack', 'uses': 'data.package', 'arguments': {'dataset': '$write.dataset'}}
    plan = {'steps': [collection, write, package]}
    task, = step_tasks(write, {'state': 'needs_input', 'rejections': [
        {'reason': 'question_evidence_rejected', 'item_id': 'A'}]}, plan=plan)
    assert task['completion']['binding'] == 'item_repairs'
    assert task['scope']['items'] == ['A']
    result = {'state': 'needs_input', 'item_quality': 'report.json', 'quality_findings': [
        {'item_id': 'A', 'check': 'source_receipt'}, {'item_id': 'B', 'check': 'program_check'},
        {'item_id': 'C', 'check': 'unrecognized'}]}
    tasks = step_tasks(package, result, plan=plan)
    assert {task['target_step']: (task['scope']['items'], task['completion']['requires']) for task in tasks} == {
        'collect': (['A'], ['evidence']), 'write': (['B'], ['question_evidence'])}
    plan['steps'].append({**write, 'id': 'sibling'})
    assert [task['target_step'] for task in step_tasks(package, result, plan=plan)] == ['write']
