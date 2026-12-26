"""Service contract failures retain attribution and trigger real-time rechecks, prohibiting consumption of scenario geometry repair attempts."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from capabilities.isaac_sim.native_geometry import NativeAssetGeometryError
from capabilities.isaac_sim.scene_requirements import UnsupportedScene
from pipelines.scene_production.lifecycle import SceneLifecycle
from pipelines.scene_production import repair
from pipelines.scene_production.scheduler import coordinate
from pipelines.scene_production.service_failures import (
    ANNOTATION_BINDING_DEFECT, SERVICE_OWNER, SERVICE_STAGE, capture_service_defect,
    is_execution_diagnosis, is_remote_job_failure,
    is_service_failure, stage_failure, ServiceRecoveryPending,
)
from service_access.scene_service import ScenePreflightRejected


def service_issue():
    """Construct structured issues exceeding generic error summary length to verify that details are not truncated."""
    return {'code': 'service_contract_mismatch', 'path': '/objects/robot',
            'message': 'schema mismatch ' * 120, 'repair_owner': SERVICE_OWNER,
            'retry_unchanged': False, 'severity': 'error', 'blocking': True,
            'unsupported_fields': ['/physics/static_friction', '/mass_kg']}


class CaptureServiceRecoveryTests(unittest.TestCase):
    def setUp(self):
        """Prepare isolated directories for raw programs and frozen collections, without accessing network or database."""
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.program = {'objects': [], 'cameras': [{'id': 'camera'}]}
        self.settings = {'grpc': {'host': 'fixture', 'port': 50051}}
        (self.root / 'program.json').write_text(json.dumps(self.program))
        frozen = self.root / 'isaac_sim/attempt_0/capture.json'
        frozen.parent.mkdir(parents=True)
        frozen.write_text(json.dumps({'settings': self.settings}))
        self.error = UnsupportedScene('service mismatch', issues=[service_issue()])
        self.task = {'id': 'run.scene', 'unit': {'phase': 'capture', 'revision': 0,
                     'intent': {'capture_options': {'view_indices': [], 'export_scene': False}}},
                     'failure': stage_failure(self.error, 'capture')}

    def directory(self, task_id, revision):
        """Allow the lifecycle to read the original program and frozen receipts from the same isolated directory."""
        return self.root

    def test_scheduler_persists_complete_service_issues(self):
        """After traversing real scheduling exception branches, all issues and attributions remain fully persisted."""
        stop, store = Event(), Mock()
        pending = {**self.task, 'run_id': 'run', 'state': 'READY'}
        store.all_work.return_value = [pending]
        store.claim_stage.return_value = {**pending, 'state': 'RUNNING'}
        store.renew_stage.return_value = True
        store.snapshot.return_value = {'state': 'RUNNING'}
        store.update.side_effect = lambda *args, **kwargs: stop.set()
        with patch('pipelines.scene_production.scheduler.traceback.print_exc'):
            coordinate(store, stop, plan_scene=Mock(), review_scene=Mock(),
                       policy_for=Mock(return_value={}), capture_only_review=Mock(),
                       capture_scene=Mock(side_effect=self.error))
        failure = store.update.call_args.kwargs['failure']
        self.assertEqual(failure['stage'], SERVICE_STAGE)
        self.assertEqual(failure['issues'], self.error.issues)
        self.assertEqual(failure['repair_owner'], SERVICE_OWNER)
        self.assertFalse(failure['retry_unchanged'])
        self.assertGreater(len(failure['issues'][0]['message']), 1000)

    def test_legacy_execution_error_strings_keep_transport_semantics(self):
        """Legacy failure strings mentioning service mismatches cannot be automatically upgraded to structured service blocks."""
        failure = stage_failure(OSError('service_contract_mismatch'), 'capture')
        self.assertEqual(failure['stage'], 'capture_execution')
        self.assertFalse(is_service_failure(failure))
        self.task['failure'] = failure
        with (patch('pipelines.scene_production.lifecycle.policy_for', return_value={}),
              patch('pipelines.scene_production.lifecycle.verify_capture_service_recovery') as live):
            unit = SceneLifecycle(self.root).retry(self.task, None, 'resume', self.directory)
        live.assert_not_called()
        self.assertEqual(unit['capture_generation'], 0)
        self.assertEqual(unit['capture_recovery_mode'], 'resume')

    def test_retry_rechecks_exact_scope_and_recovers_after_service_restoration(self):
        """Do not retry if the same scenario remains incompatible; resume once real-time checks pass after service recovery."""
        original = deepcopy(self.task)
        with (patch('pipelines.scene_production.lifecycle.policy_for', return_value={}),
              patch('pipelines.scene_production.service_failures.current_capture_settings',
                    return_value=self.settings),
              patch('capabilities.isaac_sim.capture_contract.inspect_live_capture_service',
                    side_effect=[[service_issue()], []]) as live):
            with self.assertRaises(UnsupportedScene):
                SceneLifecycle(self.root).retry(self.task, None, 'auto', self.directory)
            unit = SceneLifecycle(self.root).retry(self.task, None, 'auto', self.directory)
        self.assertEqual(unit['phase'], 'capture')
        self.assertEqual(unit['revision'], 0)
        self.assertEqual(unit['capture_generation'], 0)
        self.assertEqual(self.task, original)
        self.assertEqual(live.call_args.kwargs['scope']['view_indices'], [])
        self.assertFalse(live.call_args.kwargs['scope']['scene_export_requested'])

    def test_service_recovery_keeps_production_admission(self):
        """Production service recovery still requires re-static admission, bypassing no original production constraints."""
        with (patch('pipelines.scene_production.lifecycle.policy_for', return_value={'enabled': True}),
              patch('pipelines.scene_production.lifecycle.verify_capture_service_recovery', return_value=False),
              patch('capabilities.scene_authoring.contracts.scene_design.capture_retry_directory', return_value=self.root),
              patch('pipelines.scene_production.lifecycle.admit_program') as admission):
            unit = SceneLifecycle(self.root).retry(self.task, None, 'auto', self.directory)
        admission.assert_called_once()
        self.assertEqual(unit['phase'], 'capture')

    def test_changed_service_configuration_starts_a_new_frozen_attempt(self):
        """Start a new attempt when configuration is fixed, preserving old frozen inputs and the original scenario."""
        frozen_path = self.root / 'isaac_sim/attempt_0/capture.json'
        original = frozen_path.read_bytes()
        with (patch('pipelines.scene_production.lifecycle.policy_for', return_value={}),
              patch('pipelines.scene_production.service_failures.current_capture_settings',
                    return_value={'grpc': {'host': 'recovered', 'port': 50051}}),
              patch('capabilities.isaac_sim.capture_contract.inspect_live_capture_service', return_value=[])):
            unit = SceneLifecycle(self.root).retry(self.task, None, 'auto', self.directory)
        self.assertEqual(unit['capture_generation'], 1)
        self.assertEqual(unit['capture_recovery_mode'], 'restart')
        self.assertEqual(frozen_path.read_bytes(), original)

    def test_service_failure_cannot_be_routed_to_scene_feedback(self):
        """Service failures do not accept re-planning via scenario feedback to avoid verification."""
        with patch('pipelines.scene_production.lifecycle.verify_capture_service_recovery') as live:
            with self.assertRaisesRegex(ValueError, 'scene repair feedback'):
                SceneLifecycle(self.root).retry(self.task, 'remove physics', 'auto', self.directory)
        live.assert_not_called()

    def test_http_preflight_failure_keeps_structured_ownership(self):
        """HTTP admission exceptions also retain full attribution, allowing repair batches to determine service waits."""
        error = ScenePreflightRejected({'issues': [service_issue()]})
        failure = stage_failure(error, 'capture')
        self.assertTrue(is_service_failure(error))
        self.assertEqual(failure['issues'], [service_issue()])
        self.assertEqual(failure['stage'], SERVICE_STAGE)

    def test_native_terminal_job_receipt_is_persisted_without_service_guessing(self):
        """Native failed-job operation and reason survive capture failure serialization."""
        error = RuntimeError('Isaac Sim job job-1 FAILED: ImportError: native material')
        error.job = {'job_id': 'job-1', 'request_id': 'request-1', 'operation': 'scene.capture',
                     'state': 'FAILED', 'failure': {'code': 'ImportError', 'message': 'native material'},
                     'artifacts': [], 'timings': {'total_seconds': 1.0}, 'result': {'large': 'omitted'}}
        failure = stage_failure(error, 'capture')
        self.assertEqual(failure['remote_job_failure'], {
            'job_id': 'job-1', 'request_id': 'request-1', 'operation': 'scene.capture',
            'state': 'FAILED', 'failure': {'code': 'ImportError', 'message': 'native material'},
            'artifacts': [], 'timings': {'total_seconds': 1.0},
        })
        self.assertTrue(is_remote_job_failure(failure))
        self.assertFalse(is_service_failure(failure))
        self.assertEqual(failure['repair_owner'], 'isaac_sim_execution')
        self.assertFalse(failure['retry_unchanged'])
        error.job['state'] = 'CANCELLED'
        self.assertFalse(is_execution_diagnosis(stage_failure(error, 'capture')))

    def test_snapshot_failure_retains_job_progress_for_execution_recovery(self):
        from capabilities.isaac_sim.grpc.simulation_pb2 import Job
        from capabilities.isaac_sim.grpc.unified_transport import RemoteJobFailed

        error = RemoteJobFailed(Job(id='snapshot-1', state='failed', error='Renderer stopped',
                                    phase='rendering', frames_done=1, frames_total=2))
        failure = stage_failure(error, 'capture')
        self.assertEqual(failure['remote_job_failure'], {
            'job_id': 'snapshot-1', 'operation': 'simulation', 'state': 'FAILED',
            'failure': {'message': 'Renderer stopped'}, 'phase': 'rendering',
            'frames_done': 1, 'frames_total': 2})
        self.assertEqual(failure['repair_owner'], 'isaac_sim_execution')
        self.assertFalse(failure['retry_unchanged'])

    def test_missing_native_geometry_is_typed_as_execution_diagnosis(self):
        """Missing measured geometry/colliders are retained outside layout repair."""
        error = NativeAssetGeometryError('wheel', geometry_present=True, colliders_present=False)
        failure = stage_failure(error, 'capture')
        self.assertEqual(failure['issues'][0]['code'], 'native_asset_geometry_missing')
        self.assertEqual(failure['issues'][0]['object_ids'], ['wheel'])
        self.assertTrue(failure['issues'][0]['evidence']['measured_geometry_present'])
        self.assertFalse(failure['issues'][0]['evidence']['enabled_colliders_present'])
        self.assertTrue(is_execution_diagnosis(failure))
        self.assertFalse(is_service_failure(failure))

    def test_native_execution_diagnosis_cannot_retry_the_unchanged_capture(self):
        """Same-scene retry is blocked until diagnosis produces a corrected submission."""
        task = deepcopy(self.task)
        task['failure'] = stage_failure(NativeAssetGeometryError(
            'wheel', geometry_present=True, colliders_present=False), 'capture')
        with self.assertRaisesRegex(ValueError, 'unchanged capture is blocked'):
            SceneLifecycle(self.root).retry(task, None, 'auto', self.directory)

    def annotation_recovery_fixture(self, *, marker=True):
        """Retain the real failure shape and a separately verified native annotated job."""
        failed = {'job_id': 'failed-annotation', 'request_id': 'request-failed',
                  'operation': 'extension.scene.capture', 'state': 'FAILED',
                  'failure': {'code': 'FAILED_PRECONDITION',
                              'message': "Module 'mitsuba' has no attribute 'ShapePtr'"},
                  'created_at_unix': 100, 'artifacts': []}
        path = self.root / 'isaac_sim/attempt_0/jobs/views-0/receipt.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(failed))
        task = deepcopy(self.task)
        # Existing tasks were persisted before the service-defect classification existed.
        task['failure'] = {'stage': 'capture_execution', 'repair_owner': 'isaac_sim_execution',
                           'retry_unchanged': False, 'remote_job_failure': failed}
        successful = {'job_id': 'verified-annotation', 'operation': 'extension.scene.capture',
                      'state': 'SUCCEEDED', 'created_at_unix': 200,
                      'result': {'frames': [{'image': 'artifact://rgb', 'annotations': {
                          'arrays': 'artifact://arrays', 'labels': 'artifact://labels',
                          'depth_unit': 'meter', 'valid_pixels': 10,
                          'instance_count': 2, 'class_count': 2}}]},
                      'artifacts': [{'artifact_id': key} for key in ('rgb', 'arrays', 'labels')]}
        if marker:
            (self.root / 'isaac_sim/service_recovery.json').write_text(json.dumps({
                'schema': 'benchforge.isaac-service-recovery/v1',
                'failed_job_id': failed['job_id'], 'verified_job_id': successful['job_id'],
                'endpoint': 'fixture:50051'}))
        return task, successful

    def retry_annotation_fixture(self, task, job, mode='auto'):
        client = Mock(endpoint='fixture:50051')
        client.get.return_value = job
        with (patch('pipelines.scene_production.lifecycle.policy_for', return_value={}),
              patch('pipelines.scene_production.service_failures.current_capture_settings',
                    return_value=self.settings),
              patch('capabilities.isaac_sim.capture_contract.inspect_live_capture_service', return_value=[]),
              patch('capabilities.isaac_sim.capture_contract.capture_service_client', return_value=client),
              patch('capabilities.isaac_sim.grpc.transport.document', side_effect=lambda value: value)):
            return SceneLifecycle(self.root).retry(task, None, mode, self.directory)

    def test_annotation_binding_failure_is_service_owned_without_loosening_other_native_failures(self):
        task, _ = self.annotation_recovery_fixture()
        error = RuntimeError('annotation binding')
        error.job = task['failure']['remote_job_failure']
        failure = stage_failure(error, 'capture')
        self.assertEqual(capture_service_defect(failure), ANNOTATION_BINDING_DEFECT)
        self.assertEqual(failure['stage'], SERVICE_STAGE)
        self.assertEqual(failure['repair_owner'], SERVICE_OWNER)
        self.assertTrue(is_service_failure(task['failure']))
        self.assertFalse(is_execution_diagnosis(task['failure']))
        error.job['failure']['message'] = 'No faithful PBR mapping for native material'
        self.assertFalse(is_service_failure(stage_failure(error, 'capture')))
        self.assertTrue(is_execution_diagnosis(stage_failure(error, 'capture')))
        self.assertFalse(is_service_failure(RuntimeError("Module 'mitsuba' has no attribute 'ShapePtr'")))

    def test_annotation_recovery_retains_missing_frozen_input_for_service_restoration(self):
        task, job = self.annotation_recovery_fixture(marker=False)
        original = deepcopy(task)
        with self.assertRaisesRegex(ServiceRecoveryPending, 'request.json') as pending:
            self.retry_annotation_fixture(task, job)
        self.assertEqual(pending.exception.code, 'NATIVE_RECOVERY_INPUT_MISSING')
        self.assertEqual(task, original)
        self.assertFalse((self.root / 'isaac_sim/service_recovery/verified_receipt.json').exists())

    def test_annotation_recovery_probes_original_request_without_a_manual_marker(self):
        task, job = self.annotation_recovery_fixture(marker=False)
        path = self.root / 'isaac_sim/attempt_0/jobs/views-0/request.json'
        payload = {'extension': {'operation': 'scene.capture', 'arguments': {
            'session_id': 'studio', 'cameras': ['/World/Camera'], 'size': 128,
            'spp': 8, 'annotations': True}}}
        path.write_text(json.dumps({'endpoint': 'fixture:50051',
                                    'request_id': 'request-failed', 'payload': payload}))
        with (patch('capabilities.isaac_sim.recovery_probe.DurableTasks') as tasks,
              patch('capabilities.isaac_sim.recovery_probe.document', side_effect=lambda value: value)):
            tasks.return_value.submit.return_value = {**job, 'request_id': 'probe-request'}
            unit = self.retry_annotation_fixture(task, job)
        self.assertEqual(unit['capture_generation'], 1)
        tasks.return_value.submit.assert_called_once_with('attempt-0', payload, placement=None)
        proof = json.loads((self.root / 'isaac_sim/service_recovery/verified_receipt.json').read_text())
        self.assertEqual(proof['failed_job_id'], 'failed-annotation')
        self.assertEqual(proof['verified_job']['job_id'], job['job_id'])
        self.assertFalse((self.root / 'isaac_sim/service_recovery.json').exists())

    def test_missing_export_request_returns_a_service_wait_with_original_identity(self):
        task, job = self.annotation_recovery_fixture()
        base = self.root / 'isaac_sim/attempt_0/jobs'
        (base / 'views-0').rename(base / 'export')
        failed = task['failure']['remote_job_failure']
        failed['operation'] = 'extension.scene.export'
        (base / 'export/receipt.json').write_text(json.dumps(failed))
        job.update(operation=failed['operation'], result={
            'scene': 'artifact://usd', 'package': 'artifact://usdz', 'session_id': 'studio'},
            artifacts=[{'artifact_id': 'usd'}, {'artifact_id': 'usdz'}])
        with self.assertRaisesRegex(ServiceRecoveryPending, 'original request') as pending:
            self.retry_annotation_fixture(task, job)
        self.assertEqual(pending.exception.code, 'NATIVE_RECOVERY_INPUT_MISSING')
        self.assertEqual(task['failure']['remote_job_failure']['job_id'], 'failed-annotation')

    def test_recovery_probe_rejects_changed_endpoint_or_request_before_submission(self):
        from capabilities.isaac_sim.recovery_probe import probe_failed_capture

        task, _ = self.annotation_recovery_fixture(marker=False)
        receipt = self.root / 'isaac_sim/attempt_0/jobs/views-0/receipt.json'
        file = receipt.parent / 'request.json'
        frozen = {'endpoint': 'fixture:50051', 'request_id': 'request-failed',
                  'payload': {'extension': {'operation': 'scene.capture',
                                           'arguments': {'session_id': 'studio'}}}}
        with patch('capabilities.isaac_sim.recovery_probe.DurableTasks') as tasks:
            for changed in ({'endpoint': 'other:50051'}, {'request_id': 'different'},
                            {'payload': None}, {'payload': {'extension': {'arguments': []}}}):
                with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'original service-owned'):
                    file.write_text(json.dumps({**frozen, **changed}))
                    probe_failed_capture(Mock(endpoint='fixture:50051'), self.root,
                                         receipt, 'failed-annotation')
            tasks.assert_not_called()

    def test_annotated_recovery_restarts_same_revision_and_retains_old_receipt(self):
        task, job = self.annotation_recovery_fixture()
        original = deepcopy(task)
        receipt = self.root / 'isaac_sim/attempt_0/jobs/views-0/receipt.json'
        before = receipt.read_bytes()
        unit = self.retry_annotation_fixture(task, job)
        self.assertEqual(unit['phase'], 'capture')
        self.assertEqual(unit['revision'], 0)
        self.assertEqual(unit['capture_generation'], 1)
        self.assertEqual(unit['capture_recovery_mode'], 'restart')
        self.assertEqual(task, original)
        self.assertEqual(receipt.read_bytes(), before)
        proof = json.loads((self.root / 'isaac_sim/service_recovery/verified_receipt.json').read_text())
        self.assertEqual(proof['verified_job']['job_id'], job['job_id'])
        self.assertEqual(proof['failed_job_id'], 'failed-annotation')

    def test_annotation_recovery_rejects_unrelated_failure_or_endpoint(self):
        task, job = self.annotation_recovery_fixture()
        marker = self.root / 'isaac_sim/service_recovery.json'
        original = json.loads(marker.read_text())
        marker.write_text(json.dumps({**original, 'failed_job_id': 'other'}))
        with self.assertRaisesRegex(ServiceRecoveryPending, 'original frozen job inputs'):
            self.retry_annotation_fixture(task, job)
        marker.write_text(json.dumps({**original, 'endpoint': 'other:50051'}))
        with self.assertRaisesRegex(ValueError, 'another configured Isaac service'):
            self.retry_annotation_fixture(task, job)

    def test_annotation_recovery_rejects_old_failed_or_unannotated_success(self):
        task, job = self.annotation_recovery_fixture()
        invalid_jobs = [
            {**job, 'state': 'FAILED'},
            {**job, 'created_at_unix': 99},
            {**job, 'result': {'frames': [{'image': 'artifact://rgb'}]}},
            {**job, 'artifacts': [{'artifact_id': 'rgb'}]},
        ]
        for invalid in invalid_jobs:
            with self.subTest(job=invalid):
                with self.assertRaisesRegex(ValueError, 'newer SUCCEEDED native job'):
                    self.retry_annotation_fixture(task, invalid)

    def test_export_recovery_requires_packaged_output_from_original_session(self):
        task, job = self.annotation_recovery_fixture()
        base = self.root / 'isaac_sim/attempt_0/jobs'
        (base / 'views-0').rename(base / 'export')
        failed = task['failure']['remote_job_failure']
        failed['operation'] = 'extension.scene.export'
        (base / 'export/receipt.json').write_text(json.dumps(failed))
        (base / 'export/request.json').write_text(json.dumps(
            {'payload': {'extension': {'arguments': {'session_id': 'studio', 'format': 'usdz'}}}}))
        job.update(operation=failed['operation'], result={
            'scene': 'artifact://usd', 'package': 'artifact://usdz', 'session_id': 'another-room'},
            artifacts=[{'artifact_id': 'usd'}, {'artifact_id': 'usdz'}])
        with self.assertRaisesRegex(ValueError, 'same retained session'):
            self.retry_annotation_fixture(task, job)
        job['result']['session_id'] = 'studio'
        self.assertEqual(self.retry_annotation_fixture(task, job)['capture_generation'], 1)

    def test_recovered_terminal_job_still_cannot_resume_failed_receipt(self):
        task, job = self.annotation_recovery_fixture()
        with self.assertRaisesRegex(ValueError, 'native job is terminal'):
            self.retry_annotation_fixture(task, job, mode='resume')

    def test_repair_stops_before_model_on_service_preflight_failure(self):
        """If baseline real-time pre-checks detect service mismatches, do not call the model or modify the scenario."""
        report = {'issues': [service_issue()], 'passed': False}
        row = {'id': 'source', 'name': 'scene', 'source_directory': str(self.root)}
        original = (self.root / 'program.json').read_bytes()
        with (patch.object(repair, 'inspect_capture_program', return_value=report),
              patch.object(repair, 'author_completion') as author):
            with self.assertRaises(UnsupportedScene) as rejected:
                repair.revise({'artifacts': str(self.root)}, row, self.root / 'repair')
        author.assert_not_called()
        self.assertEqual((self.root / 'program.json').read_bytes(), original)
        self.assertEqual(rejected.exception.issues, [service_issue()])

    def test_waiting_capture_uses_server_recheck_without_spending_repair_attempt(self):
        """Wait for collection calls to resume the original task in real time; do not consume geometry repair attempts if the service is not restored."""
        record = {'state': 'capturing', 'attempt': 1, 'run_id': 'run', 'task_id': 'run.scene'}
        repair.wait_for_service(record, self.task['failure'], 'capturing')
        post = Mock(side_effect=[{'tasks': [{'state': 'FAILED_FINAL'}]}, self.error])
        self.assertFalse(repair.resume_service_wait(record, {}, post))
        self.assertEqual(record['state'], 'waiting_service')
        self.assertEqual(record['attempt'], 1)
        post.side_effect = [{'tasks': [{'state': 'FAILED_FINAL'}]}, {}]
        self.assertTrue(repair.resume_service_wait(record, {}, post))
        self.assertEqual(record['state'], 'capturing')
        self.assertEqual(record['attempt'], 1)
        self.assertEqual(post.call_args.args, ('/retry', {'task_id': 'run.scene'}))

    def test_waiting_candidate_restores_original_feedback_and_attempt(self):
        """Continue the same candidate repair count after service recovery, retaining geometry feedback from before the service outage."""
        original_feedback = {'issues': ['floating object']}
        record = {'state': 'needs_repair', 'attempt': 0, 'pending_repair_attempt': 1,
                  'program_path': str(self.root / 'program.json'), 'failure': original_feedback}
        repair.wait_for_service(record, self.error, 'needs_repair')
        with (patch.object(repair, 'current_capture_settings', return_value=self.settings),
              patch.object(repair, 'require_live_service', side_effect=[self.error, None]) as live):
            self.assertFalse(repair.resume_service_wait(record, {}, Mock()))
            self.assertTrue(repair.resume_service_wait(record, {}, Mock()))
        self.assertEqual(live.call_count, 2)
        self.assertEqual(record['state'], 'needs_repair')
        self.assertEqual(record['failure'], original_feedback)
        self.assertEqual(record['attempt'], 0)
        self.assertEqual(record['pending_repair_attempt'], 1)

    def run_repair_batch_once(self, record, response, *, expect_repair=False):
        """Drive one real batch loop and save state, isolating audits, HTTP, and subsequent polling."""
        batch = self.root / 'batch'
        repair.save(batch / 'targets.json', [{'id': 'source', 'name': 'scene',
                    'source_directory': str(self.root)}])
        status = batch / 'source/status.json'
        repair.save(status, record)
        config = {'artifacts': str(self.root), 'operator_token': 'fixture'}
        request = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
        arguments = ['repair', '--config', str(self.root / 'config.json'),
                     '--workspace', str(self.root), '--directory', str(batch),
                     '--session', 'fixture', '--action', 'execute']
        with (patch('sys.argv', arguments),
              patch('service_access.runtime_config.load_service_config', return_value=config),
              patch('service_access.runtime_config.apply_runtime_environment'),
              patch('service_access.scene_service.post_service_json', request),
              patch.object(repair, 'review', return_value={'can_continue': True}),
              patch.object(repair, 'revise') as revise,
              patch.object(repair.time, 'sleep', side_effect=StopIteration)):
            with self.assertRaises(StopIteration):
                repair.main()
        if expect_repair:
            revise.assert_called_once()
        else:
            revise.assert_not_called()
        return json.loads(status.read_text())

    def test_batch_http_admission_failure_waits_instead_of_repairing(self):
        """The batch real submission branch blocks HTTP service saves as waits, avoiding sending to the repair model."""
        record = {'state': 'planned', 'attempt': 0, 'name': 'scene',
                  'program_path': str(self.root / 'program.json'),
                  'plan_path': str(self.root / 'plan.json'), 'stage_review': {'review_id': 'review'}}
        result = self.run_repair_batch_once(record, ScenePreflightRejected({'issues': [service_issue()]}))
        self.assertEqual(result['state'], 'waiting_service')
        self.assertEqual(result['service_resume_state'], 'planned')
        self.assertEqual(result['attempt'], 0)
        self.assertEqual(result['failure']['issues'], [service_issue()])

    def test_batch_terminal_capture_failure_waits_instead_of_repairing(self):
        """Preserve contract attribution after reading the real failed task branch in batch mode; do not count as a scene defect."""
        record = {'state': 'capturing', 'attempt': 1, 'name': 'scene',
                  'run_id': 'run', 'task_id': 'run.scene'}
        task = {**self.task, 'state': 'FAILED_FINAL'}
        result = self.run_repair_batch_once(record, {'tasks': [task]})
        self.assertEqual(result['state'], 'waiting_service')
        self.assertEqual(result['service_resume_state'], 'capturing')
        self.assertEqual(result['attempt'], 1)
        self.assertEqual(result['failure']['issues'], self.error.issues)

    def test_batch_native_terminal_failure_requires_diagnosis_without_revising_or_recapturing(self):
        """A terminal Isaac receipt is retained and never routed to automatic scene rewrite."""
        record = {'state': 'capturing', 'attempt': 1, 'name': 'scene',
                  'run_id': 'run', 'task_id': 'run.scene'}
        error = RuntimeError('Isaac Sim job job-1 FAILED: material mapping')
        error.job = {'job_id': 'job-1', 'request_id': 'request-1', 'operation': 'scene.capture',
                     'state': 'FAILED', 'failure': {'code': 'UnsupportedMaterial',
                     'message': 'No faithful PBR mapping for native material None'}, 'artifacts': []}
        task = {**self.task, 'state': 'FAILED_FINAL',
                'failure': stage_failure(error, 'capture')}
        result = self.run_repair_batch_once(record, {'tasks': [task]})
        self.assertEqual(result['state'], 'needs_execution_diagnosis')
        self.assertEqual(result['attempt'], 1)
        self.assertEqual(result['failure']['remote_job_failure']['failure']['message'],
                         'No faithful PBR mapping for native material None')

    def test_batch_native_geometry_failure_requires_diagnosis_without_revising_or_recapturing(self):
        """A missing native collider receipt cannot become a scene-layout repair request."""
        record = {'state': 'capturing', 'attempt': 1, 'name': 'scene',
                  'run_id': 'run', 'task_id': 'run.scene'}
        task = {**self.task, 'state': 'FAILED_FINAL',
                'failure': stage_failure(NativeAssetGeometryError(
                    'pottery_wheel', geometry_present=True, colliders_present=False), 'capture')}
        result = self.run_repair_batch_once(record, {'tasks': [task]})
        self.assertEqual(result['state'], 'needs_execution_diagnosis')
        self.assertEqual(result['attempt'], 1)
        self.assertEqual(result['failure']['issues'][0]['code'], 'native_asset_geometry_missing')

    def test_batch_visual_acceptance_failure_still_queues_scene_repair(self):
        """Captured visual/physical rejection continues through the existing repair route."""
        record = {'state': 'capturing', 'attempt': 1, 'name': 'scene',
                  'run_id': 'run', 'task_id': 'run.scene'}
        task = {**self.task, 'state': 'FAILED_FINAL',
                'unit': {**self.task['unit'], 'phase': 'review'},
                'failure': {'scene_review': {'passed': False, 'issues': ['visible object floats']}}}
        self.run_repair_batch_once(record, {'tasks': [task]}, expect_repair=True)

    def test_repair_batch_reports_failures_instead_of_claiming_success(self):
        targets = [{'id': 'good'}, {'id': 'bad'}, {'id': 'blocked'}]
        for identity, state in (('good', 'accepted'), ('bad', 'failed_final'),
                                ('blocked', 'needs_execution_diagnosis')):
            path = self.root / identity / 'status.json'
            repair.save(path, {'state': state})

        summary = repair.batch_summary(targets, self.root)

        self.assertEqual(summary['state'], 'blocked')
        self.assertEqual(summary['accepted'], ['good'])
        self.assertEqual(summary['failed'], ['bad'])
        self.assertEqual(summary['blocked'], ['blocked'])
        self.assertEqual((summary['accepted_count'], summary['failed_count'], summary['blocked_count']), (1, 1, 1))

    def test_repair_batch_succeeds_only_when_every_target_is_accepted(self):
        targets = [{'id': 'first'}, {'id': 'second'}]
        for target in targets:
            repair.save(self.root / target['id'] / 'status.json', {'state': 'accepted'})

        summary = repair.batch_summary(targets, self.root)

        self.assertEqual(summary['state'], 'succeeded')
        self.assertEqual(summary['accepted_count'], len(targets))
        self.assertEqual(summary['failed_count'], 0)
        self.assertEqual(summary['blocked_count'], 0)


if __name__ == '__main__':
    unittest.main()
