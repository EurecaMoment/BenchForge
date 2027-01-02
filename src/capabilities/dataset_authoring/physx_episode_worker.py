"""Isolated CPU PhysX benchmark worlds with native control and measured outcomes."""
import json
import math
import sys

import numpy as np
from a100sim.robotics import make_box
from ovphysx import TensorType
from pxr import Gf, Usd, UsdGeom, UsdPhysics, UsdShade
from tianshu.physics import ScenePhysics


DT = 1 / 240
ROOT = '/World'
OBJECT = ROOT + '/Object'
FINGERS = (ROOT + '/LeftFinger', ROOT + '/RightFinger')
DOOR = ROOT + '/Door'


def material(stage):
    surface = UsdShade.Material.Define(stage, ROOT + '/ContactMaterial')
    physical = UsdPhysics.MaterialAPI.Apply(surface.GetPrim())
    physical.CreateStaticFrictionAttr(1.5)
    physical.CreateDynamicFrictionAttr(1.3)
    physical.CreateRestitutionAttr(0)
    return surface


def box(stage, surface, path, location, size, mass=0, *, kinematic=False):
    body = make_box(stage, path, location, size, mass)
    collider = stage.GetPrimAtPath(path + '/Visual')
    UsdShade.MaterialBindingAPI.Apply(collider).Bind(surface, materialPurpose='physics')
    if kinematic:
        UsdPhysics.RigidBodyAPI(body).CreateKinematicEnabledAttr(True)
    return body


def scene():
    stage = Usd.Stage.CreateInMemory()
    world = UsdGeom.Xform.Define(stage, ROOT)
    stage.SetDefaultPrim(world.GetPrim())
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    physics = UsdPhysics.Scene.Define(stage, ROOT + '/Physics')
    physics.CreateGravityDirectionAttr(Gf.Vec3f(0, 0, -1))
    physics.CreateGravityMagnitudeAttr(9.81)
    return stage


def sliding_panel(stage, surface, origin, size, *, hinged=False):
    box(stage, surface, DOOR, origin, size, mass=.35)
    kind = UsdPhysics.RevoluteJoint if hinged else UsdPhysics.PrismaticJoint
    slide = kind.Define(stage, ROOT + '/Slide')
    anchor = [origin[0], origin[1], origin[2] + .5]
    box(stage, surface, ROOT + '/Anchor', anchor, [.02, .02, .02], mass=.2)
    fixed = UsdPhysics.FixedJoint.Define(stage, ROOT + '/FixedBase')
    fixed.CreateBody1Rel().SetTargets([ROOT + '/Anchor'])
    fixed.CreateLocalPos0Attr(Gf.Vec3f(*anchor))
    UsdPhysics.ArticulationRootAPI.Apply(fixed.GetPrim())
    slide.CreateBody0Rel().SetTargets([ROOT + '/Anchor'])
    slide.CreateBody1Rel().SetTargets([DOOR])
    offset = -.5 * size[0] if hinged else 0
    slide.CreateLocalPos0Attr(Gf.Vec3f(offset, 0, -.5))
    slide.CreateLocalPos1Attr(Gf.Vec3f(offset, 0, 0))
    slide.CreateAxisAttr('Z' if hinged else 'X')
    slide.CreateLowerLimitAttr(0)
    slide.CreateUpperLimitAttr(75 if hinged else .34)
    drive = UsdPhysics.DriveAPI.Apply(slide.GetPrim(), 'angular' if hinged else 'linear')
    drive.CreateStiffnessAttr(3500)
    drive.CreateDampingAttr(130)
    drive.CreateMaxForceAttr(180)
    return slide


