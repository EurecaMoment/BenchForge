"""Exercise contact, motion, and recovery using independent native processes."""

import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

pytest.importorskip("ovphysx")
pytest.importorskip("ovstage")

from a100sim.robotics import make_box
from pxr import Gf, Usd, UsdGeom, UsdPhysics


def make_gripper_stage(*, gap=0.0):
    stage = Usd.Stage.CreateInMemory()
    world = UsdGeom.Xform.Define(stage, "/World")
    stage.SetDefaultPrim(world.GetPrim())
    UsdGeom.SetStageMetersPerUnit(stage, 1.)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    physics = UsdPhysics.Scene.Define(stage, "/World/Physics")
    physics.CreateGravityDirectionAttr(Gf.Vec3f(0, 0, -1))
    physics.CreateGravityMagnitudeAttr(9.81)
    make_box(stage, "/World/Floor", [0, 0, -.025], [1, 1, .05], 0)
    make_box(stage, "/World/Object", [0., 0., .03], [.06, .06, .06], .08)
    gripper = make_box(stage, "/World/Gripper", [0., 0., .07 + gap], [.04, .04, .02], .05)
    UsdPhysics.RigidBodyAPI(gripper).CreateKinematicEnabledAttr(True)
    camera = UsdGeom.Camera.Define(stage, "/World/Camera")
    camera.AddTranslateOp().Set((0.0, 0.0, 1.0))
    return stage


def gripper_request(index, action, steps, *, prefix="/World"):
    return dict(
        controller=dict(
            kind="gripper", gripper_path=prefix + "/Gripper", object_path=prefix + "/Object",
            workspace_min_world_m=[-.4, -.4, .06], workspace_max_world_m=[.4, .4, .5],
        ),
        camera_path=prefix + "/Camera", step_index=index, expected_state_version=index,
        physics_steps=steps, action=action,
    )


def _action(stage_path: Path, tmp_path: Path, index: int, action: dict, steps: int, *, committed=True):
    previous = tmp_path / f"state-{index - 1}.json"
    output = tmp_path / f"scene-{index}.usdc"
    receipt = tmp_path / f"state-{index}.json"
    result = subprocess.run([
        sys.executable, "-B", "-c",
        "import json, sys; from pathlib import Path; from pxr import Usd; "
        "from tianshu.retained_gripper_control import step; "
        "source, past, req, output, receipt = sys.argv[1:]; "
        "stage = Usd.Stage.Open(source); old = Path(past); "
        "snapshot, observation = step(stage, json.loads(req), json.loads(old.read_text()) if old.exists() else None); "
        "assert snapshot.GetRootLayer().Export(output); Path(receipt).write_text(json.dumps(observation))",
        str(stage_path), str(previous), json.dumps(gripper_request(index, action, steps)), str(output), str(receipt),
    ], capture_output=True, text=True, check=False, timeout=30)
    if not committed:
        assert result.returncode
        assert not receipt.exists() and not output.exists()
        return result.stderr
    assert result.returncode == 0, result.stderr
    return output, json.loads(receipt.read_text())


def test_gripper_checkpoint_preserves_native_grasp_and_release(tmp_path):
    source = tmp_path / "accepted.usdc"
    assert make_gripper_stage().GetRootLayer().Export(str(source))
    stage, initial = _action(source, tmp_path, 0, {"action": "initialize"}, 0)
    assert initial["physics_tick"] == 0
    stage, grasp = _action(stage, tmp_path, 1, {"action": "grasp"}, 20)
    assert grasp["gripper"]["holding"]
    assert grasp["gripper"]["grasp_contact"]["other_prim_path"] == "/World/Object"
    assert grasp["gripper"]["constraint"]["break_force_n"] == 100.0
    assert Usd.Stage.Open(str(stage)).GetPrimAtPath("/BenchForgeGraspConstraint").IsA(UsdPhysics.FixedJoint)

    rejected = _action(stage, tmp_path, 2, {"action": "move", "target_position_world_m": [0., 0., .3]}, 2,
                       committed=False)
    assert "allowed speed" in rejected
    stage, lift = _action(stage, tmp_path, 2, {"action": "move", "target_position_world_m": [.12, 0., .22]}, 100)
    assert lift["gripper"]["constraint"] == grasp["gripper"]["constraint"]
    assert lift["physics_tick"] == 120
    assert all(row["holding"] for row in lift["gripper_samples"])
    trajectory = np.array([row["object_position_world_m"] for row in lift["gripper_samples"]])
    assert np.max(np.linalg.norm(np.diff(trajectory, axis=0), axis=1)) < .005
    assert trajectory[-1] == pytest.approx([.12, 0., .18], abs=.005)

    stage, release = _action(stage, tmp_path, 3, {"action": "release"}, 100)
    assert not release["gripper"]["holding"]
    assert release["gripper"]["constraint"] is None
    assert not Usd.Stage.Open(str(stage)).GetPrimAtPath("/BenchForgeGraspConstraint")
    assert release["gripper_samples"][-1]["object_position_world_m"][2] == pytest.approx(.03, abs=.004)
    assert any(row["object_linear_velocity_world_m_s"][2] < -.3 for row in release["gripper_samples"])
    assert any(row["other_prim_path"] == "/World/Floor/Visual" for row in release["contacts"]["/World/Object"])
    accepted = Usd.Stage.Open(str(source))
    original = UsdGeom.XformCache().GetLocalToWorldTransform(accepted.GetPrimAtPath("/World/Object"))
    assert original.ExtractTranslation()[2] == pytest.approx(.03)


