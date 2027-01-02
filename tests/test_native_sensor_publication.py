import json
from pathlib import Path

import numpy as np
import pytest

from capabilities.data_acquisition.measurements.public_measurements import backproject_rgbd
from capabilities.dataset_authoring.public_sensors import load_sensor_page


def test_axial_and_range_backprojection_reproject_to_the_same_source_pixels():
    depth = np.array([[2., 2.], [2., 2.]])
    valid = np.array([[True, False], [True, True]])
    frame = {'K': [[4., 0., 1.], [0., 4., 1.], [0., 0., 1.]],
             'pixel_center_offset_px': [.5, .5], 'T_reference_camera_optical': np.eye(4)}
    for depth_kind in ('axial_depth', 'euclidean_range'):
        points, (y, x) = backproject_rgbd(depth, valid, frame, depth_kind=depth_kind)
        pixels = points @ np.asarray(frame['K']).T
        np.testing.assert_allclose(pixels[:, :2] / pixels[:, 2:3], np.column_stack([x + .5, y + .5]))
        observed_depth = points[:, 2] if depth_kind == 'axial_depth' else np.linalg.norm(points, axis=1)
        np.testing.assert_allclose(observed_depth, depth[valid])


def test_public_contact_page_keeps_empty_tick_and_checks_asset_closure(tmp_path):
    from capabilities.dataset_authoring.production import validate_public_assets
    from capabilities.scene_library.observations import public_sensor_preview
    from capabilities.scene_library.sensor_publication import _publish

    source = {'job_id': 'native'}
    published = _publish(tmp_path, 'contact', 'contact', [
        (1, .01, [], source),
        (2, .02, [[.02, 0, 1, .1, 0, 0, 0, 0, 1, .78, -.001]], source),
    ], frame='world', labels=['object', 'surface'])
    manifest, page = map(Path, published['assets'])
    value = json.loads(manifest.read_text())
    assert [row['status'] for row in value['time_index']] == ['empty', 'reported']
    assert load_sensor_page(page).shape == (1, 11)
    assert set(validate_public_assets([manifest, page])) == {manifest, page}
    registered = {'public_sensors': [published]}
    assert public_sensor_preview(tmp_path, registered)[0]['sensor'] == 'contact'
    assert public_sensor_preview(tmp_path, registered, 0, 0)['rows'] == []
    preview = public_sensor_preview(tmp_path, registered, 0, 1)
    assert preview['object_labels'] == ['object', 'surface']
    assert preview['rows'][0][preview['columns'].index({'name': 'normal_force_n', 'unit': 'N'})] == .78
    with pytest.raises(ValueError, match='asset closure'):
        validate_public_assets([manifest])
    value['time_index'][1]['timestamp_s'] += .001
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='indexed tick time'):
        validate_public_assets([manifest, page])



def test_sensor_request_binding_matrix_covers_legacy_and_embodied_routes():
    from itertools import combinations
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
    from capabilities.scene_library.sensor_publication import validate_public_request

    channels = {
        'imu': True,
        'contact': {'object_labels': {'/World/Body': 'subject', '/World/Floor': 'floor'}},
        'rgbd_point_cloud': {'depth_kind': 'axial_depth', 'include_rgb': True},
    }
    cases = 0
    for count in (1, 2, 3):
        for selected in combinations(channels, count):
            request = {key: channels[key] for key in selected}
            physical = bool({'imu', 'contact'} & set(selected))
            for body in (None, '/World/Body'):
                for camera in (None, '/World/DetachedCamera', '/World/Body/Camera'):
                    for version in (None, MOUNT_CONTRACT):
                        embodied = version == MOUNT_CONTRACT
                        valid = not ((physical or embodied) and body is None)
                        valid = valid and not ((embodied or 'rgbd_point_cloud' in selected) and camera is None)
                        if (physical or embodied) and camera is not None:
                            valid = valid and camera == '/World/Body/Camera'
                        if valid:
                            validate_public_request(request, body_path=body, camera_path=camera, mount_contract=version)
                        else:
                            with pytest.raises(ValueError):
                                validate_public_request(request, body_path=body, camera_path=camera, mount_contract=version)
                        cases += 1
    assert cases == 84



