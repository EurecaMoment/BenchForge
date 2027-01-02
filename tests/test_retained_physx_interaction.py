import json
import math
from uuid import uuid4

import pytest

pytest.importorskip('ovphysx')
pytest.importorskip('ovstage')

from a100sim.service_queue import persist
from capabilities.dataset_authoring.physx_episode_worker import box, material, scene, sliding_panel
from pxr import Usd, UsdGeom, UsdPhysics
from tianshu.scene_executor import execute, publish


@pytest.mark.parametrize('joint_unit', ['m', 'rad'])
def test_imported_joint_control_checkpoints_and_recovers(tmp_path, joint_unit):
    stage = scene()
    surface = material(stage)
    box(stage, surface, '/World/Floor', [0, 0, -.04], [2, 2, .08])
    sliding_panel(stage, surface, [.1, 0, .3], [.3, .2, .1])
    if joint_unit == 'rad':
        hinge = UsdPhysics.RevoluteJoint.Define(stage, '/World/Slide')
        hinge.GetUpperLimitAttr().Set(math.degrees(.34))
        drive = UsdPhysics.DriveAPI.Apply(hinge.GetPrim(), 'angular')
        drive.CreateStiffnessAttr(12.)
        drive.CreateDampingAttr(.4)
        drive.CreateMaxForceAttr(100.)
    UsdGeom.Camera.Define(stage, '/World/Camera')
    source = tmp_path / 'accepted-fixture.usdc'
    assert stage.GetRootLayer().Export(str(source))

    def run(**request):
        job = tmp_path / 'jobs' / uuid4().hex
        job.mkdir(parents=True)
        persist(job / 'request.json', request)
        execute(job)
        return json.loads((job / 'fleet-result.json').read_text()), job

    receipt, _ = run(operation='asset.import', source_path=str(source), preserve_articulation=True)
    assert receipt['result']['articulation_roots'] == ['/World/Scene/FixedBase']
    assert receipt['state'] == 'succeeded'
    session_id = receipt['result']['session_id']
    controller = dict(operation='physics.act', session_id=session_id,
                      articulation_path='/World/Scene/FixedBase', joint_path='/World/Scene/Slide',
                      camera_path='/World/Scene/Camera')

    def act(index, action, steps):
        # Extension arguments use protobuf Struct, which represents JSON integers as doubles.
        return run(**controller, step_index=float(index), expected_state_version=float(index), action=action,
                   physics_steps=float(steps))

    first, _ = act(0, {'action': 'initialize'}, 0)
    assert first['result']['joint']['position'] == pytest.approx(0)
    assert first['result']['joint']['unit'] == joint_unit
    assert first['result']['joint']['limits'] == pytest.approx([0., .34])
    driven, driven_job = act(1, {'action': 'joint_target', 'target': .26}, 32)
    assert driven['state'] == 'succeeded'
    assert driven['result']['joint']['position'] > .12
    assert driven['result']['physics_tick'] == 32
    # Recovery after commit republishes the existing result without running a step.
    (driven_job / 'fleet-result.json').unlink()
    publish(driven_job)
    assert json.loads((driven_job / 'fleet-result.json').read_text()) == driven
    duplicate, _ = act(1, {'action': 'joint_target', 'target': .26}, 32)
    assert duplicate == driven
    conflict, _ = act(1, {'action': 'joint_target', 'target': .08}, 32)
    assert conflict['state'] == 'failed'
    assert 'step conflict' in conflict['error']
    outside, _ = act(2, {'action': 'joint_target', 'target': .8}, 32)
    assert outside['state'] == 'failed'
    assert 'physical joint limits' in outside['error']
    settled, _ = act(2, {'action': 'wait'}, 48)
    assert settled['state'] == 'succeeded'
    assert settled['result']['joint']['position'] == pytest.approx(.26, abs=.0005)
    assert settled['result']['state_version'] == 3
    assert settled['result']['physics_tick'] == 80
    duplicate, _ = act(1, {'action': 'joint_target', 'target': .26}, 32)
    assert duplicate == driven
    frozen = Usd.Stage.Open(str(tmp_path / 'sessions' / session_id / 'stage.usdc'))
    panel = frozen.GetPrimAtPath('/World/Scene/Door')
    panel_pose = UsdGeom.XformCache().GetLocalToWorldTransform(panel)
    if joint_unit == 'm':
        assert panel_pose.ExtractTranslation()[0] == pytest.approx(.36, abs=.0005)
    else:
        assert abs(panel_pose.ExtractRotation().GetAngle()) == pytest.approx(math.degrees(.26), abs=.1)
    untouched = Usd.Stage.Open(str(source))
    assert UsdGeom.XformCache().GetLocalToWorldTransform(untouched.GetPrimAtPath('/World/Door')).ExtractTranslation()[0] == pytest.approx(.1)
    capture, _ = run(operation='scene.capture', session_id=session_id, cameras=['/World/Scene/Camera'],
                     expected_state_version=2.0)
    assert capture['state'] == 'failed'
    assert 'committed interaction state' in capture['error']
    bypass, _ = run(operation='physics.step', session_id=session_id, steps=1)
    assert bypass['state'] == 'failed'
    assert 'interaction controller' in bypass['error']
