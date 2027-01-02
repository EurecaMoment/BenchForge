"""A new sensor plan binds all modalities to the same movable camera carrier."""
from copy import deepcopy
from pathlib import Path
import json

import numpy as np
import pytest

from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT, validate_sensor_mount


def mount(mode='dynamic'):
    value = {'kind': 'rigid_camera_carrier', 'T_body_camera_usd': np.eye(4).tolist()}
    if mode is not None:
        value['carrier_motion'] = mode
    return value


def test_mount_contract_keeps_legacy_and_classifies_fixed_carriers():
    validate_sensor_mount(mount(None))
    validate_sensor_mount(mount('fixed'))
    for mode in ('dynamic', 'kinematic_controlled'):
        validate_sensor_mount(mount(mode), require_movable=True)
    for mode in (None, 'fixed'):
        with pytest.raises(ValueError, match='movable'):
            validate_sensor_mount(mount(mode), require_movable=True)
    scaled = mount()
    scaled['T_body_camera_usd'][0][0] = 2
    with pytest.raises(ValueError, match='unscaled'):
        validate_sensor_mount(scaled, require_movable=True)


def test_embodied_route_clearance_uses_carrier_translation_and_rotation():
    from capabilities.scene_library.trajectory_geometry import route_poses

    body, camera = '/World/Carrier', '/World/Carrier/Camera'
    plan = {'sensor_mount_contract': MOUNT_CONTRACT,
            'tracks': [{'camera_path': camera, 'body_path': body}],
            'samples': [[], [{'path': body, 'translation': [2., 0., 0.], 'rotation_deg': [0., 0., 90.]}]]}
    poses = route_poses(plan, {body: [0., 0., 0.], camera: [1., 0., 0.5]}, {})
    np.testing.assert_allclose(poses[0][camera]['translation'], [1., 0., 0.5])
    np.testing.assert_allclose(poses[1][camera]['translation'], [2., 1., 0.5])


def test_rgbd_new_request_requires_the_camera_and_its_carrier():
    from capabilities.scene_library.sensor_publication import validate_public_request

    settings = {'rgbd_point_cloud': {'depth_kind': 'axial_depth', 'include_rgb': False}}
    # Historical point-only registration remains readable.
    validate_public_request(settings, camera_path='/World/Camera')
    with pytest.raises(ValueError, match='carrier'):
        validate_public_request(settings, camera_path='/World/Camera', mount_contract=MOUNT_CONTRACT)
    with pytest.raises(ValueError, match='mounted camera'):
        validate_public_request(settings, body_path='/World/Carrier', mount_contract=MOUNT_CONTRACT)
    validate_public_request(settings, body_path='/World/Carrier',
                            camera_path='/World/Carrier/Camera', mount_contract=MOUNT_CONTRACT)


