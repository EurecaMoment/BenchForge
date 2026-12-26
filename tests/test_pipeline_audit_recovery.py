"""Recovery regression cases from the pipeline/storage audit."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from pipelines.benchmark.execution.artifact_graph import ArtifactGraph, ArtifactRecord
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.scene_production.scheduler import coordinate
from pipelines.scene_production.stage_control import StageControl


class ArtifactProjectionRecoveryTests(TestCase):
    def test_damaged_missing_and_uncommitted_logs_preserve_authoritative_receipts(self):
        accepted = ArtifactRecord('artifact:r:step:v4', 'pipeline.output', 4,
                                  metadata={'step_id': 'step'}, status='verified').to_dict()
        uncommitted = ArtifactRecord('artifact:r:step:v5', 'pipeline.output', 5,
                                     metadata={'step_id': 'step'}).to_dict()
        state = {'steps': {'step': {'state': 'completed', 'artifact': accepted}}}
        for damage in ('tail', 'middle', 'semantic', 'missing'):
            with self.subTest(damage=damage), TemporaryDirectory() as temporary:
                root = Path(temporary)
                log = root / 'artifacts.jsonl'
                if damage != 'missing':
                    raw = json.dumps(uncommitted) + '\n'
                    broken = json.dumps({'artifact_id': 'invalid', 'version': 10, 'metadata': 3})
                    raw = (raw + '{"artifact_id":') if damage == 'tail' else ((broken if damage == 'semantic' else '{broken}') + '\n' + raw)
                    log.write_text(raw)
                graph = ArtifactGraph(root, committed=state)
                self.assertEqual(graph.find(accepted['artifact_id'])[0]['receipt_committed'], True)
                self.assertEqual(graph.next_version('step'), 5 if damage == 'missing' else 6)
                if damage != 'missing':
                    self.assertFalse(graph.find(uncommitted['artifact_id'])[0]['receipt_committed'])
                    self.assertEqual(next(root.glob('artifacts.damaged.*.jsonl')).read_text(), raw)
                again = ArtifactGraph(root, committed=state)
                self.assertEqual(again.next_version('step'), graph.next_version('step'))
                self.assertFalse(again.diagnostics)


class DocumentProjectionRecoveryTests(TestCase):
    def documents(self, root):
        documents = object.__new__(RunDocuments)
        documents.root = Path(root)
        documents.access = SimpleNamespace(scope=object())
        documents.engine = object()
        documents.key = 'test-run'
        documents.revisions = {'state.json': 4}
        documents.pending_projections = {}
        return documents

    def test_committed_revision_survives_projection_failure_and_repairs_latest(self):
        with TemporaryDirectory() as temporary:
            documents = self.documents(temporary)
            with patch('pipelines.benchmark.execution.documents.logical_value', side_effect=lambda value: value), \
                 patch('pipelines.benchmark.execution.documents.physical_value', side_effect=lambda value: value), \
                 patch('pipelines.benchmark.execution.documents.write_document', return_value={'revision': 5}) as commit, \
                 patch('pipelines.benchmark.execution.documents.write', side_effect=OSError('disk full')):
                documents.save('state.json', {'state': 'completed'})
            self.assertEqual(documents.revisions['state.json'], 5)
            self.assertEqual(documents.pending_projections, {'state.json': 5})
            self.assertEqual(commit.call_count, 1)
            latest = {'revision': 6, 'document': {'state': 'completed', 'new': True}}
            with patch('pipelines.benchmark.execution.documents.read_document', return_value=latest), \
                 patch('pipelines.benchmark.execution.documents.physical_value', side_effect=lambda value: value):
                documents.repair_projections()
                self.assertEqual(json.loads((Path(temporary) / 'state.json').read_text()), latest['document'])
                self.assertEqual(documents.pending_projections, {})
                # A new executor repairs the crash-after-commit window by loading authority.
                restarted = self.documents(temporary)
                (Path(temporary) / 'state.json').unlink()
                self.assertEqual(restarted.load('state.json'), latest['document'])
                self.assertTrue((Path(temporary) / 'state.json').is_file())

    def test_file_mode_preserves_atomic_write_failure(self):
        with TemporaryDirectory() as temporary:
            documents = self.documents(temporary)
            documents.access = None
            with patch('pipelines.benchmark.execution.documents.write', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    documents.save('state.json', {'state': 'completed'})


class SchedulerOutcomeRecoveryTests(TestCase):
    def test_future_persistence_exception_is_consumed_even_during_shutdown(self):
        with TemporaryDirectory() as temporary:
            task = {'id': 'run.scene0', 'run_id': 'run', 'state': 'READY',
                    'unit': {'phase': 'capture', 'revision': 0, 'intent': {}}}
            stop = Event()
            failed = Event()

            def update(*args, **kwargs):
                failed.set()
                raise OSError('injected persistence failure')

            def settle():
                self.assertTrue(failed.wait(3))
                stop.set()

            store = SimpleNamespace(root=Path(temporary), all_work=lambda: [task],
                                    claim_stage=lambda *_: {**task, 'state': 'RUNNING'},
                                    update=update, settle_runs=settle)
            coordinate(store, stop, plan_scene=None, review_scene=None, policy_for=lambda *_: None,
                       capture_only_review=None, capture_scene=lambda *_: (_ for _ in ()).throw(ValueError('business')))
            records = list((Path(temporary) / 'scheduler-diagnostics').glob('*.json'))
            self.assertEqual(len(records), 1)
            diagnosis = json.loads(records[0].read_text())
            self.assertEqual(diagnosis['task_id'], task['id'])
            self.assertEqual(diagnosis['stage'], 'capture')
            self.assertEqual(diagnosis['error_type'], 'OSError')
            self.assertTrue(diagnosis['lease_owner'])

    def test_nonrecoverable_renewal_is_returned_to_stage_future(self):
        store = SimpleNamespace(renew_stage=Mock(side_effect=ValueError('broken renewal')))
        signal = StageControl(store, {'id': 'r.scene0', 'run_id': 'r'}, 'owner', Event())
        with patch.object(signal.done, 'wait', return_value=False):
            signal.renew()
        self.assertIsInstance(signal.renewal_error, ValueError)
        self.assertTrue(signal.done.is_set())
