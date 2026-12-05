import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from psycopg.errors import IdleInTransactionSessionTimeout
from sqlalchemy.exc import InternalError

from pipelines.scene_production.scheduler import coordinate


class CaptureHandoffConcurrencyTests(unittest.TestCase):
    def test_queue_read_recovers_after_postgres_ends_idle_transaction(self):
        stop = threading.Event()
        error = InternalError(None, None, IdleInTransactionSessionTimeout())
        store = SimpleNamespace(all_work=Mock(side_effect=[error, []]), settle_runs=stop.set)
        coordinate(store, stop, plan_scene=None, review_scene=None, capture_only_review=None,
                   policy_for=lambda *_: None)
        self.assertEqual(store.all_work.call_count, 2)

    def test_submitted_plans_share_bounded_parallel_capacity(self):
        for capture_limit, expected in ((1, 1), (2, 2), (16, 3)):
            with self.subTest(capture_limit=capture_limit):
                tasks = [
                    {'id': str(i), 'state': 'READY', 'unit': {
                        'phase': 'plan', 'intent': {}, 'submitted_program': {'program': {'objects': []}}}}
                    for i in range(5)]
                claimed = []
                workers_ready = threading.Barrier(expected + 1)
                release = threading.Event()
                stop = threading.Event()

                def claim(task_id, owner):
                    claimed.append(task_id)
                    return tasks[int(task_id)]

                def plan(store, task, control):
                    workers_ready.wait(timeout=5)
                    release.wait(timeout=5)

                def settle():
                    # Every worker in the first scheduling round must be running.
                    try:
                        workers_ready.wait(timeout=5)
                    finally:
                        stop.set()
                        release.set()

                store = SimpleNamespace(root=Path('.'), all_work=lambda: tasks,
                                        claim_stage=claim, settle_runs=settle)
                coordinate(store, stop, plan_scene=plan, review_scene=None, capture_only_review=None,
                           policy_for=lambda *_: None, capture_concurrency=capture_limit)
                self.assertEqual(claimed, [str(i) for i in range(expected)])
