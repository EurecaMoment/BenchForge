"""Protect side effects across scheduler owners and uncertain database outcomes."""
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import TimeoutError as DatabaseTimeout

from pipelines.scene_production.scheduler import coordinate, _StageStore
from storage.scene_jobs.store import Store


def run_scheduler(store, stop, plan):
    coordinate(store, stop, plan_scene=plan, review_scene=None,
               capture_only_review=None, policy_for=lambda *_: None)


def test_stage_guard_prevents_reclaim_while_previous_execution_is_still_running(tmp_path):
    class Fixture(SimpleNamespace):
        stage_lock = Store.stage_lock

    stop = Event()
    task = {'id': 'one', 'state': 'RUNNING', 'lease_expires_at': 1,
            'unit': {'phase': 'plan', 'revision': 0, 'intent': {}}}
    store = Fixture(root=tmp_path, all_work=lambda: [task], claim_stage=Mock(return_value=None),
                    settle_runs=stop.set)
    with store.stage_lock('one'):
        run_scheduler(store, stop, Mock())
    store.claim_stage.assert_not_called()
    stop.clear()
    run_scheduler(store, stop, Mock())
    store.claim_stage.assert_called_once()


def test_transient_write_retries_the_fenced_transition_only():
    store = SimpleNamespace(update=Mock(side_effect=[DatabaseTimeout(), None]))
    stage = _StageStore(store, 'owner')
    stage.update('one', state='SUCCEEDED')
    assert len(store.update.call_args_list) == 2
    for call in store.update.call_args_list:
        assert call.kwargs == {'expected_owner': 'owner', 'state': 'SUCCEEDED'}
    with pytest.raises(AttributeError):
        stage.record_stage_diagnostic({})


def test_ambiguous_database_failure_preserves_lease_for_bounded_recovery(tmp_path):
    stop, attempted = Event(), Event()
    task = {'id': 'one', 'run_id': 'run', 'state': 'READY',
            'unit': {'phase': 'plan', 'revision': 0, 'intent': {}}}

    def plan(*args):
        attempted.set()
        raise DatabaseTimeout()

    def settle():
        assert attempted.wait(3)
        stop.set()

    store = SimpleNamespace(root=tmp_path, all_work=lambda: [task], claim_stage=lambda *_: task,
                            update=Mock(), record_stage_diagnostic=Mock(), settle_runs=settle)
    run_scheduler(store, stop, plan)
    store.update.assert_not_called()
    assert store.record_stage_diagnostic.call_args.args[0]['code'] == 'STAGE_OUTCOME_UNCERTAIN'
