"""Require actual collision surfaces for mesh support certification."""
import copy
from pathlib import Path
import tempfile
import unittest

import numpy as np
from pxr import Gf, Usd, UsdGeom, UsdPhysics

from capabilities.isaac_sim.native_geometry import measure_support_surfaces, measure_mount_surfaces
from capabilities.scene_authoring.validation.support_relations import native_support


class NativeMeshSupportTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

    def scene(self, *, hole=False, hover=0., overhang=False):
        stage = Usd.Stage.CreateInMemory()
        UsdGeom.SetStageMetersPerUnit(stage, 1.)
        root = UsdGeom.Xform.Define(stage, '/World/Objects/table')
        points, faces = [], []
        rectangles = [(-1,-1,1,1)] if not hole else [(-1,-1,-.3,1),(.3,-1,1,1),(-.3,-1,.3,-.3),(-.3,.3,.3,1)]
        for x0, y0, x1, y1 in rectangles:
            offset = len(points)
            points.extend([[x0,y0,-.1],[x1,y0,-.1],[x1,y1,-.1],[x0,y1,-.1],
                           [x0,y0,0],[x1,y0,0],[x1,y1,0],[x0,y1,0]])
            faces.extend(np.array([[0,2,1],[0,3,2],[4,5,6],[4,6,7],[0,1,5],[0,5,4],
                                   [1,2,6],[1,6,5],[2,3,7],[2,7,6],[3,0,4],[3,4,7]]) + offset)
        mesh = UsdGeom.Mesh.Define(stage, root.GetPath().AppendChild('Geometry'))
        mesh.CreatePointsAttr(points)
        mesh.CreateFaceVertexCountsAttr([3]*len(faces))
        mesh.CreateFaceVertexIndicesAttr(np.asarray(faces).ravel().tolist())
        UsdPhysics.CollisionAPI.Apply(mesh.GetPrim()).CreateCollisionEnabledAttr(True)
        UsdPhysics.MeshCollisionAPI.Apply(mesh.GetPrim()).CreateApproximationAttr('none')
        child = UsdGeom.Xform.Define(stage, '/World/Objects/prop')
        child.AddTranslateOp().Set(Gf.Vec3d(0, .96 if overhang else 0, .05+hover))
        cube = UsdGeom.Cube.Define(stage, child.GetPath().AppendChild('Geometry'))
        cube.CreateSizeAttr(.1)
        UsdPhysics.CollisionAPI.Apply(cube.GetPrim()).CreateCollisionEnabledAttr(True)
        cache = UsdGeom.XformCache()
        entities = {}
        for identity, prim in [('table',root.GetPrim()),('prop',child.GetPrim())]:
            entities[identity] = {'id':identity,'prim_path':str(prim.GetPath()),
                'world_transform':np.asarray(cache.GetLocalToWorldTransform(prim)).tolist(),
                'collision':{'paths':[str(prim.GetPath().AppendChild('Geometry'))]},
                'geometry_parts':{'source':'executed_primitive_construction','coordinate_frame':'entity_local_meters',
                                  'parts':[{'shape':'mesh','prim_path':str(prim.GetPath().AppendChild('Geometry'))}]}}
        program = {'objects':[{'id':'table','kind':'mesh','support':'ground','dynamic':False},
                              {'id':'prop','kind':'mesh','support':'table','dynamic':False}]}
        file = Path(self.folder.name)/'native.usdc'
        stage.GetRootLayer().Export(str(file))
        program['objects'][1]['metadata'] = {'spatial_attachment': {
            'target': 'table', 'method': 'static_mount', 'axis': 2,
            'object_face': 'min', 'target_face': 'max'}}
        records = measure_support_surfaces(file, entities, program)
        entities['prop']['support_measurement'] = records['prop']
        entities['prop']['mount_measurement'] = measure_mount_surfaces(file, entities, program)['prop']
        boxes = {'table':([-1,-1,-.1],[1,1,0]),'prop':([-.05,-.05,hover],[.05,.05,.1+hover])}
        return entities, boxes

    def test_solid_mesh_support_uses_actual_surfaces(self):
        entities, boxes = self.scene()
        self.assertTrue(entities['prop']['support_measurement']['passed'])
        self.assertIs(native_support('prop','table',boxes,entities,{'table':[boxes['table']]})[0],True)

    def test_small_overhang_keeps_measured_bottom_face_contact(self):
        entities, _ = self.scene(overhang=True)
        witness = entities['prop']['support_measurement']
        self.assertTrue(witness['passed'])
        self.assertGreater(witness['contact_patch_area_m2'], .001)

    def test_mount_surfaces_preserve_holes_and_contact_tolerance(self):
        entities, _ = self.scene()
        self.assertTrue(entities['prop']['mount_measurement']['passed'])
        entities, _ = self.scene(hole=True)
        self.assertFalse(entities['prop']['mount_measurement']['passed'])
        entities, _ = self.scene(hover=.02)
        self.assertFalse(entities['prop']['mount_measurement']['passed'])

    def test_mount_and_vertical_support_can_share_the_same_contact(self):
        from capabilities.scene_authoring.validation.support_relations import support_path
        objects = {
            'prop': {'id': 'prop', 'support': 'table', 'metadata': {'spatial_attachment': {
                'target': 'table', 'method': 'static_mount', 'axis': 2,
                'object_face': 'min', 'target_face': 'max'}}},
            'table': {'id': 'table', 'support': 'ground'},
        }
        self.assertEqual(support_path(objects, 'prop', 'ground'), ['prop', 'table', 'ground'])
        objects['prop']['metadata']['spatial_attachment']['axis'] = 1
        self.assertEqual(support_path(objects, 'prop', 'ground'), ['prop'])

    def test_mesh_hole_inside_bounds_cannot_certify_support(self):
        entities, boxes = self.scene(hole=True)
        self.assertFalse(entities['prop']['support_measurement']['passed'])
        self.assertIsNone(native_support('prop','table',boxes,entities,{'table':[boxes['table']]})[0])

    def test_hovering_mesh_needs_a_close_contact_anchor(self):
        entities, boxes = self.scene(hover=.02)
        self.assertFalse(entities['prop']['support_measurement']['passed'])
        self.assertIsNone(native_support('prop','table',boxes,entities,{'table':[boxes['table']]})[0])

    def test_contact_measurement_is_bound_to_final_poses(self):
        entities, boxes = self.scene()
        altered = copy.deepcopy(entities)
        altered['prop']['world_transform'][3][0] += .2
        self.assertIsNone(native_support('prop','table',boxes,altered,{'table':[boxes['table']]})[0])

    def test_legacy_mesh_envelope_stays_unverified(self):
        entities, boxes = self.scene()
        entities['prop'].pop('support_measurement')
        self.assertIsNone(native_support('prop','table',boxes,entities,{})[0])


if __name__ == '__main__':
    unittest.main()