def test_gripper_grasp_requires_contact(tmp_path):
    source = tmp_path / "accepted.usdc"
    assert make_gripper_stage(gap=.15).GetRootLayer().Export(str(source))
    stage, _ = _action(source, tmp_path, 0, {"action": "initialize"}, 0)
    _, rejected = _action(stage, tmp_path, 1, {"action": "grasp"}, 10)
    assert rejected["physics_tick"] == 10
    assert not rejected["gripper"]["holding"]
    assert rejected["gripper"]["grasp_contact"] is None


@pytest.mark.parametrize("operation", ["asset.import", "scene.edit", "physics.step", "physics.act"])
def test_retained_capture_opens_committed_usd_across_renderer_cache(tmp_path, operation):
    from tianshu.scene_executor import TransactionalSessions, publish

    session = "a" * 32
    sessions = TransactionalSessions(tmp_path / "sessions")
    home = sessions.root / session
    home.mkdir()
    stage = make_gripper_stage()
    pose = UsdGeom.Xformable(stage.GetPrimAtPath("/World/Gripper"))
    legacy = home / "stage.usdc"
    assert stage.GetRootLayer().Export(str(legacy))
    renderer = sessions.stage_context()
    assert renderer.open_stage(str(legacy))

    for index, height in enumerate((.21, .37)):
        job = tmp_path / "jobs" / str(index)
        job.mkdir(parents=True)
        pose.MakeMatrixXform().Set(Gf.Matrix4d(1).SetTranslate(Gf.Vec3d(0, 0, height)))
        result = {"session_id": session, "native_action_job_id": job.name}
        sessions.commit_operation(operation, home, stage, {}, False, job, result)
        # Recover after publication without replacing the committed file.
        publish(job)
        metadata = json.loads((home / "session.json").read_text())
        versioned = sessions.retained_stage_path(home, metadata)
        assert versioned != legacy
        assert renderer.open_stage(str(versioned))
        grip = renderer.get_stage().GetPrimAtPath("/World/Gripper")
        assert UsdGeom.XformCache().GetLocalToWorldTransform(grip).ExtractTranslation()[2] == pytest.approx(height)
        assert list(home.glob("interaction-stage-*.usdc")) == [versioned]

    replay = tmp_path / "jobs" / "replay"
    replay.mkdir()
    sessions.commit_operation("physics.act", home, stage, metadata.copy(), False, replay, result)
    assert json.loads((home / "session.json").read_text()) == metadata
    assert json.loads((replay / "fleet-result.json").read_text())["result"] == result


def test_retained_action_samples_imu_and_contact_at_committed_tick(tmp_path):
    from tianshu.worker import RetainedSessions

    authored = make_gripper_stage()
    carrier = '/World/Gripper'
    camera = carrier + '/DecisionCamera'
    UsdGeom.Camera.Define(authored, camera).AddTranslateOp().Set((0., 0., .03))
    source = tmp_path / 'native-sensor.usdc'
    assert authored.GetRootLayer().Export(str(source))
    stage = Usd.Stage.Open(str(source))
    sessions = RetainedSessions(tmp_path / 'sessions')
    metadata = {'physics_tick': 0, 'observation': None}
    initialize, advance = tmp_path / 'initialize', tmp_path / 'advance'
    initialize.mkdir()
    advance.mkdir()
    mount = {'camera_path': camera, 'imu_body': carrier}
    initial = sessions.physics_act(stage, metadata, {
        **gripper_request(0, {'action': 'initialize'}, 0), **mount,
    }, initialize)
    assert initial['physics_tick'] == 0 and 'imu' not in initial
    result = sessions.physics_act(stage, metadata, {
        **gripper_request(1, {'action': 'wait'}, 12), **mount,
    }, advance)
    assert result['physics_tick'] == metadata['physics_tick'] == 12
    assert result['state_version'] == metadata['retained_interaction']['state_version'] == 2
    assert result['imu_model'] == 'ideal_body_frame_specific_force'
    assert result['imu']['specific_force_body_m_s2'] == pytest.approx([0., 0., 9.81], abs=1e-4)
    assert result['imu']['angular_velocity_body_rad_s'] == pytest.approx([0., 0., 0.], abs=1e-5)
    assert any(row['other_prim_path'] == '/World/Object' for row in result['contacts'][carrier])
