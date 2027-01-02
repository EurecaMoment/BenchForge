import unittest

import numpy as np
from PIL import Image
from pxr import Gf, Usd, UsdGeom, UsdPhysics

from capabilities.isaac_sim.native_geometry import exported_entities
from capabilities.isaac_sim.upload_access import validate_upload


class PressTests(unittest.TestCase):
    def setUp(self):
        from test_fixed_template_programs import FixedTemplatePrograms
        self.case = FixedTemplatePrograms('test_accepted_geometry_replay')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        directory = self.case.root / 'capture'
        directory.mkdir(exist_ok=True)
        self.path = directory / 'native_geometry.usdc'
        stage = Usd.Stage.CreateNew(str(self.path))
        UsdGeom.SetStageMetersPerUnit(stage, 1)
        UsdGeom.SetStageUpAxis(stage, 'Z')
        root = UsdGeom.Xform.Define(stage, '/World/panel').GetPrim()
        stage.SetDefaultPrim(stage.GetPrimAtPath('/World'))
        rgb = np.zeros((64, 64, 3), dtype=np.uint8)
        self.instance = np.zeros((64, 64), dtype=np.int32)
        labels = {}
        rows, cols = np.indices(self.instance.shape)
        for index, (name, x, color) in enumerate([('red', -.1, (1, 0, 0)), ('blue', .1, (0, 0, 1))], 1):
            cube = UsdGeom.Cube.Define(stage, '/World/panel/' + name)
            cube.CreateSizeAttr(.08)
            cube.CreateDisplayColorAttr([color])
            cube.AddTranslateOp().Set(Gf.Vec3d(x, 0, .05))
            UsdPhysics.RigidBodyAPI.Apply(cube.GetPrim())
            UsdPhysics.CollisionAPI.Apply(cube.GetPrim())
            joint = UsdPhysics.PrismaticJoint.Define(stage, '/World/panel/slide_' + name)
            joint.CreateAxisAttr('Z')
            joint.CreateBody1Rel().SetTargets([cube.GetPath()])
            joint.CreateLocalPos0Attr(Gf.Vec3f(x, 0, .05))
            joint.CreateLowerLimitAttr(-.02)
            joint.CreateUpperLimitAttr(0)
            root.CreateRelationship('benchforge:press:' + name).SetTargets([joint.GetPath()])
            labels[str(index)] = str(cube.GetPath())
            inside = (abs(cols - (32 + 100*x)) < 4) & (abs(rows - 32) < 4)
            self.instance[inside] = index
            rgb[inside] = np.array(color)*255
        stage.GetRootLayer().Save()
        validate_upload(self.path)
        entities = exported_entities(self.path, {'panel': {'id': 'panel', 'prim_path': '/World/panel'}})
        self.case.accepted_file('evidence.json', {'entities': entities})
        self.image = directory / 'panel.png'
        Image.fromarray(rgb).save(self.image)
        self.case.receipt['artifacts'].extend([str(self.path), str(self.image)])
        pose = np.eye(4)
        pose[3, 2] = 1.09
        self.case.accepted_file('panel.json', {
            'frame_id': 'panel', 'image': self.image.name, 'depth_kind': 'optical_axis_z_m',
            'camera': {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': pose.tolist(),
                       'convention': 'USD camera -Z forward +Y up', 'pixel_center_offset_px': [.5, .5],
                       'K': [[100, 0, 32.5], [0, 100, 32.5], [0, 0, 1]]},
            'instance_info': {'idToLabels': labels}})
        self.case.accepted_file('panel_depth.npy', (self.instance > 0).astype(float))
        self.case.accepted_file('panel_valid.npy', self.instance > 0)
        self.case.accepted_file('panel_instance.npy', self.instance)
        self.red = {'control': 'red', 'travel_m': .01, 'reach_m': 1.1}
        self.blue = dict(self.red, control='blue')

    def choose(self, **changes):
        params = {'goal': dict(self.red, object='panel', **changes),
                  'points': {'left': [22, 33], 'right': [42, 32]}}
        self.case.verify('C30-T02', params, {'choice_id': 'left'}, media=[str(self.image)])

    def test_choice(self):
        self.choose()
        for bad in ({'travel_m': .05}, {'reach_m': 1}, {'control': 'green'}):
            with self.assertRaises(ValueError):
                self.choose(**bad)

    def test_pair(self):
        params = {'object': 'panel', 'goalA': self.red, 'goalB': self.blue}
        answer = {'points': {'A': [22, 32], 'B': [42, 32]}}
        self.case.verify('C30-T03', params, answer, media=[str(self.image)])

    def test_fake_joint(self):
        stage = Usd.Stage.Open(str(self.path))
        root = stage.GetPrimAtPath('/World/panel')
        root.GetRelationship('benchforge:press:red').SetTargets(['/World/panel/red'])
        stage.GetRootLayer().Save()
        with self.assertRaisesRegex(ValueError, 'prismatic'):
            self.choose()

    def test_occluded_contact(self):
        self.instance[32, 21] = 2
        np.save(self.path.parent / 'panel_instance.npy', self.instance)
        with self.assertRaisesRegex(ValueError, 'visible'):
            self.choose()

    def test_incorrect_depth(self):
        depth = (self.instance > 0).astype(float)
        depth[32, 22] = .7
        np.save(self.path.parent / 'panel_depth.npy', depth)
        with self.assertRaisesRegex(ValueError, 'visible'):
            self.choose()

    def test_blocked_stroke(self):
        stage = Usd.Stage.Open(str(self.path))
        block = UsdGeom.Cube.Define(stage, '/World/obstacle')
        block.CreateSizeAttr(.01)
        block.AddTranslateOp().Set(Gf.Vec3d(-.1, 0, 0))
        UsdPhysics.CollisionAPI.Apply(block.GetPrim())
        stage.GetRootLayer().Save()
        with self.assertRaisesRegex(ValueError, 'obstacle'):
            self.choose()