def test_published_sensor_bundle_binds_native_snapshot_rgbd_and_movable_carrier(tmp_path):
    from copy import deepcopy
    from PIL import Image
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
    from capabilities.scene_library.sensor_publication import publish_sensors

    body, floor = '/World/Body', '/World/Floor'
    annotation = tmp_path / 'frame.npz'
    valid = np.array([[True, False, True], [True, True, True]])
    np.savez(annotation, depth_m=np.full((2, 3), 2.), valid=valid)
    rgb = tmp_path / 'rgb.png'
    pixels = np.arange(18, dtype=np.uint8).reshape(2, 3, 3)
    Image.fromarray(pixels).save(rgb)

    def artifact(path):
        stat = path.stat()
        return {'path': str(path), 'version': [stat.st_size, stat.st_mtime_ns], 'artifact_id': path.name}

    install = {'kind': 'rigid_camera_carrier', 'carrier_motion': 'dynamic',
               'T_body_camera_usd': np.eye(4).tolist()}
    frame = {'job_id': 'capture', 'view_id': 'view_0', 'physics_tick': 2,
             'frame': {'camera_world': np.eye(4).tolist(), 'K': [[2, 0, 1.5], [0, 2, 1], [0, 0, 1]],
                       'resolution': [3, 2], 'pixel_center_offset_px': [.5, .5],
                       'sensor_mount': {**install, 'carrier_path': body}},
             'rgb': artifact(rgb), 'private_inputs': {'annotations.npz': artifact(annotation)}}
    reading = {'specific_force_body_m_s2': [0., 0., 9.81], 'angular_velocity_body_rad_s': [0., 0., 1.]}
    sample = {'step': 2, 'timestamp_sim': .02, 'jobs': {'physics_step': 'physics'},
              'sensors': {'imu': {body: reading}, 'imu_model': 'ideal_body_frame_specific_force',
                          'contacts': {body: [{'other_prim_path': floor, 'position_world_m': [0., 0., 0.],
                                               'normal_world': [0., 0., 1.], 'normal_force_n': .78,
                                               'separation_m': -.001}]}, 'contact_model': 'ovphysx_cpu_last_tick'}}
    request = {'imu': True, 'contact': {'object_labels': {body: 'subject', floor: 'floor'}},
               'rgbd_point_cloud': {'depth_kind': 'axial_depth', 'include_rgb': True}}
    lookup = lambda job, operation: (None, {})
    outputs = publish_sensors(tmp_path / 'published', request, [sample], [frame], body, None, lookup,
                              mount=install, mount_contract=MOUNT_CONTRACT)
    assert [row['sensor'] for row in outputs] == ['imu', 'contact', 'rgbd_point_cloud']
    imu, contacts, cloud = [load_sensor_page(row['assets'][1]) for row in outputs]
    np.testing.assert_allclose(imu, [[.02, 0, 0, 9.81, 0, 0, 1.]])
    np.testing.assert_allclose(contacts, [[.02, 1, 0, 0, 0, 0, 0, 0, 1, .78, -.001]])
    y, x = np.nonzero(valid)
    expected = np.column_stack([np.full(len(x), .02), x - 1., y - .5, np.full(len(x), 2.), pixels[y, x]])
    np.testing.assert_allclose(cloud, expected)
    for output in outputs:
        manifest = json.loads(Path(output['manifest']).read_text())
        assert manifest['mount'] == install
        assert output['sources'][0]['job_id'] in {'physics', 'capture'}
    mismatched = deepcopy(frame)
    mismatched['frame']['sensor_mount']['carrier_path'] = '/World/Other'
    with pytest.raises(ValueError, match='same verified movable carrier'):
        publish_sensors(tmp_path / 'wrong-carrier', request, [sample], [mismatched], body, None, lookup,
                        mount=install, mount_contract=MOUNT_CONTRACT)
    rgb.write_bytes(b'changed after original capture')
    with pytest.raises(ValueError, match='changed after it was registered'):
        publish_sensors(tmp_path / 'changed-input', {'rgbd_point_cloud': request['rgbd_point_cloud']},
                        [sample], [frame], body, None, lookup)