def test_rgbd_admission_checks_mount_for_every_modality_and_exact_rgb_carrier(tmp_path):
    from capabilities.dataset_authoring.production import validate_observation_sensor_assets
    from capabilities.scene_library.sensor_publication import _publish

    source = {'job_id': 'native'}
    calibration = {
        'K': [[2, 0, .5], [0, 2, .5], [0, 0, 1]], 'pixel_center_offset_px': [.5, .5],
        'T_reference_camera_optical': np.eye(4).tolist(), 'depth_kind': 'axial_depth',
        'image_size_px': [1, 1],
    }
    def publish(name, body_mount):
        (tmp_path / name).mkdir()
        return _publish(tmp_path / name, 'rgbd', 'rgbd_point_cloud',
                        [(10, .1, [[.1, 0, 0, 1]], source)], frame='camera_optical',
                        calibration=calibration, mount=body_mount)

    result = publish('mounted', mount())
    assets = result['assets']
    references = [{'source': 'media', 'index': 0, 'label': 'RGB', 'representation': 'image'},
                  {'source': 'assets', 'index': 0, 'label': 'depth points', 'representation': 'sensor_table'}]
    spec = {'observation_inputs': references}
    requirements = {'channels': ['rgb', 'rgbd_point_cloud'], 'sensor_mount': 'rigid_camera_carrier',
                    'sensor_mount_contract': MOUNT_CONTRACT}
    carrier = '/World/Carrier'
    native_mount = {key: value for key, value in mount().items() if key != 'kind'}
    native_mount['carrier_path'] = carrier
    episode = {'id': 'episode', 'sensor_mount': mount(), 'sensor_carrier_path': carrier,
               'motion_subject': '/World/ExternalEventObject',
               'frames': [{'job_id': 'capture', 'view_id': 'view_0', 'physics_tick': 10,
                           'frame': {'sensor_mount': native_mount}}]}
    provenance = {'retained_frames': [{'batch_id': 'episode', 'job_id': 'capture', 'view_id': 'view_0'}]}
    validate_observation_sensor_assets(spec, 1, assets, None, requirements=requirements,
                                       sensor_episode=episode, source=provenance)
    wrong_camera = deepcopy(episode)
    wrong_camera['frames'][0]['frame']['sensor_mount']['carrier_path'] = '/World/OtherCarrier'
    with pytest.raises(ValueError, match='same registered movable'):
        validate_observation_sensor_assets(spec, 1, assets, None, requirements=requirements,
                                           sensor_episode=wrong_camera, source=provenance)
    missing = publish('legacy', None)
    with pytest.raises(ValueError, match='same native rigid body'):
        validate_observation_sensor_assets(spec, 1, missing['assets'], None, requirements=requirements,
                                           sensor_episode=episode, source=provenance)
    legacy = {'channels': ['rgbd_point_cloud'], 'sensor_mount': 'rigid_camera_carrier'}
    validate_observation_sensor_assets({'observation_inputs': references[1:]}, 1, missing['assets'], None,
                                       requirements=legacy)


def test_render_channels_do_not_require_an_embodied_carrier(tmp_path):
    from pipelines.benchmark.design import planner

    static = {'camera_pose': True, 'channels': ['rgb', 'depth_m', 'instance_id', 'valid']}
    args = {'objective': 'Make spatial intelligence questions.', 'selections': [
        {'template_ids': ['C01-T01'], 'count': 1, 'reason': 'Measure calibrated spatial geometry'}],
        'inputs': {'observation_requirements': {'C01-T01': static}}}
    result = planner._plan_with_templates(args, tmp_path / 'static', {}, {}, None, None)
    plan = json.loads(Path(result['plan']).read_text())
    assert plan['template_contracts'][0]['observation_requirements'] == static

    mounted = {**static, 'sensor_mount': 'rigid_camera_carrier'}
    args['inputs']['observation_requirements']['C01-T01'] = mounted
    result = planner._plan_with_templates(args, tmp_path / 'mounted', {}, {}, None, None)
    plan = json.loads(Path(result['plan']).read_text())
    assert plan['template_contracts'][0]['observation_requirements'] == {
        **mounted, 'sensor_mount_contract': MOUNT_CONTRACT,
    }