class ManipulationWorld:
    def __init__(self, template_id):
        self.variant = template_id
        self.safe = True
        template_id = template_id.split('-')[0] + '-T01'
        self.template_id = template_id
        self.target = np.array([.45, 0])
        self.center = np.array([0., 0., .04])
        if self.variant == 'C83-T02':
            self.center = np.array([.45, 0., .24])
            self.target = np.zeros(2)
        self.half_gap = .085
        self.door_origin = np.array([.45, 0., .16])
        self.trace = []
        stage = scene()
        surface = material(stage)
        box(stage, surface, ROOT + '/Floor', [0, 0, -.04], [2, 2, .08])
        if self.variant == 'C81-T02':
            self.anchor = np.array([.62, 0., .05])
            box(stage, surface, ROOT + '/Post', self.anchor.tolist(), [.05, .05, .1])
            self.target = self.anchor[:2] - [.17, 0]
        if template_id != 'C82-T01':
            start_x = .45 if self.variant == 'C83-T02' else 0
            box(stage, surface, OBJECT, [start_x, 0, .0305], [.06, .06, .06], mass=.08)
            for sign, path in zip((-1, 1), FINGERS):
                position = self.center + [sign * self.half_gap, 0, 0]
                box(stage, surface, path, position, [.022, .075, .065], mass=.05, kinematic=True)
        if template_id in ('C82-T01', 'C83-T01'):
            hinged = self.variant == 'C82-T02'
            sliding_panel(stage, surface, self.door_origin.tolist(), [.23, .025 if hinged else .23, .025],
                          hinged=hinged)
        if template_id == 'C83-T01':
            for index, offset in enumerate((-.115, .115)):
                box(stage, surface, f'{ROOT}/Side{index}', [.45 + offset, 0, .073], [.01, .24, .146])
                box(stage, surface, f'{ROOT}/End{index}', [.45, offset, .073], [.22, .01, .146])
        self.stage = stage
        self.attached = False
        self.start_sim()
        if self.variant == 'C82-T02':
            self.drive(1.)
        if self.variant == 'C83-T01':
            self.drive(.32)
        self.physics.step(72, DT)

    def start_sim(self):
        self.physics = ScenePhysics(self.stage, contact_paths=() if self.template_id == 'C82-T01' else [OBJECT])
        try:
            self.fingers = (self.bind(list(FINGERS), TensorType.RIGID_BODY_POSE)
                            if self.template_id != 'C82-T01' else None)
            if self.fingers:
                self.workpiece, _ = self.bind([OBJECT], TensorType.RIGID_BODY_POSE)
            if self.template_id in ('C82-T01', 'C83-T01'):
                self.joint = self.physics.sim.create_tensor_binding(
                    pattern='/World/FixedBase', tensor_type=TensorType.ARTICULATION_DOF_POSITION_TARGET,
                    raise_if_empty=True)
                self.joint_value = np.zeros(self.joint.shape, dtype=np.float32)
                if self.joint_value.size != 1:
                    raise ValueError('Expected exactly one appliance joint')
        except BaseException:
            self.physics.close()
            raise

    def latch(self, enabled):
        if enabled == self.attached:
            return
        if enabled:
            hits = {row['other_prim_path'] for row in self.physics.read_contacts().get(OBJECT, [])}
            if not hits.intersection(FINGERS):
                return
        paths = (OBJECT, *FINGERS, DOOR) if self.template_id == 'C83-T01' else (OBJECT, *FINGERS)
        poses = {path: self.physics.create_rigid_body_view(path).get_transforms().numpy()[0].copy()
                 for path in paths}
        joint_target = float(self.joint_value.flat[0]) if self.template_id == 'C83-T01' else None
        self.physics.close()
        for path, pose in poses.items():
            xform = UsdGeom.Xformable(self.stage.GetPrimAtPath(path))
            xform.ClearXformOpOrder()
            xform.AddTranslateOp().Set(Gf.Vec3d(*map(float, pose[:3])))
            xform.AddOrientOp().Set(Gf.Quatf(float(pose[6]), Gf.Vec3f(*map(float, pose[3:6]))))
        name = ROOT + '/Grasp'
        if enabled:
            joint = UsdPhysics.FixedJoint.Define(self.stage, name)
            joint.CreateBody0Rel().SetTargets([FINGERS[0]])
            joint.CreateBody1Rel().SetTargets([OBJECT])
            joint.CreateLocalPos0Attr(Gf.Vec3f(*map(float, poses[OBJECT][:3] - poses[FINGERS[0]][:3])))
            q = poses[OBJECT][3:]
            joint.CreateLocalRot0Attr(Gf.Quatf(float(q[3]), Gf.Vec3f(*map(float, q[:3]))))
            joint.CreateBreakForceAttr(100.0)
            joint.CreateBreakTorqueAttr(100.0)
        else:
            self.stage.RemovePrim(name)
        self.attached = enabled
        self.start_sim()
        if joint_target is not None:
            self.drive(joint_target)

    def close(self):
        self.physics.close()

    def bind(self, paths, tensor):
        binding = self.physics.sim.create_tensor_binding(prim_paths=paths, tensor_type=tensor, raise_if_empty=True)
        buffer = np.zeros(binding.shape, dtype=np.float32)
        binding.read(buffer)
        return binding, buffer

    def read_body(self, name):
        view = self.physics.create_rigid_body_view(name)
        return view.get_transforms().numpy()[0, :3].astype(float)

    def observe(self):
        result = {}
        if self.fingers:
            result['object_position_world_m'] = self.read_body(OBJECT).tolist()
            result['gripper_center_world_m'] = self.center.tolist()
            result['gripper_opening_m'] = 2 * self.half_gap - .022
        if self.variant == 'C82-T02':
            x, y, _ = self.read_body(DOOR) - self.door_origin
            result['angle_rad'] = math.atan2(y, x + .115)
        elif self.template_id in ('C82-T01', 'C83-T01'):
            result['joint_position_m'] = float(self.read_body(DOOR)[0] - self.door_origin[0])
        return result

    def public_observation(self):
        # Projection of the native body geometry from a fixed side camera.
        # Ground-truth pose and goal predicates stay on the evaluation side.
        from PIL import Image, ImageDraw
        from io import BytesIO
        import base64

        image = Image.new('RGB', (400, 240), '#f1f3f6')
        draw = ImageDraw.Draw(image)
        draw.line((0, 200, 400, 200), fill='#374151', width=2)

        def rectangle(position, width, height, fill):
            x, _, z = position
            draw.rectangle((int(75 + 360 * (x-width/2)), int(200 - 360 * (z+height/2)),
                            int(75 + 360 * (x+width/2)), int(200 - 360 * (z-height/2))), fill=fill)

        if self.fingers:
            rectangle(self.read_body(OBJECT), .06, .06, '#df8640')
            for path in FINGERS:
                rectangle(self.read_body(path), .022, .065, '#4c6478')
            if self.variant == 'C81-T02':
                rectangle(self.anchor, .05, .1, '#4a6695')
            else:
                x = self.target[0]
                draw.line((int(75 + 360 * (x-.055)), 198, int(75 + 360 * (x+.055)), 198), fill='#16a34a', width=3)
        if self.template_id == 'C83-T01':
            for x in (.335, .565):
                rectangle((x, 0, .073), .01, .146, '#64748b')
        if self.variant == 'C82-T02':
            angle = self.observe()['angle_rad']
            draw.line((120, 160, 120 + 140 * math.cos(angle), 160 - 140 * math.sin(angle)), fill='#4a6695', width=12)
            draw.ellipse((112, 152, 128, 168), fill='#344052')
        elif self.template_id in ('C82-T01', 'C83-T01'):
            rectangle(self.read_body(DOOR), .23, .025, '#4a6695')
        stream = BytesIO()
        image.save(stream, format='PNG')
        return {'image_png_base64': base64.b64encode(stream.getvalue()).decode('ascii'),
                **({'gripper': self.center.tolist(), 'opening_m': 2 * self.half_gap - .022} if self.fingers else {})}

    def move_gripper(self, new_center, new_gap):
        if not self.fingers:
            raise ValueError('This scene controls the drawer joint')
        binding, buffer = self.fingers
        before = self.center.copy()
        gap = self.half_gap
        steps = max(12, math.ceil(max(np.linalg.norm(new_center - before), abs(new_gap - gap)) / .0015))
        for fraction in np.linspace(0, 1, steps + 1)[1:]:
            center = before + fraction * (new_center - before)
            half_gap = gap + fraction * (new_gap - gap)
            for index, path in enumerate(binding.prim_paths):
                sign = -1 if path == FINGERS[0] else 1
                buffer[index, :3] = center + [sign * half_gap, 0, 0]
            binding.write(buffer)
            self.workpiece.wake_up()
            self.physics.step(1, DT)
        self.center, self.half_gap = new_center, new_gap
        self.physics.step(24, DT)

    def hold(self):
        if self.variant == 'C82-T02':
            self.max_angle = 0.
            for _ in range(120):
                self.physics.step(1, DT)
                self.max_angle = max(self.max_angle, abs(self.observe()['angle_rad']))
            return
        if self.variant != 'C82-T03':
            self.physics.step(120, DT)
            return
        for _ in range(120):
            self.physics.step(1, DT)
            self.safe &= bool(self.read_body(DOOR)[0] - self.door_origin[0] < .27)

    def drive(self, target):
        upper = 1.2 if self.variant == 'C82-T02' else .32
        if not hasattr(self, 'joint') or type(target) not in (int, float) or not 0 <= target <= upper:
            raise ValueError('Joint target lies outside the public control range')
        self.joint_value.fill(target)
        self.joint.write(self.joint_value)
        self.hold()

    def apply(self, action):
        name = action['action']
        if name == 'move' and set(action) == {'action', 'offset_m'}:
            offset = np.asarray(action['offset_m'], dtype=float)
            if offset.shape != (3,) or not np.isfinite(offset).all() or np.linalg.norm(offset) > .24:
                raise ValueError('A move must be a finite translation of at most 0.24 m')
            target = self.center + offset
            if not (-.12 <= target[0] <= .7 and abs(target[1]) <= .25 and .036 <= target[2] <= .45):
                raise ValueError('Gripper target is outside its public control bounds')
            self.move_gripper(target, self.half_gap)
        elif name == 'close' and set(action) == {'action'}:
            self.move_gripper(self.center, .036)
            self.latch(True)
        elif name == 'open' and set(action) == {'action'}:
            self.latch(False)
            self.move_gripper(self.center, .085)
        elif name == 'joint':
            field = 'angle_rad' if self.variant == 'C82-T02' else 'position_m'
            if set(action) != {'action', field}:
                raise ValueError('Use the declared joint control units')
            self.drive(action[field])
        elif name == 'wait' and set(action) == {'action'}:
            self.hold()
        else:
            raise ValueError('Unknown action for the native episode')

    def placed(self, state):
        position = np.asarray(state['object_position_world_m'])
        return np.linalg.norm(position[:2] - self.target) <= .055 and .018 < position[2] < .055

    def run(self, parameters, actions):
        if self.variant == 'C82-T02':
            threshold = parameters['threshold']
            if type(threshold) not in (float, int) or not .01 <= threshold <= .2:
                raise ValueError('Require a residual angle threshold in [0.01, 0.2] radians')
            if self.observe()['angle_rad'] < .8:
                raise ValueError('The initial door must be open')
        elif self.template_id == 'C82-T01':
            threshold = .18 if self.variant == 'C82-T03' else parameters['threshold']
            if type(threshold) not in (float, int) or not .05 <= threshold <= .30:
                raise ValueError('Drawer threshold must be within the native opening range')
        budget = parameters['budget']
        if type(budget) is not int or not 1 <= budget <= 32 or not 1 <= len(actions) <= budget:
            raise ValueError('The run must be within the declared native control budget')
        insertion = False
        lifted = False
        door_after_insertion = False
        opened = False
        for action in actions:
            before = self.observe()
            self.apply(action)
            if self.variant == 'C81-T03' and len(self.trace) == 1:
                self.target[0] = .35
            after = self.observe()
            if self.variant == 'C83-T02':
                if action['action'] == 'joint' and after['joint_position_m'] > .25:
                    opened = True
                if after['object_position_world_m'][2] > .11 and not opened:
                    self.safe = False
            if self.variant == 'C83-T03':
                if action['action'] == 'joint':
                    opened |= after['joint_position_m'] > .25
                    if after['joint_position_m'] < before['joint_position_m'] - .01:
                        self.safe &= insertion and self.center[2] > .21
                if self.placed(after) and not opened:
                    self.safe = False
            if self.template_id != 'C82-T01':
                lifted |= (after['gripper_opening_m'] < .07
                           and after['object_position_world_m'][2] > .11)
                if self.template_id == 'C83-T01':
                    if insertion and action['action'] == 'joint' and after['joint_position_m'] <= .02:
                        door_after_insertion = True
                    insertion |= (lifted and self.placed(after) and after['gripper_opening_m'] > .1
                                  and after['joint_position_m'] > .25)
            self.trace.append({'observation': before, 'action': action, 'response': after,
                               'public_response': self.public_observation()})
        first = self.observe()
        self.hold()
        final = self.observe()
        if self.variant == 'C82-T02':
            success = max(abs(first['angle_rad']), self.max_angle) <= threshold
        elif self.template_id == 'C82-T01':
            success = min(first['joint_position_m'], final['joint_position_m']) >= threshold
        else:
            success = (lifted and self.placed(first) and self.placed(final) and final['gripper_opening_m'] > .1
                       and math.dist(first['object_position_world_m'], final['object_position_world_m']) < .005)
            if self.variant == 'C83-T02':
                success = success and opened
            if self.template_id == 'C83-T01':
                success = success and insertion and door_after_insertion and final['joint_position_m'] <= .02
        success = success and self.safe
        return {'success': bool(success), 'done': bool(success) or len(actions) == budget, 'steps': len(actions),
                'trajectory': self.trace, 'final_observation': final, 'backend': 'ovphysx_cpu'}