def test_native_history_publication_rejects_truncation_extra_rows_time_and_transport_changes(tmp_path):
    from capabilities.scene_library.sensor_publication import _native_rows
    from capabilities.dataset_authoring.public_sensors import SOURCES
    from capabilities.isaac_sim.grpc import native_pb2
    from google.protobuf.json_format import ParseDict

    history = tmp_path / 'native-history.jsonl'
    original = [{'physics_tick': tick, 'timestamp_s': tick * .01,
                 'readings': {'/World/Body': {'angular_velocity_body_rad_s': [0, 0, 1]}}} for tick in (2, 4)]
    result = {'sensor_history': {'schema': 'native-physics-sensor-history/v1', 'start_tick': 0,
                                 'end_tick': 4, 'start_time_s': 0., 'dt': .01, 'channels': {'imu': {
                                     'source_kind': SOURCES['imu'], 'interval_ticks': 2,
                                     'sample_count': 2, 'first_tick': 2, 'last_tick': 4,
                                     'page': 'artifact://history'}}}}
    job = ParseDict({'job_id': 'physics', 'request_id': 'registered', 'revision': 1,
                     'state': 'SUCCEEDED', 'result': result,
                     'artifacts': [{'artifact_id': 'history', 'size_bytes': 512}]}, native_pb2.Job())
    sample = {'step': 4, 'steps': 4, 'dt': .01, 'timestamp_sim': .04,
              'jobs': {'physics_step': 'physics'}}

    class Client:
        checksum = 'transport-value'

        def get(self, identity):
            assert identity == 'physics'
            return job

        def artifact_checksums(self, projection, required):
            assert [artifact.artifact_id for artifact in projection.artifacts] == ['history']
            return {'history': 'transport-value'}

        def download(self, projection, destination):
            assert projection.request_id == 'registered'
            return [{'artifact_id': 'history', 'sha256': self.checksum, 'source_path': str(history)}]

    client = Client()
    lookup = lambda identity, operation: (job, {'sensor_history': {'imu': 2}})

    def read(rows):
        history.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        return list(_native_rows(client, [sample], tmp_path, 'imu', lookup))

    rows = read(original)
    assert [row[0] for row in rows] == [2, 4]
    assert [row[1] for row in rows] == [.02, .04]
    with pytest.raises(ValueError, match='shorter than its index'):
        read(original[:1])
    with pytest.raises(ValueError, match='beyond its completed tick range'):
        read([*original, original[-1]])
    changed = [{**original[0], 'timestamp_s': .03}, original[1]]
    with pytest.raises(ValueError, match='indexed timestamps'):
        read(changed)
    client.checksum = 'different-transport-value'
    with pytest.raises(ValueError, match='original transport artifact'):
        read(original)


def test_native_retained_cpu_imu_and_contact_history(tmp_path):
    pytest.importorskip('ovphysx')
    pytest.importorskip('ovstage')
    from tianshu.worker import RetainedSessions
    from capabilities.dataset_authoring.physx_episode_worker import scene, material, box

    stage = scene()
    surface = material(stage)
    floor, subject = '/World/Floor', '/World/Object'
    box(stage, surface, floor, [0, 0, -.04], [2, 2, .08])
    box(stage, surface, subject, [0, 0, .16], [.06, .06, .06], mass=.08)
    request = {'steps': 110, 'dt': 1/240, 'imu': True, 'contacts': True, 'sensor_bodies': [subject],
               'sensor_history': {'imu': 2.0, 'contacts': 1.0}}
    metadata = {'physics_tick': 0, 'observation': None}
    runtime = RetainedSessions(tmp_path)
    result = runtime.physics_step(stage, metadata, request, tmp_path)
    native = result['sensor_history']
    imu = [json.loads(line) for line in Path(native['channels']['imu']['page']).read_text().splitlines()]
    contact = [json.loads(line) for line in Path(native['channels']['contacts']['page']).read_text().splitlines()]
    assert (native['start_tick'], native['end_tick']) == (0, 110)
    assert [row['physics_tick'] for row in imu] == list(range(2, 111, 2))
    assert [row['physics_tick'] for row in contact] == list(range(1, 111))
    initial = imu[0]['readings'][subject]['specific_force_body_m_s2']
    final = imu[-1]['readings'][subject]['specific_force_body_m_s2']
    np.testing.assert_allclose(initial, 0, atol=.02)
    np.testing.assert_allclose(final, [0, 0, 9.81], atol=.1)
    assert contact[0]['readings'][subject] == []
    reports = contact[-1]['readings'][subject]
    assert reports and all(row['other_prim_path'].startswith(floor) for row in reports)
    np.testing.assert_allclose([np.linalg.norm(row['normal_world']) for row in reports], 1, atol=1e-5)
    assert sum(row['normal_force_n'] for row in reports) == pytest.approx(.08 * 9.81, abs=.02)
    np.testing.assert_allclose([row['normal_world'] for row in reports], [[0, 0, 1]] * len(reports), atol=1e-5)
    assert result['imu'] == imu[-1]['readings']
    assert result['contacts'] == contact[-1]['readings']


