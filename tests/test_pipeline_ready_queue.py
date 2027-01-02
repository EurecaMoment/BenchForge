from datetime import datetime, timedelta, timezone

import pytest

from pipelines.benchmark.execution.ready_queue import (
    build_shard_context, claim_step, incomplete_steps, refresh_ready_queue, settle_step,
)


def test_extension_of_discovered_roster_is_claimed_once_and_survives_restart(tmp_path):
    path = tmp_path / 'plan.json'
    path.write_text('{}')
    step = {'id': 'scenes', 'uses': 'scene.acceptance', 'arguments': {'scene_sources': '$inputs.scene_sources'}}
    plan = {'steps': [step], 'requirement_contract': {}, 'inputs': {'scene_sources': []}}
    old = {'task_id': 'old', 'revision': 0}
    new = {'task_id': 'new', 'revision': 1}
    result = {'scene_sources': [old]}
    state = {'steps': {'scenes': {'state': 'completed', 'result': result}}, 'bindings': {}}

    def refresh(**options):
        return refresh_ready_queue(plan, state, path, workspace=tmp_path, **options)['items']['scenes']

    assert refresh()['state'] == 'completed'
    state['bindings']['scene_sources'] = [old, old]
    assert refresh()['state'] == 'completed'
    state['bindings']['scene_sources'] = [new, old, new]
    entry = refresh()
    assert entry['state'] == 'ready' and entry['scene_additions'] == [['new', 1, None]]
    claim_step(state, 'scenes', 'first')
    assert refresh()['owner'] == 'first'
    with pytest.raises(ValueError, match='not ready'):
        claim_step(state, 'scenes', 'competitor')
    assert refresh(recover_running=True)['state'] == 'ready'
    claim_step(state, 'scenes', 'recovered')
    result['rejected_scene_sources'] = [new]
    settle_step(state, 'scenes', 'completed')
    state['bindings']['scene_sources'] = [old, new]
    assert refresh()['state'] == 'completed'
    assert result['scene_sources'] == [old]
    state['bindings']['scene_sources'] = [dict(new, revision=2)]
    assert refresh()['state'] == 'ready'


def test_queue_persists_dependencies_and_recovers_a_claim(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [
        {'id': 'evidence', 'uses': 'collection.validate', 'arguments': {}},
        {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'evidence': '$evidence.dataset'}},
    ]}
    state = {'run_id': 'run-1', 'steps': {}}

    queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    assert queue['items']['evidence']['state'] == 'ready'
    assert queue['items']['questions']['state'] == 'blocked'

    context = build_shard_context(plan, plan['steps'][0], state, run_path='runs/run-1')
    assert context['step_id'] == 'evidence'
    claim_step(state, 'evidence', 'owner-1', context_ref='shards/evidence/context.json')
    assert state['ready_queue']['items']['evidence']['attempt'] == 1

    recovered = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path, recover_running=True)
    assert recovered['items']['evidence']['state'] == 'ready'
    assert recovered['items']['evidence']['attempt'] == 1


def collection_queue(tmp_path):
    plan_path = tmp_path / 'plan.json'
    evidence = tmp_path / 'evidence.jsonl'
    plan_path.write_text('{}')
    evidence.write_text('{"id":"first"}\n')
    plan = {'steps': [{'id': 's3', 'uses': 'collection.validate',
                      'arguments': {'evidence': str(evidence)}}]}
    state = {'run_id': 'run-1', 'steps': {}}
    return plan_path, evidence, plan, state


def test_waiting_shard_reopens_only_when_its_inputs_change(tmp_path):
    plan_path, evidence, plan, state = collection_queue(tmp_path)

    refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    claim_step(state, 's3', 'owner-1')
    settle_step(state, 's3', 'waiting', result_state='needs_evidence')
    state['steps']['s3'] = {'state': 'needs_evidence', 'result': {'stage': 'S3'}}
    queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    assert queue['items']['s3']['state'] == 'waiting'

    evidence.write_text('{"id":"repaired"}\n')
    queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    assert queue['items']['s3']['state'] == 'ready'


def test_retryable_waiting_shard_uses_a_bounded_retry_time(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [{'id': 's5', 'uses': 'data.package', 'arguments': {}}]}
    state = {'run_id': 'run-1', 'steps': {}}
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)

    refresh_ready_queue(plan, state, plan_path, now=now)
    claim_step(state, 's5', 'owner-1', now=now)
    settle_step(state, 's5', 'waiting', result_state='waiting', retryable=True,
                retry_delay_seconds=20, now=now)
    state['steps']['s5'] = {'state': 'waiting', 'result': {'stage': 'S5'}}

    before_retry = refresh_ready_queue(plan, state, plan_path, now=now + timedelta(seconds=19))
    assert before_retry['items']['s5']['state'] == 'waiting'
    after_retry = refresh_ready_queue(plan, state, plan_path, now=now + timedelta(seconds=20))
    assert after_retry['items']['s5']['state'] == 'ready'

def test_queue_records_elapsed_time_by_stage(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [{'id': 's3', 'uses': 'collection.validate', 'arguments': {}}]}
    state = {'run_id': 'run-1', 'steps': {}}
    started = datetime(2026, 12, 24, tzinfo=timezone.utc)
    refresh_ready_queue(plan, state, plan_path, now=started)
    claim_step(state, 's3', 'owner-1', now=started)
    settle_step(state, 's3', 'completed', result_state='completed',
                now=started + timedelta(seconds=3.25))
    refresh_ready_queue(plan, state, plan_path, now=started + timedelta(seconds=3.25))
    assert state['ready_queue']['items']['s3']['last_elapsed_seconds'] == 3.25
    assert state['ready_queue_summary']['stage_elapsed_seconds']['S3'] == 3.25