def test_native_camera_mount_tracks_fixed_joint_chains_and_kinematic_mode(tmp_path):
    pytest.importorskip('ovphysx')
    from pxr import Usd, UsdGeom, UsdPhysics
    from a100sim.scenes.sessions import Sessions

    stage = Usd.Stage.CreateInMemory()
    UsdGeom.Xform.Define(stage, '/World')
    body = UsdGeom.Xform.Define(stage, '/World/Carrier').GetPrim()
    api = UsdPhysics.RigidBodyAPI.Apply(body)
    api.CreateRigidBodyEnabledAttr(True)
    camera = UsdGeom.Camera.Define(stage, '/World/Carrier/Camera')
    camera.AddTranslateOp().Set((0., 0., .1))
    measured = Sessions.camera_mount(stage, str(camera.GetPath()))
    assert measured['carrier_motion'] == 'dynamic'
    np.testing.assert_allclose(measured['T_body_camera_usd'], [
        [1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, .1], [0, 0, 0, 1]])
    api.CreateKinematicEnabledAttr(True)
    assert Sessions.camera_mount(stage, str(camera.GetPath()))['carrier_motion'] == 'kinematic_controlled'

    anchor = UsdGeom.Xform.Define(stage, '/World/Anchor').GetPrim()
    UsdPhysics.RigidBodyAPI.Apply(anchor).CreateRigidBodyEnabledAttr(True)
    world_joint = UsdPhysics.FixedJoint.Define(stage, '/World/WorldAnchor')
    world_joint.CreateBody1Rel().SetTargets(['/World/Anchor'])
    link = UsdPhysics.FixedJoint.Define(stage, '/World/FixedLink')
    link.CreateBody0Rel().SetTargets(['/World/Anchor'])
    link.CreateBody1Rel().SetTargets(['/World/Carrier'])
    assert Sessions.camera_mount(stage, str(camera.GetPath()))['carrier_motion'] == 'fixed'
    link.CreateJointEnabledAttr(False)
    assert Sessions.camera_mount(stage, str(camera.GetPath()))['carrier_motion'] == 'kinematic_controlled'
    # An articulated moving link retains mobility beside a fixed base.
    stage.RemovePrim('/World/FixedLink')
    hinge = UsdPhysics.RevoluteJoint.Define(stage, '/World/Hinge')
    hinge.CreateBody0Rel().SetTargets(['/World/Anchor'])
    hinge.CreateBody1Rel().SetTargets(['/World/Carrier'])
    api.CreateKinematicEnabledAttr(False)
    assert Sessions.camera_mount(stage, str(camera.GetPath()))['carrier_motion'] == 'dynamic'
    inspected = Sessions(tmp_path).scene_inspect(stage, {}, {}, tmp_path)
    row = next(row for row in inspected['prims'] if row['path'] == str(camera.GetPath()))
    assert row['sensor_mount']['carrier_motion'] == 'dynamic'


def test_sensor_plan_versions_preserve_new_mount_contract_without_changing_legacy(tmp_path):
    from pipelines.benchmark.design import planner

    args = {'objective': 'Produce RGB-D items', 'selections': [
        {'template_ids': ['C01-T01'], 'count': 1, 'reason': 'Use calibrated RGB-D observations'}],
        'inputs': {'observation_requirements': {'C01-T01': {'channels': ['rgb', 'rgbd_point_cloud']}}}}
    first = planner._plan_with_templates(args, tmp_path / 'new', {}, {}, None, None)
    first_plan = json.loads(Path(first['plan']).read_text())
    required = first_plan['template_contracts'][0]['observation_requirements']
    assert required['sensor_mount_contract'] == MOUNT_CONTRACT
    assert first_plan['inputs']['observation_requirements']['C01-T01'] == required

    active = {'plan': first['plan'], 'pending': False}
    revised = planner._plan_with_templates({}, tmp_path / 'revision', {}, {}, None, active)
    revised_plan = json.loads(Path(revised['plan']).read_text())
    assert revised_plan['template_contracts'][0]['observation_requirements'] == required

    legacy = deepcopy(first_plan)
    original = {'channels': ['rgb', 'rgbd_point_cloud']}
    legacy['inputs']['observation_requirements']['C01-T01'] = original
    legacy['template_contracts'][0]['observation_requirements'] = original
    legacy_path = tmp_path / 'legacy.json'
    legacy_path.write_text(json.dumps(legacy))
    retained = planner._plan_with_templates(
        {}, tmp_path / 'legacy-revision', {}, {}, None, {'plan': str(legacy_path), 'pending': False})
    retained_plan = json.loads(Path(retained['plan']).read_text())
    assert retained_plan['template_contracts'][0]['observation_requirements'] == original
