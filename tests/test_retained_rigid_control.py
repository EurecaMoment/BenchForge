"""Exercise retained rigid actions against the installed native CPU PhysX runtime."""

import json

import pytest

pytest.importorskip("ovphysx")
pytest.importorskip("ovstage")

from a100sim.robotics import make_box
from pxr import Usd, UsdGeom, UsdPhysics
from tianshu.retained_rigid_control import DT, step


BODY = "/World/Controlled"
OBSTACLE = "/World/Passive"
CAMERA = "/World/Camera"
CONTROLLER = {
    "kind": "rigid_body", "body_path": BODY,
    "limits": {"max_force_n": 10, "max_linear_velocity_m_s": 4, "max_angular_velocity_rad_s": 8},
}


@pytest.fixture
def stage() -> Usd.Stage:
    scene = Usd.Stage.CreateInMemory()
    UsdGeom.Xform.Define(scene, "/World")
    UsdGeom.SetStageMetersPerUnit(scene, 1)
    UsdGeom.SetStageUpAxis(scene, UsdGeom.Tokens.z)
    UsdPhysics.Scene.Define(scene, "/World/Physics").CreateGravityMagnitudeAttr(0.0)
    make_box(scene, BODY, [0, 0, 0], [.1, .1, .1], 2)
    make_box(scene, OBSTACLE, [.4, 0, 0], [.1, .1, .1], 1)
    UsdGeom.Camera.Define(scene, CAMERA)
    return scene


def advance(
    stage: Usd.Stage, previous: dict | None, action: dict, steps: int = 0, **overrides,
) -> tuple[Usd.Stage, dict]:
    index = previous["state_version"] if previous else 0
    values = {
        "controller": CONTROLLER, "camera_path": CAMERA, "step_index": index,
        "expected_state_version": index, "physics_steps": steps, "action": action,
    }
    return step(stage, {**values, **overrides}, previous)


def body(observation: dict, path: str = BODY) -> dict:
    return next(row for row in observation["bodies"] if row["prim_path"] == path)


def test_force_and_velocity_continue_from_native_checkpoint(stage: Usd.Stage) -> None:
    _, checkpoint = advance(stage, None, {"action": "initialize"})
    assert checkpoint["state_version"] == 1
    assert checkpoint["body_samples"] == []
    assert {row["prim_path"] for row in checkpoint["bodies"]} == {BODY, OBSTACLE}

    _, forced = advance(stage, checkpoint, {"action": "apply_force", "force_world_n": [6, 0, 0]}, 24)
    assert forced["device"] == "cpu"
    assert forced["physics_tick"] == 24
    assert len(forced["body_samples"]) == 24
    assert forced["body_samples"][-1] == body(forced)
    assert body(forced)["linear_velocity_world_m_s"] == pytest.approx([6 / 2 * 24 * DT, 0, 0], abs=.002)

    # Reopen the original USD and pass the serialized checkpoint to exercise native restore.
    snapshot, coast = advance(stage, json.loads(json.dumps(forced)), {"action": "wait"}, 12)
    assert coast["physics_tick"] == 36
    assert body(coast)["linear_velocity_world_m_s"] == pytest.approx(
        body(forced)["linear_velocity_world_m_s"], abs=.002,
    )
    assert body(coast)["position_world_m"][0] > body(forced)["position_world_m"][0]
    transform = UsdGeom.XformCache().GetLocalToWorldTransform(snapshot.GetPrimAtPath(BODY))
    assert list(transform.ExtractTranslation()) == pytest.approx(body(coast)["position_world_m"])

    _, velocity = advance(snapshot, coast, {
        "action": "set_velocity", "linear_velocity_world_m_s": [0, 2, 0],
        "angular_velocity_world_rad_s": [0, 0, 2],
    }, 12)
    observed = body(velocity)
    assert observed["linear_velocity_world_m_s"] == pytest.approx([0, 2, 0], abs=.002)
    assert observed["angular_velocity_world_rad_s"] == pytest.approx([0, 0, 2], abs=.01)
    assert abs(observed["orientation_xyzw"][2]) > .04


def test_passive_body_collision_and_restore(stage: Usd.Stage) -> None:
    _, start = advance(stage, None, {"action": "initialize"})
    _, moving = advance(stage, start, {
        "action": "set_velocity", "linear_velocity_world_m_s": [2, 0, 0],
        "angular_velocity_world_rad_s": [0, 0, 0],
    }, 35)
    _, contact = advance(stage, moving, {"action": "wait"}, 3)
    assert any(row["other_prim_path"] == OBSTACLE for row in contact["contacts"][BODY])
    assert body(contact, OBSTACLE)["linear_velocity_world_m_s"][0] > .1
    _, coast = advance(stage, contact, {"action": "wait"}, 8)
    assert body(coast, OBSTACLE)["position_world_m"][0] > body(contact, OBSTACLE)["position_world_m"][0]


@pytest.mark.parametrize("action, message", [
    ({"action": "apply_force", "force_world_n": [8, 8, 0]}, "force_world_n"),
    ({"action": "apply_force", "force_world_n": [float("inf"), 0, 0]}, "force_world_n"),
    ({"action": "apply_force", "force_world_n": [True, 0, 0]}, "force_world_n"),
    ({"action": "set_velocity", "linear_velocity_world_m_s": [5, 0, 0],
      "angular_velocity_world_rad_s": [0, 0, 0]}, "linear_velocity"),
    ({"action": "set_velocity", "linear_velocity_world_m_s": [0, 0, 0],
      "angular_velocity_world_rad_s": [0, 0, 9]}, "angular_velocity"),
    ({"action": "wait", "force_world_n": [1, 0, 0]}, "Choose initialization"),
])
def test_rejects_invalid_actions(stage: Usd.Stage, action: dict, message: str) -> None:
    _, previous = advance(stage, None, {"action": "initialize"})
    with pytest.raises(ValueError, match=message):
        advance(stage, previous, action, 1)


def test_frozen_configuration_and_dynamic_body_requirement(stage: Usd.Stage) -> None:
    _, previous = advance(stage, None, {"action": "initialize"})
    with pytest.raises(ValueError, match="cannot change"):
        advance(stage, previous, {"action": "wait"}, 1, controller={**CONTROLLER, "body_path": OBSTACLE})
    with pytest.raises(ValueError, match="step conflict"):
        advance(stage, previous, {"action": "wait"}, 1, expected_state_version=0)
    UsdPhysics.RigidBodyAPI.Get(stage, BODY).CreateKinematicEnabledAttr(True)
    with pytest.raises(ValueError, match="independently simulated"):
        advance(stage, None, {"action": "initialize"})