def test_s3_completion_releases_only_its_s4_shard(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [
        {'id': 's3_a', 'uses': 'collection.validate', 'arguments': {}},
        {'id': 's3_b', 'uses': 'collection.validate', 'arguments': {}},
        {'id': 's4_a', 'uses': 'templates.produce', 'arguments': {'evidence': '$s3_a.evidence'}},
    ]}
    state = {'run_id': 'run-1', 'steps': {}}
    queue = refresh_ready_queue(plan, state, plan_path)
    assert queue['items']['s3_a']['state'] == 'ready'
    assert queue['items']['s3_b']['state'] == 'ready'
    assert queue['items']['s4_a']['state'] == 'blocked'

    claim_step(state, 's3_a', 'owner-1')
    state['steps']['s3_a'] = {'state': 'completed', 'artifact': {'artifact_id': 'artifact-a'}}
    settle_step(state, 's3_a', 'completed', result_state='completed')
    queue = refresh_ready_queue(plan, state, plan_path, available_steps={'s3_a'})
    assert queue['items']['s3_a']['state'] == 'completed'
    assert queue['items']['s3_b']['state'] == 'ready'
    assert queue['items']['s4_a']['state'] == 'ready'


def test_retry_exhaustion_is_terminal_until_the_shard_inputs_change(tmp_path):
    plan_path, evidence, plan, state = collection_queue(tmp_path)
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)

    refresh_ready_queue(plan, state, plan_path, workspace=tmp_path, now=now)
    for attempt in range(6):
        claim_step(state, 's3', 'owner-1', now=now + timedelta(seconds=attempt * 120))
        settle_step(state, 's3', 'waiting', result_state='waiting', retryable=True,
                    retry_delay_seconds=1, now=now + timedelta(seconds=attempt * 120))
        state['steps']['s3'] = {'state': 'waiting', 'result': {'stage': 'S3'}}
        queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path,
                                    now=now + timedelta(seconds=attempt * 120 + 61))
        if attempt < 5:
            assert queue['items']['s3']['state'] == 'ready'

    assert queue['items']['s3']['state'] == 'failed'
    assert queue['items']['s3']['retry_exhausted'] is True
    evidence.write_text('{"id":"replacement"}\n')
    refreshed = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path,
                                    now=now + timedelta(seconds=800))
    assert refreshed['items']['s3']['state'] == 'ready'


def test_queue_separates_waiting_from_execution_time(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [{'id': 's3', 'uses': 'collection.validate', 'arguments': {}}]}
    state = {'run_id': 'run-1', 'steps': {}}
    ready = datetime(2026, 12, 24, tzinfo=timezone.utc)

    refresh_ready_queue(plan, state, plan_path, now=ready)
    claim_step(state, 's3', 'owner-1', now=ready + timedelta(seconds=2.5))
    settle_step(state, 's3', 'completed', result_state='completed',
                now=ready + timedelta(seconds=5.75))
    refresh_ready_queue(plan, state, plan_path, now=ready + timedelta(seconds=5.75))

    item = state['ready_queue']['items']['s3']
    assert item['last_queue_wait_seconds'] == 2.5
    assert item['last_elapsed_seconds'] == 3.25
    assert state['ready_queue_summary']['stage_queue_wait_seconds']['S3'] == 2.5


def test_only_formal_completed_receipts_close_the_plan():
    plan = {'steps': [
        {'id': 's3_a', 'uses': 'collection.validate', 'arguments': {}},
        {'id': 's4_a', 'uses': 'templates.produce', 'arguments': {}},
    ]}
    state = {'steps': {
        's3_a': {'state': 'completed', 'result': {'items': 10}},
        's4_a': {'state': 'running', 'result': {'items': 5}},
    }}
    assert incomplete_steps(plan, state) == ['s4_a']
    state['steps']['s4_a']['state'] = 'completed'
    assert incomplete_steps(plan, state) == []


def test_validator_upgrade_reopens_rejection_once_and_keeps_released_package(tmp_path):
    plan_path = tmp_path / 'plan.json'
    plan_path.write_text('{}')
    plan = {'steps': [{'id': step, 'uses': 'data.package', 'arguments': {}}
                      for step in ('blocked', 'released')]}
    state = {'run_id': 'run-1', 'steps': {}}
    refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    claim_step(state, 'blocked', 'owner')
    settle_step(state, 'blocked', 'waiting', result_state='needs_input')
    state['steps']['blocked'] = {'state': 'needs_input', 'result': {'issues_by_check': {'template_controls': 1}}}
    state['steps']['released'] = {'state': 'completed'}
    entry = state['ready_queue']['items']['blocked']
    entry['last_attempt_input_version'] = {**entry['last_attempt_input_version'],
                                           'validator_revision': 'native-counterfactuals-and-certified-replay/v3'}
    queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    assert queue['items']['blocked']['state'] == 'ready'
    assert queue['items']['released']['state'] == 'completed'
    claim_step(state, 'blocked', 'owner')
    settle_step(state, 'blocked', 'waiting', result_state='needs_input')
    queue = refresh_ready_queue(plan, state, plan_path, workspace=tmp_path)
    assert queue['items']['blocked']['state'] == 'waiting'
    assert queue['items']['released']['state'] == 'completed'
