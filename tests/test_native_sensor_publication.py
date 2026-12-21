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
