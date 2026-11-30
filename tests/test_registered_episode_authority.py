"""Native episode registration, source identity and scoped receipt regression tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zipfile

from google.protobuf.json_format import ParseDict

from capabilities.isaac_sim.grpc import native_pb2
from capabilities.scene_library import registered_trajectory as service
from capabilities.scene_library.registered_episode_receipts import receipt_path, registered_native_episodes
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, sample_evidence
from storage.files import write_json


def native(job, operation, result, timestamp):
    return ParseDict({'job_id': job, 'request_id': 'request-' + job, 'operation': 'extension.' + operation,
                      'state': 'SUCCEEDED', 'result': result, 'created_at_unix': timestamp}, native_pb2.Job())


def native_sample(index):
    camera, session = '/World/Scene/Camera', 'native-session'
    tick = 10 * (index + 1)
    state = {'prim_path': '/World/Scene/cup', 'position_world_m': [1, 2, 3], 'orientation_xyzw': [0, 0, 0, 1],
             'linear_velocity_world_m_s': [0, 0, 0], 'angular_velocity_world_rad_s': [0, 0, 0]}
    position = [index, 0, 2]
    args = [{'changes': [{'op': 'transform', 'path': camera, 'translation': position}]},
            {'steps': 10, 'dt': .02}, {}, {'cameras': [camera]}]
    frame = {'camera': camera, 'camera_world': [[1, 0, 0, index], [0, 1, 0, 0], [0, 0, 1, 2], [0, 0, 0, 1]]}
    measured = {'physics_tick': tick, 'dt': .02, 'bodies': [state]}
    outputs = [{'changes_applied': 1}, {**measured, 'steps': 10}, measured, {'physics_tick': tick, 'frames': [frame]}]
    return {role: (native(f'{index * 10 + i:032x}', operation, {'session_id': session, **output}, index * 10 + i + 10),
                   {'session_id': session, **arg})
            for i, ((role, operation), arg, output) in enumerate(zip(ROLES.items(), args, outputs))}


class RegisteredEpisodeAuthorityTests(unittest.TestCase):
    def test_same_tick_observations_may_be_acquired_in_either_order(self):
        jobs = native_sample(0)
        jobs['state_observation'][0].created_at_unix = 15
        row = sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})
        self.assertEqual((row['step'], row['created']), (10, 15))
        self.assertEqual(row['bodies'][0]['prim_path'], '/World/Scene/cup')
        jobs['sensor_capture'][0].result.update({'physics_tick': 11})
        with self.assertRaisesRegex(ValueError, 'clock'):
            sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})


    def test_rejects_non_camera_edit_and_unaccounted_world_changes(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        jobs = native_sample(0)
        jobs['camera_edit'][1]['changes'][0]['path'] = '/World/Scene/cup'
        with self.assertRaisesRegex(ValueError, 'camera transform'):
            sample_evidence(jobs, 'native-session', '/World/Scene', {'created': 1, 'tick': 0, 'dt': None})
        client = SimpleNamespace(endpoint='endpoint', get=lambda _: SimpleNamespace(request_id='other', created_at_unix=12))
        write_json(tmp_path / 'receipt.json', {'job_id': 'other'})
        history = {'other': (tmp_path, {'endpoint': 'endpoint', 'payload': {
            'extension': {'operation': 'scene.edit', 'arguments': {'session_id': 'native-session'}}}})}
        with self.assertRaisesRegex(ValueError, 'Unaccounted'):
            service._check_edits(history, client, set(), 'native-session', 14)
        service._check_edits(history, client, set(), 'native-session', 11)


    def test_cannot_replace_native_job_with_caller_payload(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        client = SimpleNamespace(endpoint='x', get=lambda _: native('a', 'asset.import', {}, 1))
        owners = Mock()
        owners.require.return_value = 'request-a'
        frozen = {'request_id': 'request-a', 'endpoint': 'x', 'feature': False, 'payload': {'extension': {
            'operation': 'asset.import', 'arguments': {}}}}
        write_json(tmp_path / 'receipt.json', {'request_id': 'request-a', 'job_id': 'a'})
        with patch.object(service, 'current_access', return_value=SimpleNamespace(scope=SimpleNamespace(session_id='s'))):
            with self.assertRaisesRegex(ValueError, 'service-owned'):
                service._owned_job('a', 'asset.import', client, owners, {})
            job, _ = service._owned_job('a', 'asset.import', client, owners, {'request-a': (tmp_path, frozen)})
            self.assertEqual(job.job_id, 'a')
            with self.assertRaisesRegex(ValueError, 'mismatch'):
                service._owned_job('b', 'asset.import', client, owners, {'request-a': (tmp_path, frozen)})
        with self.assertRaisesRegex(ValueError, 'Provide'):
            service._validate({'task_id': 'x', 'revision': 0, 'local_manifest': 'work/trajectory.json'})


    def test_extracted_export_checks_all_material_inputs_and_exact_stage_bytes(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        attempt, assets = tmp_path / 'attempt', tmp_path / 'assets'
        export = attempt / 'jobs/export'
        package = export / 'artifacts/p/scene.usdz'
        package.parent.mkdir(parents=True)
        with zipfile.ZipFile(package, 'w') as stream:
            for name, data in [('scene.usdc', b'STAGE'), ('tex.png', b'PIXELS'), ('0/OmniPBR.mdl', b'module')]:
                stream.writestr(name, data)
        write_json(export / 'request.json', {'endpoint': 'local', 'request_id': 'export-r', 'payload': {
            'extension': {'operation': 'scene.export', 'arguments': {'format': 'usdz', 'session_id': 'production'}}}})
        write_json(export / 'receipt.json', {'job_id': 'export-j', 'request_id': 'export-r', 'state': 'SUCCEEDED',
            'operation': 'extension.scene.export', 'result': {'package': 'artifact://p', 'session_id': 'production'}})
        write_json(export / 'artifacts/files.json', {'job_id': 'export-j', 'files': [
            {'name': 'scene.usdz', 'artifact_id': 'p', 'size_bytes': package.stat().st_size, 'sha256': 'export-digest'}]})
        bundle = assets / 'uploaded'
        bundle.mkdir(parents=True)
        (bundle / 'scene.usdc').write_bytes(b'STAGE')
        (bundle / 'tex.png').write_bytes(b'PIXELS')
        handle = SimpleNamespace(asset_id='uploaded', files=['scene.usdc', 'tex.png'])
        client = SimpleNamespace(call=lambda _: SimpleNamespace(assets=[handle]), endpoint='local')
        resources = Mock()
        resources.access.root_path = str(tmp_path / 'workspace')
        args = client, resources, attempt, {'session_id': 'production'}, {
            'source': {'asset_id': 'uploaded', 'relative_path': 'scene.usdc'}, 'path': '/World/Scene'}
        mount = {'local': str(assets)}
        with patch('capabilities.scene_library.trajectory_lineage.read_document', return_value=None):
            result = verify_import(*args, {'cuda_ad_rgb'}, mount)
            self.assertEqual(result['omitted_renderer_mapped_mdl'], ['0/OmniPBR.mdl'])
            with self.assertRaisesRegex(ValueError, 'dependency'):
                verify_import(*args, {'native_rtx'}, mount)
            with self.assertRaisesRegex(ValueError, 'private upload'):
                verify_import(*args, {'cuda_ad_rgb'}, {})
            (bundle / 'tex.png').write_bytes(b'SPOOF!')
            with self.assertRaisesRegex(ValueError, 'tex.png'):
                verify_import(*args, {'cuda_ad_rgb'}, mount)
            handle.files.remove('tex.png')
            with self.assertRaisesRegex(ValueError, 'dependency'):
                verify_import(*args, {'cuda_ad_rgb'}, mount)


    def test_private_receipt_binding_and_file_versions(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        owner = SimpleNamespace(host_id='h', session_id='s', workspace_id='w', owner_id='u', policy_epoch=1, root_generation=1)
        access = SimpleNamespace(root_path=str(tmp_path / 'workspace'), scope=owner)
        scene = {'task_id': 'sf_real.scene0', 'revision': 0, 'capture_token': 'token', 'source_directory': str(tmp_path / 'authority')}
        episode = 'trajectory-' + '1' * 32
        with patch('capabilities.scene_library.registered_episode_receipts.current_access', return_value=access):
            path = receipt_path(scene, episode)
            path.parent.mkdir(parents=True)
            rgb = path.parent / 'frame.png'
            rgb.write_bytes(b'png')
            out = {'path': str(rgb), 'version': [3, rgb.stat().st_mtime_ns]}
            write_json(path, {'owner': ['h', 's', 'w', 'u', 1, 1], 'id': episode, 'schema': 'benchforge.registered-native-trajectory/v1',
                'source_task_id': scene['task_id'], 'source_revision': 0, 'capture_token': 'token',
                'frames': [{'rgb': out, 'private_inputs': {}}], 'trajectory': []})
            result, = registered_native_episodes(scene, [episode])
            self.assertEqual(result['path'], str(path))
            self.assertEqual(result['frames'][0]['receipt_path'], str(path))
            owner.session_id = 'foreign'
            with self.assertRaises(PermissionError):
                registered_native_episodes(scene, [episode])
            owner.session_id = 's'
            with self.assertRaisesRegex(ValueError, 'lineage'):
                registered_native_episodes({**scene, 'capture_token': 'changed'}, [episode])
            rgb.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                registered_native_episodes(scene, [episode])