def drop_world(parameters):
    initial, intervention, physical = (parameters[key] for key in ('initial_scene', 'intervention', 'physics'))
    if intervention != 'release' or physical.get('model') != 'ovphysx_cpu':
        raise ValueError('This case uses native rigid-body release above a horizontal floor')
    height, horizon = initial['center_height_m'], parameters['horizon']
    if not .08 <= height <= 5 or not DT <= horizon <= 3:
        raise ValueError('Use an elevated rigid cube and one to 720 native ticks')
    ticks = int(round(horizon / DT))
    if not math.isclose(ticks * DT, horizon, abs_tol=1e-8):
        raise ValueError('The observation horizon must be an integer multiple of the native physics tick')
    size = .06
    stage = scene()
    surface = material(stage)
    box(stage, surface, ROOT + '/Floor', [0, 0, -.04], [2, 2, .08])
    box(stage, surface, OBJECT, [0, 0, height], [size] * 3, mass=.08)
    physics = ScenePhysics(stage)
    try:
        physics.step(ticks, DT)
        z = float(physics.create_rigid_body_view(OBJECT).get_transforms().numpy()[0, 2])
    finally:
        physics.close()
    threshold = size / 2
    if abs(z - threshold - .004) < .001:
        raise ValueError('The sampled body height is too close to the landing boundary')
    return {'center_height_m': z, 'landed': z < threshold + .004, 'ticks': ticks}

def main():
    request = json.load(sys.stdin)
    if request['template_id'] in ('C47-T02', 'C47-T03'):
        from capabilities.dataset_authoring.stock_support_removal import run_worker

        result = run_worker(request['template_id'], request['parameters'], sys.modules[__name__])
    elif request['template_id'] == 'C47-T01':
        result = drop_world(request['parameters'])
    else:
        from capabilities.task_catalog.interactive_programs import NATIVE_EPISODES

        if request['template_id'] not in NATIVE_EPISODES:
            raise ValueError('Unknown native interaction fixture')
        world = ManipulationWorld(request['template_id'])
        try:
            if request.get('initial_only'):
                result = world.public_observation()
            else:
                result = world.run(request['parameters'], request['actions'])
        finally:
            world.close()
    print('BENCHFORGE_RESULT ' + json.dumps(result, allow_nan=False), flush=True)


if __name__ == '__main__':
    main()
