import unittest

import numpy as np
from PIL import Image
from pxr import Gf, Usd, UsdGeom, UsdPhysics, UsdSkel

from capabilities.isaac_sim.native_geometry import exported_entities
from capabilities.isaac_sim.upload_access import validate_upload


def static_rig(path):
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.SetStageMetersPerUnit(stage, 1)
    UsdGeom.SetStageUpAxis(stage, 'Z')
    root = UsdGeom.Xform.Define(stage, '/World/body').GetPrim()
    stage.SetDefaultPrim(stage.GetPrimAtPath('/World'))
    UsdSkel.Root.Define(stage, '/World/body/Rig')
    skeleton = UsdSkel.Skeleton.Define(stage, '/World/body/Rig/Bones')
    root.CreateRelationship('benchforge:anatomy').SetTargets([skeleton.GetPath()])
    joints = {'Chest': ((0, 0, 1), .15), 'Chest/Head': ((0, 0, 1.24), .105),
              'Chest/Head/Nose': ((0, -.105, 1.24), .035)}
    for side, sign in (('Left', 1), ('Right', -1)):
        chain = 'Chest'
        for i, part in enumerate(('Shoulder', 'Elbow', 'Hand'), 1):
            chain += '/' + side + part
            joints[chain] = ((.15 * i * sign, 0, 1), .08)
    bind, rest, spheres = {}, [], {}
    for index, (chain, (position, radius)) in enumerate(joints.items()):
        name = chain.split('/')[-1]
        matrix = Gf.Matrix4d(1).SetTranslate(Gf.Vec3d(*position))
        bind[chain] = matrix
        parent = chain.rpartition('/')[0]
        rest.append(matrix * bind[parent].GetInverse() if parent else matrix)
        sphere = UsdGeom.Sphere.Define(stage, '/World/body/Rig/' + name)
        sphere.CreateRadiusAttr(radius)
        sphere.AddTransformOp().Set(matrix)
        UsdPhysics.CollisionAPI.Apply(sphere.GetPrim())
        binding = UsdSkel.BindingAPI.Apply(sphere.GetPrim())
        binding.CreateSkeletonRel().SetTargets([skeleton.GetPath()])
        binding.SetRigidJointInfluence(index, 1.)
        binding.CreateGeomBindTransformAttr(matrix)
        root.CreateRelationship('benchforge:body:' + name).SetTargets([sphere.GetPath()])
        spheres[str(sphere.GetPath())] = (position, radius)
    skeleton.CreateJointsAttr(list(joints))
    skeleton.CreateBindTransformsAttr(list(bind.values()))
    skeleton.CreateRestTransformsAttr(rest)
    target = UsdGeom.Sphere.Define(stage, '/World/ball')
    target.CreateRadiusAttr(.08)
    target.AddTranslateOp().Set(Gf.Vec3d(.75, 0, 1))
    UsdPhysics.CollisionAPI.Apply(target.GetPrim())
    spheres[str(target.GetPath())] = ((.75, 0, 1), .08)
    stage.GetRootLayer().Save()
    return spheres


def render(case, name, sign, spheres):
    pose = np.array([[sign, 0, 0, 0], [0, 0, 1, 0], [0, -sign, 0, 0], [0, -3*sign, 1, 1]])
    rows, cols = np.indices((128, 128))
    rays = np.stack([(cols - 64)/180, (64 - rows)/180, -np.ones_like(rows)], axis=-1) @ pose[:3, :3]
    a = (rays*rays).sum(axis=-1)
    depth = np.full(rows.shape, np.inf)
    instance = np.zeros(rows.shape, dtype=np.int32)
    labels = {}
    for index, (path, (position, radius)) in enumerate(spheres.items(), 1):
        labels[str(index)] = path
        delta = pose[3, :3] - position
        b = rays @ delta
        disc = b*b - a * (delta @ delta - radius*radius)
        z = (-b - np.sqrt(np.maximum(disc, 0))) / a
        visible = (disc > 0) & (z < depth)
        depth[visible] = z[visible]
        instance[visible] = index
    case.accepted_file(name + '_instance.npy', instance)
    image = case.root / 'capture' / (name + '.png')
    Image.fromarray((instance*20).astype(np.uint8)).convert('RGB').save(image)
    case.receipt['artifacts'].append(str(image))
    case.accepted_file(name + '.json', {
        'frame_id': name, 'image': image.name, 'instance_info': {'idToLabels': labels},
        'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': pose.tolist(),
                   'convention': 'USD camera -Z forward +Y up', 'pixel_center_offset_px': [0, 0],
                   'K': [[180, 0, 64], [0, 180, 64], [0, 0, 1]]}})
    return str(image)


class AnatomyTests(unittest.TestCase):
    def setUp(self):
        from test_fixed_template_programs import FixedTemplatePrograms
        case = self.case = FixedTemplatePrograms('test_accepted_geometry_replay')
        case.setUp()
        self.addCleanup(case.doCleanups)
        directory = case.root / 'capture'
        directory.mkdir(exist_ok=True)
        self.path = directory / 'native_geometry.usdc'
        spheres = static_rig(self.path)
        validate_upload(self.path)
        entities = exported_entities(self.path, {
            key: {'id': key, 'prim_path': '/World/' + key} for key in ('body', 'ball')})
        case.accepted_file('evidence.json', {'entities': entities})
        case.receipt['artifacts'].append(str(self.path))
        self.front = render(case, 'front', 1, spheres)
        self.back = render(case, 'back', -1, spheres)
        self.markers = {'A': [[91, 64], [37, 64]], 'B': [[37, 64], [91, 64]]}

    def hands(self):
        params = {'person': 'body', 'markers': self.markers}
        self.case.verify('C19-T02', params, {'choice_id': 'A'}, media=[self.front, self.back])

    def test_hand(self):
        self.hands()
        self.markers['A'][1] = [91, 64]
        with self.assertRaisesRegex(ValueError, 'same hand'):
            self.hands()

    def test_other_body(self):
        params = {'person': 'body', 'object': 'ball'}
        self.case.verify('C25-T02', params, {'label': 'left'}, media=[self.front])
        with self.assertRaisesRegex(ValueError, 'frontal'):
            self.case.verify('C25-T02', params, {'label': 'left'}, media=[self.back])

    def test_swapped_bindings(self):
        stage = Usd.Stage.Open(str(self.path))
        stage.GetPrimAtPath('/World/body').GetRelationship('benchforge:body:LeftHand').SetTargets(
            ['/World/body/Rig/RightHand'])
        stage.GetRootLayer().Save()
        with self.assertRaisesRegex(ValueError, 'rigidly weighted'):
            self.hands()
