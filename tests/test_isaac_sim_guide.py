"""The callable guide reads live discovery without submitting work or scanning a checkout."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import grpc

from capabilities.isaac_sim.grpc import native_pb2 as pb, simulation_pb2 as rpc
from capabilities.isaac_sim.grpc.simulation_pb2_grpc import (
    SimulationServiceServicer, add_SimulationServiceServicer_to_server,
)
from capabilities.isaac_sim.grpc.transport import document
from capabilities.isaac_sim.tool_api import execute


class DiscoveryService(SimulationServiceServicer):
    # Initialize switchable capability availability and service call records.
    def __init__(self):
        self.availability = pb.AVAILABLE
        self.calls = []
        self.job = None

    # Return test capabilities and current availability to distinguish declared from verified support.
    def GetCapabilities(self, request, context):
        self.calls.append('GetCapabilities')
        return pb.Capabilities(api_version='isaacsim_rpc.v1', capabilities=[
            pb.Capability(name='extension.asset.import', availability=self.availability,
                          scope='USD only', details={'parameter_schema': {'type': 'object'}}),
            pb.Capability(name='extension.extended.asset.import', availability=pb.AVAILABLE,
                          scope='Separate extended sessions', details={'parameter_schema': {
                              'type': 'object', 'properties': {'path': {'type': 'string'}},
                              'required': ['path']}})])

    # Return an online API catalog fixture containing field and function identities.
    def GetApiCatalog(self, request, context):
        self.calls.append('GetApiCatalog')
        return pb.ApiCatalog(api_version='isaacsim_rpc.v1', domains=[pb.ApiDomain(
            id='assets', title='Assets', features=[pb.Feature(id='asset-load', title='Import asset',
            support=pb.UNVERIFIED, availability=self.availability,
            request_schema={'type': 'object', 'required': ['source']}),
            pb.Feature(id='sessions.extended.asset.import', title='Import extended asset',
            support=pb.PARTIAL, availability=pb.AVAILABLE,
            request_schema={'type': 'object', 'properties': {'path': {'type': 'string'}},
                            'required': ['path']})])])

    def GetJob(self, request, context):
        self.calls.append('GetJob')
        if self.job is None or request.job_id != self.job.job_id:
            context.abort(grpc.StatusCode.NOT_FOUND, 'No such job')
        return rpc.Job(id=request.job_id, native_job=self.job)


class GuideTests(unittest.TestCase):
    # Start an independent local discovery service and temporary directory for online usage guide testing.
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.service = DiscoveryService()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.pool.shutdown)
        self.server = grpc.server(self.pool)
        add_SimulationServiceServicer_to_server(self.service, self.server)
        port = self.server.add_insecure_port('127.0.0.1:0')
        self.server.start()
        self.addCleanup(lambda: self.server.stop(0).wait())
        self.config = {'providers': {'IsaacSim4A100': {'grpc': {'host': '127.0.0.1', 'port': port}}}}

    # Invoke the read-only discovery entry point and assert that the operation does not initialize the task ownership database or request logs.
    def guide(self, **args):
        # Discovery must not initialize the ownership database or request journal.
        with patch('capabilities.isaac_sim.tool_api.NativeJobs', side_effect=AssertionError('Not a job action')):
            return execute({'action': 'guide', **args}, self.root / 'operations' / 'guide', self.config)

    # Verify that filtering by operation retains incomplete online schemas without fabricating parameters.
    def test_live_operation_filter_preserves_incomplete_schema_without_inventing_parameters(self):
        result = self.guide(operation='extension.asset.import')
        self.assertEqual(self.service.calls, ['GetCapabilities', 'GetApiCatalog'])
        live = result['result']['live']['operations'][0]
        self.assertEqual(live['details']['parameter_schema'], {'type': 'object'})
        self.assertEqual(live['availability'], 'AVAILABLE')
        self.assertEqual(json.loads(Path(result['receipt_path']).read_text()), result['result'])
        self.assertFalse((self.root / '.benchforge').exists())
        self.service.availability = pb.UNAVAILABLE
        self.assertEqual(self.guide(operation='extension.asset.import')['result']['live']['operations'][0]
                         ['availability'], 'UNAVAILABLE')

    # Verify that feature filtering uses the directory's real identity and preserves unverified support status.
    def test_feature_filter_preserves_unverified_support_and_uses_catalog_feature_identity(self):
        result = self.guide(feature_id='asset-load')['result']
        self.assertEqual(result['live']['features'][0]['support'], 'UNVERIFIED')
        self.assertEqual(result['live']['features'][0]['request_schema']['required'], ['source'])
        with self.assertRaisesRegex(ValueError, 'absent from the live Isaac Sim catalog'):
            self.guide(feature_id='extension.asset.import')
        with self.assertRaisesRegex(ValueError, 'absent from the live Isaac Sim capabilities'):
            self.guide(operation='retired.operation')

    def test_benchforge_feature_can_be_looked_up_in_the_host_guide(self):
        result = self.guide(feature_id='benchforge.collect_trajectories')['result']
        operation, = result['workspace_operations'].values()
        self.assertEqual(operation['feature_id'], 'benchforge.collect_trajectories')
        self.assertEqual(result['live']['features'], [])

    # Verify that the default guide simplifies online details while fully documenting the tool's task lifecycle.
    def test_default_guide_is_compact_and_contains_the_complete_tool_lifecycle(self):
        result = self.guide()['result']
        self.assertEqual(result['service'], 'isaacsim_rpc.v1.SimulationService')
        self.assertEqual(result['live']['features'], [])
        self.assertNotIn('details', result['live']['operations'][0])
        self.assertEqual(result['live']['feature_domains'][0]['feature_count'], 2)
        self.assertEqual(set(result['actions']), {'guide', 'capabilities', 'catalog', 'assets', 'upload',
                                                'submit', 'invoke', 'status', 'wait', 'cancel', 'download',
                                                'open_scene', 'register_trajectory', 'collect_trajectories',
                                                'sync_jobs', 'register_trajectories'})

    def test_recording_workflow_reports_missing_routes_even_on_an_operation_detail_page(self):
        from capabilities.isaac_sim.guide import usage
        capabilities = {'capabilities': [
            {'name': 'extension.physics.step', 'availability': 'AVAILABLE'},
            {'name': 'extension.scene.capture', 'availability': 'PARTIAL'},
        ]}
        result = usage(capabilities, {}, operation='extension.physics.step')
        recording = result['retained_scene_recording']
        self.assertEqual(recording['operation_availability']['physics.step'], 'AVAILABLE')
        self.assertEqual(recording['operation_availability']['scene.capture'], 'PARTIAL')
        self.assertEqual(recording['operation_availability']['world.observe'], 'ABSENT')
        self.assertIn('cameras=[camera_prim]', recording['sample'])
        self.assertIn('accepted plan', recording['sample'])
        self.assertIn('original request_id', recording['resume'])
        self.assertIn('Keep the planned sample count and physics clock', recording['resume'])
        self.assertIn('closed', recording['static'])
        self.assertIn('provenance.native_episode_id', recording['register'])
        registration = result['workspace_operations']['benchforge.register_trajectory']
        self.assertEqual(registration['action'], 'invoke')
        self.assertEqual(set(registration['request']), {'task_id', 'revision', 'import_job_id', 'samples'})
        self.assertEqual(len(registration['request']['samples']), 3)
        self.assertEqual(set(registration['request']['samples'][0]),
                         {'camera_edit', 'physics_step', 'state_observation', 'sensor_capture'})

    # Verify that standard and extended operation families each retain online schemas and support status.
    def test_standard_and_extended_families_preserve_separate_live_schemas_and_support(self):
        standard = self.guide(operation='extension.asset.import')['result']['live']['operations']
        extended = self.guide(operation='extension.extended.asset.import')['result']['live']['operations']
        self.assertEqual(len(standard), 1)
        self.assertEqual(len(extended), 1)
        self.assertEqual(standard[0]['details']['parameter_schema'], {'type': 'object'})
        self.assertEqual(extended[0]['details']['parameter_schema']['required'], ['path'])
        self.assertEqual(extended[0]['scope'], 'Separate extended sessions')
        feature = self.guide(feature_id='sessions.extended.asset.import')['result']['live']['features'][0]
        self.assertEqual(feature['support'], 'PARTIAL')
        self.assertEqual(feature['request_schema']['properties'], {'path': {'type': 'string'}})

    def observe(self, job, action='status'):
        self.service.job = job
        self.service.calls.clear()
        with patch('capabilities.isaac_sim.tool_api.NativeJobs') as jobs:
            jobs.return_value.require.return_value = job.request_id
            result = execute({'action': action, 'job_id': job.job_id},
                             self.root / 'operations' / action, self.config)
        self.assertEqual(result['job'], document(job))
        self.assertEqual(json.loads(Path(result['receipt_path']).read_text()), document(job))
        self.assertEqual(self.service.calls, ['GetJob'] * (2 if action == 'wait' else 1))
        return result

    def test_failed_extended_capture_preserves_job_and_guides_camera_recovery(self):
        job = pb.Job(job_id='capture', request_id='capture-request',
                     operation='extension.extended.scene.capture', state=pb.FAILED,
                     failure=pb.Failure(code='FAILED_PRECONDITION',
                                        message='a perspective USD camera is required'))
        for action in ('status', 'wait'):
            with self.subTest(action=action):
                hint = self.observe(job, action)['recovery_hint']
                self.assertIn('benchforge_capture(scene_program_path=...)', hint)
                self.assertIn('extension.extended.scene.inspect', hint)
                self.assertIn('extension.extended.scene.capture', hint)
                self.assertIn('same session_id', hint)
                self.assertIn('perspective Camera prims', hint)
                self.assertIn('new request_id', hint)

    def test_camera_hint_only_applies_to_the_observed_failure(self):
        capture = 'extension.extended.scene.capture'
        camera_error = 'a perspective USD camera is required'
        cases = [
            (capture, pb.CANCELLED, camera_error),
            (capture, pb.FAILED, 'renderer ran out of memory'),
            ('extension.scene.capture', pb.FAILED, camera_error),
            ('extension.extended.scene.inspect', pb.FAILED, camera_error),
            (capture, pb.SUCCEEDED, ''),
        ]
        for operation, state, message in cases:
            with self.subTest(operation=operation, state=state, message=message):
                job = pb.Job(job_id='capture', request_id='capture-request', operation=operation,
                             state=state, failure=pb.Failure(message=message))
                self.assertNotIn('recovery_hint', self.observe(job))
