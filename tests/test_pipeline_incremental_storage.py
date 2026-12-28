"""Exercise receipt replay and bounded queue queries in an isolated SQL fixture.

SQLite verifies SQL selection and round trips here; PostgreSQL lease locking and
RLS are covered separately by the repository's disposable PostgreSQL suite.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from sqlalchemy import Column, JSON, MetaData, Table, create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB

from database import schema
from database.access import AccessScope
from pipelines.benchmark.execution.documents import RunDocuments
from storage import access_documents
from storage.scene_jobs import store as scene_store


def portable_table(source, metadata):
    return Table(source.name, metadata, *[
        Column(column.name, JSON() if isinstance(column.type, JSONB) else column.type,
               primary_key=column.primary_key, nullable=column.nullable,
               server_default=column.server_default)
        for column in source.columns])


class IncrementalPipelineStorageTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = create_engine('sqlite:///' + str(self.root / 'fixture.sqlite'))
        self.addCleanup(self.engine.dispose)
        metadata = MetaData()
        self.documents = portable_table(schema.pipeline_documents, metadata)
        metadata.create_all(self.engine)

        @contextmanager
        def reader(engine, *_args, **_kwargs):
            with engine.connect() as connection, connection.begin():
                yield connection

        for name, value in [('pipeline_documents', self.documents), ('read_transaction', reader),
                            ('validate_scope', Mock()), ('lock_entity', Mock())]:
            substitution = patch.object(access_documents, name, value)
            substitution.start()
            self.addCleanup(substitution.stop)

    def document_store(self):
        documents = object.__new__(RunDocuments)
        documents.root = self.root / 'run'
        documents.access = SimpleNamespace(scope=AccessScope('h', 's', 'w', 'o', 1, 1))
        documents.engine, documents.key = self.engine, 'fixture-run'
        documents.revisions, documents.pending_projections, documents.step_receipts = {}, {}, {}
        return documents

    def test_offline_compaction_preserves_original_files_and_logical_receipts(self):
        documents = self.document_store()
        documents.project = False
        state = {'state': 'completed', 'steps': {'s3': {'state': 'completed', 'result': {'items': 4}}}}
        documents.save('state.json', state)
        self.assertFalse(documents.root.exists())
        restored = self.document_store()
        restored.project = False
        self.assertEqual(restored.load('state.json'), state)
        self.assertFalse(documents.root.exists())

    def test_incremental_receipts_round_trip_and_write_volume(self):
        original_write = access_documents.write_document
        measurements = []
        for size in (32, 512):
            documents = self.document_store()
            documents.key += '-' + str(size)
            state = {'state': 'running', 'steps': {}}
            encoded_bytes, receipt_writes = 0, 0

            def commit(*args, **kwargs):
                nonlocal encoded_bytes, receipt_writes
                encoded_bytes += kwargs['prepared'].size
                receipt_writes += int(args[3].startswith('.step-receipts/'))
                return original_write(*args, **kwargs)

            baseline = 0
            with patch('pipelines.benchmark.execution.documents.write_document', side_effect=commit):
                for index in range(size):
                    state['steps'][str(index)] = {'state': 'completed', 'result': {'payload': 'x' * 1024}}
                    baseline += len(access_documents._serialize(state).encode())
                    documents.save('state.json', state)
            self.assertEqual(receipt_writes, size)
            self.assertLess(encoded_bytes, baseline / 2)
            restarted = self.document_store()
            restarted.key = documents.key
            self.assertEqual(restarted.load('state.json'), state)
            before = len(restarted.step_receipts)
            restarted.save('state.json', state)
            self.assertEqual(len(restarted.step_receipts), before)
            with self.engine.connect() as connection:
                values = list(connection.execute(select(self.documents.c.name).where(
                    self.documents.c.run_id == documents.key)).scalars())
            self.assertEqual(len([name for name in values if name.startswith('.step-receipts/')]), size)
            measurements.append({'steps': size, 'baseline_encoded_bytes': baseline,
                                 'incremental_encoded_bytes': encoded_bytes, 'receipt_writes': receipt_writes})
        self.assertLess(measurements[-1]['incremental_encoded_bytes'] / measurements[-1]['baseline_encoded_bytes'], .25)

    def test_uncommitted_receipt_is_not_replayed_and_missing_reference_names_the_step(self):
        documents = self.document_store()
        first = {'state': 'running', 'steps': {'accepted': {'state': 'completed', 'result': {'items': 2}}}}
        documents.save('state.json', first)
        next_state = deepcopy(first)
        next_state['steps']['new'] = {'state': 'completed', 'result': {'items': 3}}
        original = access_documents.write_document

        def fail_state(*args, **kwargs):
            if args[3] == 'state.json':
                raise access_documents.DocumentConflict('injected stale state commit')
            return original(*args, **kwargs)

        with patch('pipelines.benchmark.execution.documents.write_document', side_effect=fail_state):
            with self.assertRaises(access_documents.DocumentConflict):
                documents.save('state.json', next_state)
        self.assertEqual(self.document_store().load('state.json'), first)
        reference = documents.step_receipts['accepted'][0]
        with self.engine.begin() as connection:
            connection.execute(self.documents.delete().where(self.documents.c.name == reference))
        with self.assertRaisesRegex(access_documents.DocumentConflict, 'accepted'):
            self.document_store().load('state.json')


class BoundedSceneQueueTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = create_engine('sqlite:///' + str(self.root / 'queue.sqlite'))
        self.addCleanup(self.engine.dispose)
        metadata = MetaData()
        self.runs = portable_table(schema.runs, metadata)
        self.tasks = portable_table(schema.work_items, metadata)
        metadata.create_all(self.engine)
        for name, value in [('runs', self.runs), ('tasks', self.tasks)]:
            substitution = patch.object(scene_store, name, value)
            substitution.start()
            self.addCleanup(substitution.stop)
        store = self.store = object.__new__(scene_store.Store)
        store.root, store.lifecycle = self.root, Mock()
        store.stage_timeout_seconds = 3600
        store.repo = SimpleNamespace(engine=self.engine, transaction=self.engine.begin, event=Mock())
        store._dirty_runs, store._dirty_lock = set(), Lock()
        store._settle_after, store._queue_cursors = float('inf'), {}
        with self.engine.begin() as connection:
            connection.execute(self.runs.insert(), [
                {'id': 'active', 'state': 'PENDING', 'code_revision': 'benchforge-0.2.0', 'plan': {}},
                {'id': 'terminal', 'state': 'SUCCEEDED', 'code_revision': 'benchforge-0.2.0', 'plan': {}},
            ])

    def add_tasks(self, rows):
        defaults = {'run_id': 'active', 'state': 'READY', 'lease_expires_at': None, 'ready_at': 0,
                    'lease_owner': None, 'attempt': 0}
        with self.engine.begin() as connection:
            connection.execute(self.tasks.insert(), [{**defaults, **row} for row in rows])

    def test_ready_queries_bound_each_phase_and_do_not_starve_rare_work(self):
        now = time.time()
        self.add_tasks([{'id': f'plan-{index:04}', 'unit': {'phase': 'plan', 'revision': 0}}
                        for index in range(120)] + [
            {'id': 'capture-ready', 'unit': {'phase': 'capture', 'revision': 0}},
            {'id': 'capture-expired', 'unit': {'phase': 'capture', 'revision': 0}, 'state': 'RUNNING',
             'lease_expires_at': now-1},
            {'id': 'capture-live', 'unit': {'phase': 'capture', 'revision': 0}, 'state': 'RUNNING',
             'lease_expires_at': now+60},
            {'id': 'capture-future', 'unit': {'phase': 'capture', 'revision': 0}, 'ready_at': now+60},
            {'id': 'capture-terminal-run', 'unit': {'phase': 'capture', 'revision': 0}, 'run_id': 'terminal'},
        ])
        seen = set()
        for _ in range(16):
            page = self.store.runnable_work(limit=8, now=now)
            self.assertLessEqual(len(page), 10)
            seen.update(row['id'] for row in page)
        self.assertEqual(len(seen), 122)
        self.assertEqual(self.store.capture_queue_counts(now=now), {'running': 1, 'waiting': 2})
        self.assertEqual(self.store.capture_queue_counts(now=now, exclude=('capture-live',)),
                         {'running': 0, 'waiting': 2})

    def test_change_driven_settlement_skips_clean_poll_and_retains_lease_fencing(self):
        self.add_tasks([{'id': 'one', 'unit': {'phase': 'review', 'revision': 0}}])
        statements = []
        def counted(_connection, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)
        event.listen(self.engine, 'before_cursor_execute', counted)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', counted)
        self.store.settle_runs()
        self.assertEqual(statements, [])
        claimed = self.store.claim_stage('one', 'lease-owner')
        self.assertIsNotNone(claimed)
        self.assertIsNone(self.store.claim_stage('one', 'other-owner'))
        self.store.settle_runs()
        self.assertEqual(self.store.run_state('active'), 'RUNNING')
        with self.assertRaisesRegex(ValueError, 'ownership'):
            self.store.update('one', expected_owner='other-owner', state='SUCCEEDED')
        self.store.update('one', expected_owner='lease-owner', state='SUCCEEDED')
        self.store.settle_runs()
        self.assertEqual(self.store.run_state('active'), 'SUCCEEDED')
        statements.clear()
        self.store.settle_runs()
        self.assertEqual(statements, [])


    def test_protocol_scoped_queue_includes_new_releases_and_legacy_runs(self):
        with self.engine.begin() as connection:
            connection.execute(self.runs.insert(), [
                {'id': 'new', 'state': 'PENDING', 'code_revision': 'candidate',
                 'plan': {'schema': 'benchforge.pipeline/v1'}},
                {'id': 'unrelated', 'state': 'PENDING', 'code_revision': 'benchforge-0.2.0',
                 'plan': {'schema': 'other/v1'}},
            ])
        self.add_tasks([{'id': rid, 'run_id': rid, 'unit': {'phase': 'capture', 'revision': 0}}
                        for rid in ('active', 'new', 'unrelated')])
        self.assertEqual({row['id'] for row in self.store.runnable_work()}, {'active', 'new'})
        self.assertEqual(self.store.capture_queue_counts()['waiting'], 2)
        self.store.reconcile_stage_lifetimes()
        with self.engine.begin() as connection:
            connection.execute(self.tasks.update().values(state='SUCCEEDED'))
        self.store._settle_after = 0
        self.store.settle_runs()
        self.assertEqual(self.store.run_state('new'), 'SUCCEEDED')
        self.assertEqual(self.store.run_state('unrelated'), 'PENDING')

    def test_reclaim_checks_last_progress_without_reviving_expired_owner(self):
        self.store.stage_timeout_seconds = 50
        self.add_tasks([{'id': 'one', 'unit': {'phase': 'review', 'revision': 0}}])
        progress = self.store.directory('one', 0) / 'progress.json'
        with patch('storage.scene_jobs.store.time.time', return_value=100):
            self.store.claim_stage('one', 'first')
        progress.write_text(json.dumps({'stage': 'scene_review', 'updated_ns': 120 * 10**9,
                                        'generated_characters': 100}))
        with patch('storage.scene_jobs.store.time.time', return_value=125):
            self.assertEqual(self.store.renew_stage_deadline('one', 'first'), 170)
        # The last review chunk arrived after the last successful lease renewal.
        progress.write_text(json.dumps({'stage': 'scene_review', 'updated_ns': 168 * 10**9,
                                        'generated_characters': 110}))
        with patch('storage.scene_jobs.store.time.time', return_value=173):
            self.assertFalse(self.store.renew_stage_deadline('one', 'first'))
            recovered = self.store.claim_stage('one', 'second')
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered['unit']['stage_lifetime']['deadline_at'], 218)
            self.assertEqual(recovered['unit']['stage_lifetime']['lease_recoveries'], 1)
            self.assertFalse(self.store.renew_stage_deadline('one', 'first'))

    def test_reconcile_uses_only_distinct_progress_written_before_expiry(self):
        self.store.stage_timeout_seconds = 50
        stamps = {'recent': 149, 'late': 161, 'stale': 99, 'duplicate': 148}
        self.add_tasks([{'id': name, 'unit': {'phase': 'layout', 'revision': 0}} for name in stamps])
        for name, stamp in stamps.items():
            with patch('storage.scene_jobs.store.time.time', return_value=100):
                self.store.claim_stage(name, 'original')
            progress = self.store.directory(name, 0) / 'progress.json'
            def layer(at, level):
                progress.write_text(json.dumps({'stage': 'reference_layout', 'phase': 'occlusion_layer',
                                                'updated_ns': at * 10**9, 'layer': level}))
            layer(110, 1)
            with patch('storage.scene_jobs.store.time.time', return_value=115):
                self.assertEqual(self.store.renew_stage_deadline(name, 'original'), 160)
            layer(stamp, 1 if name == 'duplicate' else 2)
        with patch('storage.scene_jobs.store.time.time', return_value=165):
            self.store.reconcile_stage_lifetimes()
            self.assertFalse(self.store.renew_stage_deadline('recent', 'original'))
            self.assertEqual(self.store.claim_stage('recent', 'next')['lease_expires_at'], 199)
            for name in ('late', 'stale', 'duplicate'):
                self.assertIsNone(self.store.claim_stage(name, 'next'))

    def test_only_changed_durable_progress_extends_lease_with_total_cap(self):
        unit = {'phase': 'capture', 'revision': 0}
        self.store.stage_timeout_seconds = 50
        self.add_tasks([{'id': 'one', 'unit': unit}])
        progress = self.store.directory('one', 0) / 'progress.json'
        with patch('storage.scene_jobs.store.time.time', return_value=100):
            claimed = self.store.claim_stage('one', 'owner')
        self.assertEqual(claimed['lease_expires_at'], 150)
        for now, frames, expected in ((130, 1, 180), (160, 1, 180), (170, 2, 220),
                                      (210, 3, 260), (250, 4, 300), (290, 5, 340),
                                      (330, 6, 380), (370, 7, 400), (400, 8, False)):
            progress.write_text(json.dumps({'stage': 'isaac_sim_capture', 'updated_ns': now * 10**9,
                                            'frames_done': frames}))
            with patch('storage.scene_jobs.store.time.time', return_value=now):
                self.assertEqual(self.store.renew_stage_deadline('one', 'owner'), expected)
        with patch('storage.scene_jobs.store.time.time', return_value=401):
            self.store.reconcile_stage_lifetimes()
        self.store.settle_runs()
        self.assertEqual(self.store.run_state('active'), 'FAILED_FINAL')


class PostgresSettlementConcurrencyTests(TestCase):
    def test_a_locked_terminal_run_retries_without_holding_back_other_runs(self):
        from tests.database_fixtures import use_postgres
        from database.engine import engine_for

        url = use_postgres(self)
        engine = engine_for(url)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = scene_store.Store(temporary.name, database_url=url, lifecycle=Mock())
        store._settle_after = float('inf')
        with engine.begin() as connection:
            connection.execute(schema.runs.insert(), [
                {'id': name, 'state': 'PENDING', 'plan': {}, 'code_revision': 'benchforge-0.2.0'}
                for name in ('a-locked', 'b-independent')])
            connection.execute(schema.work_items.insert(), [
                {'id': name + '.scene0', 'run_id': name, 'task_id': 'scene0', 'state': 'SUCCEEDED',
                 'attempt': 0, 'unit': {'phase': 'review', 'revision': 0}}
                for name in ('a-locked', 'b-independent')])
        from concurrent.futures import ThreadPoolExecutor
        for work_state, lock_table in (('SUCCEEDED', schema.work_items),
                                       ('SUCCEEDED', schema.runs), ('RUNNING', schema.runs)):
            with self.subTest(work_state=work_state, lock_table=lock_table.name):
                with engine.begin() as connection:
                    connection.execute(schema.runs.update().values(state='PENDING'))
                    connection.execute(schema.work_items.update().values(state=work_state))
                for name in ('a-locked', 'b-independent'):
                    store._mark_run_changed(name)
                with engine.begin() as locked:
                    key = (lock_table.c.run_id if lock_table is schema.work_items else lock_table.c.id)
                    locked.execute(select(lock_table.c.id).where(key == 'a-locked').with_for_update()).all()
                    with ThreadPoolExecutor(max_workers=1) as workers:
                        workers.submit(store.settle_runs).result(timeout=3)
                    self.assertEqual(store.run_state('a-locked'), 'PENDING')
                    self.assertEqual(store.run_state('b-independent'), work_state)
                    self.assertIn('a-locked', store._dirty_runs)
                store.settle_runs()
                self.assertEqual(store.run_state('a-locked'), work_state)
                self.assertEqual(store._dirty_runs, set())
