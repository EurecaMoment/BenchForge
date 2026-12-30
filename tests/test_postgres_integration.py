"""Run against a disposable PostgreSQL database, never the deployed database."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from threading import Barrier, local
import unittest
from unittest.mock import patch
import uuid

from sqlalchemy import create_engine, select, text

from database.config import database_context
from database.engine import dispose_engines, engine_for, workspace_id
from database.import_records import migrate_workspace
from database.migrations import initialize_schema, versions, SCHEMA_VERSION
from database.schema import operations, reviews, runs, work_items, events, request_keys
from database.transactions import lock_entity
from storage.dataset_partitions import claim_partition
from storage.plan_versions import activate
from storage.question_groups import ProductionGraph
from storage.scene_jobs.store import Store
from storage.stage_reviews import complete_check, review, snapshot, read_current
from server.database_migration import import_workspace


# Construct JSONL exports for specified tables in old workspaces for database migration integration tests.
def import_rows(root, table, rows):
    directory=root / "database-import"
    directory.mkdir(exist_ok=True)
    (directory / (table + ".jsonl")).write_text("".join(json.dumps(row)+"\n" for row in rows), encoding="utf8")


@unittest.skipUnless(os.environ.get("BENCHFORGE_TEST_POSTGRES_URL"), "Requires disposable PostgreSQL")
class PostgresIntegrationTests(unittest.TestCase):
    # Connect to a dedicated integration test database and create a temporary workspace to prepare for real concurrent transaction verification.
    def setUp(self):
        self.url = os.environ["BENCHFORGE_TEST_POSTGRES_URL"]
        self.engine = engine_for(self.url)
        initialize_schema(self.engine)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scope = database_context(self.url)
        self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)

    # Release all shared connection pools after this group's integration tests.
    @classmethod
    def tearDownClass(cls):
        dispose_engines()

    # Verify that concurrent plan activations atomically increment versions, with each call receiving its own committed result.
    def test_plan_versions_are_atomic_and_return_own_committed_version(self):
        barrier = Barrier(8)
        # Save a plan version in an independent database context after concurrent synchronous runs.
        def save(index):
            with database_context(self.url):
                barrier.wait()
                return activate(self.root, "session", f"plan-{index}.json")
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(save, range(8)))
        self.assertEqual(sorted(row["version"] for row in rows), list(range(1, 9)))
        self.assertEqual([row["plan"] for row in rows], [f"plan-{i}.json" for i in range(8)])

    # Verify that while a session holds a plan lock, other sessions can still activate plans promptly.
    def test_unrelated_conversations_do_not_wait_for_plan_lock(self):
        with self.engine.begin() as connection:
            lock_entity(connection, "active-plan", workspace_id(self.root), "blocked")
            # Activate another session plan in an independent thread database context to detect lock scope.
            def other():
                with database_context(self.url):
                    return activate(self.root, "independent", "new.json")
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(other).result(timeout=3)["version"], 1)

    # Verify that concurrent claims on the same data group result in only one immutable partition.
    def test_immutable_partition_claims_under_contention(self):
        barrier = Barrier(8)
        # Compete for different partitions after the synchronization barrier, converting expected conflicts into empty results.
        def claim(index):
            with database_context(self.url):
                barrier.wait()
                try:
                    return claim_partition(self.root, "scene", "train" if index % 2 else "sealed")
                except ValueError:
                    return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(claim, range(8)))
        self.assertEqual(len(set(row for row in rows if row)), 1)
        self.assertEqual(rows.count(None), 4)

    # Verify old check receipts cannot override user-submitted pauses.
    def test_old_check_cannot_override_a_user_pause(self):
        opened = review(self.root, "session", "open", stage="S1", key="plan", artifact="plan.json")
        previous = snapshot(self.root, "session", opened["review_id"])
        review(self.root, "session", "pause")
        result = complete_check(self.root, previous, None, {"passed": True})
        self.assertEqual(result["state"], "paused")

    # Verify that read-only review snapshots do not wait for entity locks held by writers in the same session.
    def test_reads_do_not_wait_for_same_conversation_writer(self):
        opened = review(self.root, "session", "open", stage="S1", key="plan", artifact="plan.json")
        with self.engine.begin() as connection:
            lock_entity(connection, "stage-review", workspace_id(self.root), "session")
            connection.execute(reviews.update().where(reviews.c.id == opened["review_id"]).values(state="paused"))
            # Read the current review from another connection to check read-write lock isolation.
            def read():
                with database_context(self.url):
                    return read_current(self.root, "session")
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(read) for _ in range(8)]
                self.assertTrue(all(f.result(timeout=3)["state"] == "waiting_user" for f in futures))
        self.assertEqual(read_current(self.root, "session")["state"], "paused")

    # Verify that duplicate review IDs from two legacy workspaces can be re-imported reproducibly with correct remapping.
    def test_import_two_workspaces_with_colliding_review_ids_is_repeatable(self):
        results = []
        for name in ("first", "second"):
            root = self.root / name
            root.mkdir()
            import_rows(root, 'reviews', [dict(id=1, session='session', key='plan', stage='S1', state='paused')])
            operation = root / "operations/old"
            operation.mkdir(parents=True)
            (operation / "request.json").write_text(json.dumps({"context": {"session_id": "owner"}}))
            import_rows(root, 'operations', [dict(id='old', artifact='operations/old')])
            result = import_workspace(root, self.url)
            results.append(result)
            repeated = migrate_workspace(root, self.url)
            self.assertEqual(repeated["reviews"], 0)
            self.assertEqual(repeated["operations"], 0)
            self.assertEqual(repeated["review_ids"], result["review_ids"])
            projection = read_current(root, 'session', 1)
            self.assertEqual(projection['review_id'], result['review_ids']['1'])
            self.assertEqual(projection['state'], 'paused')
            with self.engine.connect() as connection:
                owner = connection.execute(select(operations.c.session_id)
                                           .where(operations.c.workspace_id == workspace_id(root))).scalar_one()
                self.assertEqual(owner, "owner")
        self.assertNotEqual(results[0]["review_ids"]["1"], results[1]["review_ids"]["1"])
        next_review = review(self.root, "new", "open", stage="S1", key="new", artifact="new.json")
        self.assertGreater(next_review["review_id"], max(row["review_ids"]["1"] for row in results))

    def test_import_only_restores_learning_groups(self):
        import_rows(self.root, 'dataset_groups', [
            {'id': 'graph/ring/world_000001', 'split': 'train'},
            {'id': 'scene-v1:sf_room.scene0', 'split': 'external'},
            {'id': 'capture-observation-v1:["sf_room.scene0",0,"view",0]', 'split': 'other'},
            {'id': 'partition-conflict-v1:layout-v2:room', 'split': 'quarantined'},
        ])
        self.assertEqual(migrate_workspace(self.root, self.url)['groups'], 1)
        self.assertEqual(migrate_workspace(self.root, self.url)['groups'], 0)

    # Verify that migration preserves scene run history and idempotency request keys.
    def test_scene_history_and_idempotency_keys_survive_import(self):
        run_id = 'run_' + uuid.uuid4().hex
        key = 'key_' + uuid.uuid4().hex
        import_rows(self.root, 'runs', [dict(id=run_id, state='PENDING', plan={'workflow':'scene'})])
        import_rows(self.root, 'work_items', [dict(id=run_id+'.scene0', run_id=run_id, task_id='scene0', state='READY', unit={})])
        import_rows(self.root, 'events', [dict(id=1, run_id=run_id, payload={'saved':True})])
        import_rows(self.root, 'benchforge_request_keys', [dict(id=key, run_id=run_id)])
        first = migrate_workspace(self.root, self.url)
        repeated = migrate_workspace(self.root, self.url)
        for field in ('runs', 'work_items', 'events', 'request_keys'):
            self.assertEqual(first[field], 1)
            self.assertEqual(repeated[field], 0)
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(select(request_keys.c.run_id)
                                               .where(request_keys.c.id == key)).scalar_one(), run_id)
            self.assertEqual(connection.execute(select(events.c.payload)
                                               .where(events.c.run_id == run_id)).scalar_one(), {'saved': True})

    # Verify that concurrent settlement does not restore cancelled runs to active or successful states.
    def test_scene_settlement_does_not_restore_a_canceled_run(self):
        from storage.scene_jobs.store import Store
        from types import SimpleNamespace
        root = self.root / 'scene-output'
        lifecycle = SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value)
        store = Store(root, database_url=self.url, lifecycle=lifecycle)
        rid = store.submit('key_' + uuid.uuid4().hex, [{'name': 'test'}])
        with self.engine.begin() as connection:
            connection.execute(work_items.update().where(work_items.c.run_id == rid).values(state='RUNNING'))
        store.cancel(rid)
        store.settle_runs()
        self.assertEqual(store.snapshot(rid)['state'], 'CANCELED')


    def test_scene_owner_is_fenced_on_session_cancellation(self):
        from service_access.access_scope import TrustedAccess, access_context
        from storage.access_identity import register_session_workspace

        store = Store(self.root / 'scene-cancel', database_url=self.url,
                      lifecycle=SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value))
        key = uuid.uuid4().hex

        def submit(label, *, parent=None, clock=100):
            path = self.root / label
            path.mkdir()
            scope = register_session_workspace(self.engine, host_id='test-host', owner_id='test-owner',
                                               session_id=f'{label}-{key}', parent_session_id=parent, root_path=path)
            access = TrustedAccess(scope, str(path), parent_session_id=parent)
            with access_context(access), patch('storage.scene_jobs.store.time.time', return_value=clock):
                return access, store.submit(f'{label}-{key}', [{'name': label}], workflow='asset')

        parent, root = submit('parent')
        _, child = submit('child', parent=parent.scope.session_id)
        _, unrelated = submit('unrelated')
        _, new_child = submit('new-child', parent=parent.scope.session_id, clock=120)
        task = child + '.scene0'
        with patch('storage.scene_jobs.store.time.time', return_value=105):
            self.assertIsNotNone(store.claim_stage(task, 'old-worker'))
            with access_context(parent):
                closed = store.cancel_session_work(before=110)
                self.assertEqual(closed, {'state': 'canceled', 'canceled_runs': 2, 'revoked_tasks': 2})
                self.assertEqual(store.cancel_session_work(before=110)['canceled_runs'], 0)
            self.assertIsNone(store.claim_stage(task, 'replacement'))
            self.assertFalse(store.renew_stage(task, 'old-worker'))
            with self.assertRaisesRegex(ValueError, 'ownership changed'):
                store.update(task, state='READY', expected_owner='old-worker')
        after = store.snapshot(child)['tasks'][0]
        self.assertEqual((after['state'], after['lease_owner'], after['lease_expires_at']),
                         ('CANCELED', None, None))
        for rid, state in ((root, 'CANCELED'), (unrelated, 'PENDING'), (new_child, 'PENDING')):
            self.assertEqual(store.run_state(rid), state)
        store.cancel(unrelated)
        store.cancel(new_child)

    def test_scene_stage_deadline_survives_renewal_and_unavailable_workers(self):
        store = Store(self.root / 'deadline', database_url=self.url, stage_timeout_seconds=50,
                      lifecycle=SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value))
        with patch('storage.scene_jobs.store.time.time', return_value=100):
            rid = store.submit('deadline-' + uuid.uuid4().hex,
                               [{'name':'running'}, {'name':'queued'}], workflow='asset')
            task = rid + '.scene0'
            owner = store.claim_stage(task, 'healthy-worker', lease_seconds=40)
        self.assertEqual(owner['lease_expires_at'], 140)
        with patch('storage.scene_jobs.store.time.time', return_value=130):
            self.assertTrue(store.renew_stage(task, 'healthy-worker', lease_seconds=40))
            self.assertEqual(store.snapshot(rid)['tasks'][0]['lease_expires_at'], 150)
        with patch('storage.scene_jobs.store.time.time', return_value=150):
            self.assertFalse(store.renew_stage(task, 'healthy-worker'))
            store.reconcile_stage_lifetimes()
        store.settle_runs()
        result = store.snapshot(rid)
        self.assertEqual(result['state'], 'FAILED_FINAL')
        self.assertEqual([row['failure']['code'] for row in result['tasks']],
                         ['scene_stage_deadline_exceeded', 'scene_stage_deadline_exceeded'])

    def test_scene_adopts_legacy_waiting_phase_and_expires_without_a_worker(self):
        store = Store(self.root / 'legacy-deadline', database_url=self.url, stage_timeout_seconds=50,
                      lifecycle=SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value))
        with patch('storage.scene_jobs.store.time.time', return_value=100):
            rid = store.submit('legacy-stage-' + uuid.uuid4().hex, [{'name': 'waiting'}], workflow='asset')
        tid = rid + '.scene0'
        unit = store.snapshot(rid)['tasks'][0]['unit']
        unit.pop('stage_lifetime')
        with self.engine.begin() as connection:
            connection.execute(work_items.update().where(work_items.c.id == tid).values(unit=unit))
        with patch('storage.scene_jobs.store.time.time', return_value=105):
            store.reconcile_stage_lifetimes()
        self.assertEqual(store.snapshot(rid)['tasks'][0]['unit']['stage_lifetime']['deadline_at'], 155)
        with patch('storage.scene_jobs.store.time.time', return_value=155):
            store.reconcile_stage_lifetimes()
        store.settle_runs()
        result = store.snapshot(rid)
        self.assertEqual(result['state'], 'FAILED_FINAL')
        self.assertEqual(result['tasks'][0]['failure']['code'], 'scene_stage_deadline_exceeded')

    def test_scene_lease_recovery_budget_terminates_same_stage(self):
        store = Store(self.root / 'lease-recovery', database_url=self.url,
                      lifecycle=SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value))
        with patch('storage.scene_jobs.store.time.time', return_value=100):
            rid = store.submit('lease-recovery-' + uuid.uuid4().hex, [{'name': 'scene'}], workflow='asset')
        tid = rid + '.scene0'
        for second, worker in ((100, 'first'), (110, 'second'), (120, 'third')):
            with patch('storage.scene_jobs.store.time.time', return_value=second):
                self.assertIsNotNone(store.claim_stage(tid, worker, lease_seconds=10))
        with patch('storage.scene_jobs.store.time.time', return_value=130):
            self.assertIsNone(store.claim_stage(tid, 'fourth', lease_seconds=10))
        store.settle_runs()
        result = store.snapshot(rid)
        self.assertEqual(result['state'], 'FAILED_FINAL')
        self.assertEqual(result['tasks'][0]['failure']['code'], 'scene_stage_lease_recovery_exhausted')

    # Verify that submitting different request keys does not wait for transaction locks of unrelated requests.
    def test_submitting_another_request_does_not_wait_for_unrelated_key(self):
        from storage.scene_jobs.store import Store
        from types import SimpleNamespace
        lifecycle = SimpleNamespace(admit=lambda *args: None, submission_identity=lambda value: value)
        store = Store(self.root, database_url=self.url, lifecycle=lifecycle)
        with self.engine.begin() as connection:
            lock_entity(connection, 'scene-request', 'blocked-request')
            with ThreadPoolExecutor(max_workers=1) as pool:
                rid = pool.submit(store.submit, 'key_' + uuid.uuid4().hex, [{'name': 'test'}]).result(timeout=3)
            self.assertTrue(rid.startswith('sf_'))

    def test_concurrent_certification_uses_one_capture_lock_order(self):
        graph = ProductionGraph(self.root, database_url=self.url)
        scene_id = graph.register_scene('capture-lock-order', 0, {})['scene_version_id']
        left, right = {'kind': 'left'}, {'kind': 'right'}
        start, first_lock = Barrier(2), Barrier(2)
        acquired = local()

        def coordinate_single_lock(connection, domain, *identity):
            lock_entity(connection, domain, *identity)
            if domain == 'production-capture' and not getattr(acquired, 'first_capture', False):
                acquired.first_capture = True
                # Expose the legacy deadlock after both transactions take different first locks.
                first_lock.wait(timeout=5)

        def certify(specs):
            start.wait(timeout=5)
            return graph.certify_observations(scene_id, specs)

        with patch('storage.question_groups.lock_entity', side_effect=coordinate_single_lock):
            with ThreadPoolExecutor(max_workers=2) as pool:
                forwards, backwards = pool.map(certify, ([left, right], [right, left]))
        self.assertEqual(forwards, backwards[::-1])
        self.assertEqual(len(set(forwards)), 2)
        self.assertEqual(graph.certify_observations(scene_id, [left, left, right]), [forwards[0], *forwards])
        for request_id, spec in zip(forwards, (left, right)):
            row = graph.capture_request(request_id)
            self.assertEqual(row['state'], 'completed')
            self.assertEqual(row['spec'], spec)
            self.assertEqual(row['version'], 1)

    def test_capture_lease_expiry_and_reclaim_fence_old_owner(self):
        graph = ProductionGraph(self.root, database_url=self.url)
        fresh = graph.subscribe_capture(None, {'kind': 'fresh'})['request_id']
        reclaimed = graph.subscribe_capture(None, {'kind': 'reclaimed'})['request_id']
        with patch('storage.question_groups.time.time', return_value=100):
            lease = graph.claim_capture(fresh, 'first', lease_seconds=10)
            old_lease = graph.claim_capture(reclaimed, 'first', lease_seconds=10)
        with patch('storage.question_groups.time.time', return_value=109):
            self.assertIsNone(graph.claim_capture(reclaimed, 'second'))
            completed = graph.record_capture(fresh, 'completed', owner='first', expected_version=lease['version'])
            self.assertEqual(completed['state'], 'completed')
        with patch('storage.question_groups.time.time', return_value=110):
            with self.assertRaisesRegex(ValueError, 'Capture lease expired'):
                graph.record_capture(reclaimed, 'completed', owner='first', expected_version=old_lease['version'])
            next_lease = graph.claim_capture(reclaimed, 'second', lease_seconds=10)
            with self.assertRaisesRegex(ValueError, 'Production state changed'):
                graph.record_capture(reclaimed, 'completed', owner='first', expected_version=old_lease['version'])
            with self.assertRaisesRegex(ValueError, 'another worker'):
                graph.record_capture(reclaimed, 'completed', owner='first', expected_version=next_lease['version'])
            completed = graph.record_capture(reclaimed, 'completed', owner='second', expected_version=next_lease['version'])
            self.assertEqual(completed['state'], 'completed')

    def test_runnable_queue_rotates_phases_and_respects_ready_times_and_leases(self):
        prefix = 'queue_' + uuid.uuid4().hex
        run, stopped = prefix + '_live', prefix + '_stopped'
        job = [
            ('capture-a', run, 'capture', 'READY', None, None),
            ('capture-b', run, 'capture', 'RUNNING', 0, 9),
            ('capture-c', run, 'capture', 'PENDING', 10, None),
            ('capture-d', run, 'capture', 'RUNNING', 0, None),
            ('capture-future', run, 'capture', 'READY', 11, None),
            ('capture-leased', run, 'capture', 'RUNNING', 0, 11),
            ('capture-completed', run, 'capture', 'SUCCEEDED', 0, None),
            ('capture-stopped', stopped, 'capture', 'READY', 0, None),
            ('review-a', run, 'review', 'READY', 0, None),
        ]
        with self.engine.begin() as connection:
            exclude = connection.scalars(select(work_items.c.id)).all() + [prefix + '_capture-a']
            connection.execute(runs.insert(), [
                {'id': run, 'state': 'RUNNING', 'plan': {}, 'code_revision': 'benchforge-0.2.0'},
                {'id': stopped, 'state': 'CANCELED', 'plan': {}, 'code_revision': 'benchforge-0.2.0'},
            ])
            connection.execute(work_items.insert(), [
                dict(id=prefix + '_' + name, run_id=run_id, unit={'phase': phase},
                     state=state, ready_at=ready, lease_expires_at=lease)
                for name, run_id, phase, state, ready, lease in job
            ])
        try:
            store = object.__new__(Store)
            store.repo = SimpleNamespace(engine=self.engine)
            store._queue_cursors = {}
            for expected in ('capture-b', 'capture-c', 'capture-d', 'capture-b'):
                rows = store.runnable_work(limit=1, now=10, exclude=exclude)
                self.assertEqual([row['id'] for row in rows],
                                 [prefix + '_' + expected, prefix + '_review-a'])
            self.assertEqual(store.capture_queue_counts(now=10, exclude=exclude),
                             {'running': 1, 'waiting': 3})
        finally:
            with self.engine.begin() as connection:
                connection.execute(work_items.delete().where(work_items.c.run_id.in_((run, stopped))))
                connection.execute(runs.delete().where(runs.c.id.in_((run, stopped))))

    # Verify structural upgrades execute safely under multiple connections and cover legacy upgrade paths.
    def test_schema_upgrade_is_safe_across_connections(self):
        # A separate schema isolates DDL and verifies the v1 -> v2 path.
        schema = "test_" + uuid.uuid4().hex
        with self.engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engines = [create_engine(self.url, connect_args={"options": f"-c search_path={schema}"}) for _ in range(4)]
        try:
            initialize_schema(engines[0])
            with engines[0].begin() as connection:
                connection.execute(versions.delete().where(versions.c.version >= 2))
                connection.execute(text("DROP INDEX ix_operations_workspace_session_sequence"))
                connection.execute(text("DROP INDEX ix_work_items_queue_phase_id"))
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(initialize_schema, engines[1:]))
            with engines[1].connect() as connection:
                self.assertEqual(connection.execute(select(versions.c.version)
                                                    .order_by(versions.c.version)).scalars().all(), list(range(1, SCHEMA_VERSION + 1)))
                self.assertIsNotNone(connection.execute(text("SELECT to_regclass('ix_operations_workspace_session_sequence')")).scalar())
                self.assertIsNotNone(connection.execute(text("SELECT to_regclass('ix_work_items_queue_phase_id')")).scalar())
        finally:
            for engine in engines:
                engine.dispose()
            with self.engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


if __name__ == "__main__":
    unittest.main()