def test_native_imu_reports_angular_velocity_in_radians_per_second(tmp_path):
    pytest.importorskip('ovphysx')
    pytest.importorskip('ovstage')
    from pxr import Gf, UsdPhysics
    from tianshu.worker import RetainedSessions
    from capabilities.dataset_authoring.physx_episode_worker import scene, material, box

    stage = scene()
    body = box(stage, material(stage), '/World/Object', [0, 0, 1], [.06] * 3, mass=.08)
    UsdPhysics.RigidBodyAPI(body).CreateAngularVelocityAttr(Gf.Vec3f(0, 0, 180))
    runtime = RetainedSessions(tmp_path)
    result = runtime.physics_step(stage, {'physics_tick': 0}, {'steps': 3, 'dt': 1/240, 'imu': True}, tmp_path)
    observed = result['imu']['/World/Object']
    np.testing.assert_allclose(observed['angular_velocity_body_rad_s'], [0, 0, np.pi], atol=.01)
    np.testing.assert_allclose(observed['specific_force_body_m_s2'], [0, 0, 0], atol=.02)
    assert 'sensor_history' not in result


def test_sparse_detection_replays_the_registered_dense_source(tmp_path):
    from types import SimpleNamespace
    from PIL import Image
    from capabilities.dataset_authoring.sparse_detections import sparse_detections
    from capabilities.dataset_authoring.answer_scoring import score
    from capabilities.scene_library.sensor_publication import publish_sensors, validate_public_request
    from capabilities.task_catalog.benchmark import catalog_definitions

    def artifact(path):
        stat = path.stat()
        return {'path': str(path), 'version': [stat.st_size, stat.st_mtime_ns], 'artifact_id': path.name}

    annotation = tmp_path / 'frame.npz'
    depth = np.ones((4, 4)) * 2
    depth[2, 2] = 3
    np.savez(annotation, depth_m=depth, valid=np.ones_like(depth, dtype=bool))
    rgb = tmp_path / 'rgb.png'
    Image.new('RGB', (4, 4), 'red').save(rgb)
    frame = {'job_id': 'capture', 'view_id': 'view_0', 'physics_tick': 2,
             'frame': {'camera_world': np.eye(4).tolist(), 'K': [[2, 0, 2], [0, 2, 2], [0, 0, 1]],
                       'resolution': [4, 4], 'pixel_center_offset_px': [.5, .5]},
             'rgb': artifact(rgb), 'private_inputs': {'annotations.npz': artifact(annotation)}}
    request = {'rgbd_point_cloud': {'depth_kind': 'axial_depth', 'include_rgb': True, 'pixel_stride': 2}}
    validate_public_request(request, camera_path='/World/Camera', body_path=None)
    delivered = publish_sensors(tmp_path, request, [{'step': 2, 'timestamp_sim': .02}], [frame], None, None, None)
    record = {'template_id': 'C66-T03', 'provenance': {'native_episode_id': 'episode'},
              'assets': delivered[0]['assets'], 'observation_inputs': [
                  {'source': 'assets', 'index': 0, 'role': 'sensor_data',
                   'representation': 'sensor_files', 'label': 'Colored points'}]}
    receipt = {'native_episodes': [{'id': 'episode', 'succeeded': True, 'path': str(tmp_path / 'episode.json'),
                                    'public_sensors': delivered}]}
    capture = SimpleNamespace(record=record, base=tmp_path, receipt=receipt, dependencies=set())
    params = {'pointcloud': {'pixel_stride': 2, 'boxes': 'visible point AABB in camera optical metres',
                             'groups': '4-connected sampled pixels, dominant channel margin >=64'}, 'classes': ['red']}
    answer = sparse_detections(capture, params)
    assert answer == {'detections': [{'center': [-.375, -.375, 2.5], 'size': [2.25, 2.25, 1.],
                                      'class': 'red', 'confidence': 1.}]}
    template = next(row for row in catalog_definitions() if row['id'] == 'C66-T03')
    assert score({'answer': answer, 'parameters': params}, answer, template)['success']
    assert sparse_detections(capture, {**params, 'classes': ['blue']}) == {'detections': []}
    rgb.write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed'):
        sparse_detections(capture, params)
