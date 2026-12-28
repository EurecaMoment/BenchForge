import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from pipelines.scene_production.capture_admission import CaptureAdmission
from pipelines.scene_production.scheduler import coordinate
from service_access.configuration import capture_request_settings, validate_providers


class CaptureAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.memory = .70
        self.workers = [{'ready': True, 'busy': True, 'queued': 0, 'running': 1} for _ in range(3)]
        self.probe = Mock(side_effect=lambda: list(self.workers))
        self.admission = CaptureAdmission(self.probe, 6, clock=lambda: self.now, memory=lambda: self.memory)

    def test_busy_workers_ramp_up_and_queue_pressure_drains_in_flight(self):
        self.assertEqual(self.admission.limit(3, 12), 4)
        self.now += 2
        self.assertEqual(self.admission.limit(4, 12), 4)
        self.probe.assert_called_once()
        self.now += 20
        self.assertEqual(self.admission.limit(4, 12), 5)
        for worker in self.workers:
            worker['queued'] = 1
        self.now += 10
        self.assertEqual(self.admission.limit(5, 12), 3)
        self.assertEqual(self.admission.limit(1, 12), 1)

    def test_busy_scene_worker_is_visible_with_empty_gateway_queue(self):
        from capabilities.isaac_sim.capacity import capture_worker_status
        from capabilities.isaac_sim.grpc import native_pb2
        report = native_pb2.Capabilities(running_jobs=3, queued_jobs=0)
        item = report.capabilities.add(name='extension.scene.capture', availability=native_pb2.AVAILABLE)
        worker = capture_worker_status('localhost:1234', report)
        self.assertTrue(worker['ready'])
        self.workers = [worker]
        self.assertEqual(self.admission.limit(0, 5), 0)
        self.assertEqual(self.admission.status['workers_with_backlog'], 1)
        item.availability = native_pb2.UNAVAILABLE
        self.assertFalse(capture_worker_status('localhost:1234', report)['ready'])

    def test_advertised_capture_requires_ready_engine_and_recovers(self):
        from capabilities.isaac_sim.capacity import probe_capture_worker
        from capabilities.isaac_sim.grpc import native_pb2, simulation_pb2

        report = native_pb2.Capabilities()
        report.capabilities.add(name='extension.scene.capture', availability=native_pb2.AVAILABLE)
        client = Mock(endpoint='local')
        for state in ('initializing', 'failed', 'ready'):
            client.call.side_effect = [report, simulation_pb2.HealthResponse(status=state)]
            worker = probe_capture_worker(client, None, self.now)
            self.assertEqual(worker['engine_status'], state)
            self.workers = [worker]
            self.assertEqual(self.admission.limit(0, 5) > 0, state == 'ready')
            self.now += 20

    def test_capability_timeout_preserves_distinct_gateway_and_scene_states(self):
        import grpc
        from grpc_health.v1 import health_pb2
        from capabilities.isaac_sim.capacity import probe_capture_worker
        from unittest.mock import patch

        class Deadline(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.DEADLINE_EXCEEDED

        client = Mock(endpoint='local', metadata=())
        client.call.side_effect = Deadline()
        with patch('capabilities.isaac_sim.capacity.health_pb2_grpc.HealthStub') as stub:
            stub.return_value.Check.return_value = health_pb2.HealthCheckResponse(
                status=health_pb2.HealthCheckResponse.SERVING)
            result = probe_capture_worker(client, {'at': 11, 'running': 2}, 25)
            self.assertFalse(result['ready'])
            self.assertEqual(result['last_running_jobs'], 2)
            self.assertEqual(result['last_scene_report_age_seconds'], 14)
            self.assertEqual((result['gateway'], result['scene_status']), ('serving', 'unknown'))
            stub.return_value.Check.side_effect = Deadline()
            self.assertEqual(probe_capture_worker(client, None, 25)['gateway'], 'DEADLINE_EXCEEDED')

    def test_queue_drains_and_unavailable_workers_contribute_zero(self):
        self.workers[0] = {'ready': False}
        self.workers[1]['busy'] = False
        self.workers[2]['busy'] = False
        self.assertEqual(self.admission.limit(0, 9), 2)
        self.now += 20
        self.assertEqual(self.admission.limit(2, 9), 4)
        self.assertEqual(self.admission.limit(2, 0), 2)
        self.assertEqual(self.admission.limit(0, 0), 0)
        self.workers = [{'ready': False}]
        self.now += 20
        self.assertEqual(self.admission.limit(0, 9), 0)
        self.assertEqual(self.admission.status['reason'], 'no_ready_worker')

    def test_storage_pressure_blocks_new_captures_without_cancelling_active_work(self):
        from unittest.mock import patch

        self.admission.artifact_root = Path('.')
        self.admission.artifact_free_reserve = 100
        with patch('pipelines.scene_production.capture_admission.disk_usage') as usage:
            usage.return_value.free = 99
            self.assertEqual(self.admission.limit(1, 2), 0)
            self.assertEqual(self.admission.status['reason'], 'artifact_storage_pressure')
            self.assertEqual(self.admission.status['free_artifact_bytes'], 99)
            usage.return_value.free = 200
            self.now += 10
            self.assertGreater(self.admission.limit(1, 2), 0)

    def test_memory_pressure_and_recovery(self):
        self.memory = .08
        self.assertEqual(self.admission.limit(3, 8), 0)
        self.memory = .15
        self.now += 20
        self.assertEqual(self.admission.limit(2, 8), 2)
        self.memory = .6
        self.now += 20
        self.assertEqual(self.admission.limit(2, 8), 3)

    def test_scheduler_includes_other_live_leases_and_skips_future_tasks(self):
        from time import time
        stop = Event()
        tasks = [
            {'id': 'remote', 'state': 'RUNNING', 'lease_expires_at': time() + 600},
            {'id': 'later', 'state': 'READY', 'ready_at': time() + 600},
            {'id': 'due', 'state': 'RUNNING', 'lease_expires_at': time() - 60},
            {'id': 'new', 'state': 'PENDING'},
        ]
        for task in tasks:
            task['unit'] = {'phase': 'capture', 'intent': {}}
        control = Mock()
        control.limit.return_value = 1
        store = SimpleNamespace(root=Path('.'), all_work=lambda: tasks, claim_stage=Mock(), settle_runs=stop.set)
        coordinate(store, stop, plan_scene=None, review_scene=None, capture_only_review=None,
                   policy_for=lambda *_: None, capture_admission=control)
        control.limit.assert_called_once_with(1, 2)
        store.claim_stage.assert_not_called()

    def test_expired_lease_with_native_job_rejoins_before_new_admissions(self):
        from tempfile import TemporaryDirectory
        import json

        stop = Event()
        with TemporaryDirectory() as root:
            directory = Path(root)
            receipts = directory / 'isaac_sim' / 'attempt_0' / 'jobs' / 'import'
            receipts.mkdir(parents=True)
            (receipts / 'receipt.json').write_text(json.dumps({'job_id': 'original', 'state': 'RUNNING'}))
            tasks = [{'id': 'new', 'state': 'READY'}, {'id': 'retained', 'state': 'RUNNING', 'lease_expires_at': 1}]
            for task in tasks:
                task['unit'] = {'phase': 'capture', 'revision': 0, 'intent': {}}
            control = Mock()
            control.limit.return_value = 0
            store = SimpleNamespace(root=directory, all_work=lambda: tasks, claim_stage=Mock(return_value=None),
                                    directory=lambda *_: directory, settle_runs=stop.set)
            coordinate(store, stop, plan_scene=None, review_scene=None, capture_only_review=None,
                       policy_for=lambda *_: None, capture_admission=control)
            self.assertEqual([call.args[0] for call in store.claim_stage.call_args_list], ['retained'])

    def test_addresses_are_distinct_and_separate_from_capture_identity(self):
        endpoint = '127.0.0.1:18500'
        self.assertEqual(capture_request_settings({'capture_workers': [endpoint], 'image_size': 2048}),
                         {'image_size': 2048})
        for addresses in ([], [endpoint, endpoint], [endpoint + '/health']):
            with self.subTest(addresses=addresses):
                with self.assertRaisesRegex(ValueError, 'capture_workers'):
                    validate_providers({'providers': {'IsaacSim4A100': {'capture_workers': addresses}}})
