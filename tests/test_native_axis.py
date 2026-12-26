import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pxr import Usd, UsdGeom

from capabilities.dataset_authoring.source_binding import derive_source_answer, validate_source_binding
from storage.artifacts import write


class NativeAxisTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        capture = self.root / 'scene/capture'
        capture.mkdir(parents=True)
        self.path = capture / 'native_geometry.usdc'
        self.stage = Usd.Stage.CreateNew(str(self.path))
        self.addCleanup(setattr, self, 'stage', None)
        UsdGeom.SetStageMetersPerUnit(self.stage, .5)
        root = UsdGeom.Xform.Define(self.stage, '/Object')
        root.AddTranslateOp().Set((4., 1., 2.))
        root.AddRotateZOp().Set(35.)
        root.AddScaleOp().Set((2., 3., 1.))
        mesh = UsdGeom.Mesh.Define(self.stage, '/Object/Surface')
        mesh.AddRotateZOp().Set(45.)
        mesh.CreateSubdivisionSchemeAttr('none')
        mesh.CreatePointsAttr([(0, 0, 0), (2, 0, 0), (0, 1, 1), (100, 100, 100),
                               (20, 0, 0), (20, 4, 0), (20, 0, 6)])
        mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 4, 5, 6])
        mesh.CreateFaceVertexCountsAttr([3, 3])
        mesh.CreateHoleIndicesAttr([1])
        hidden = UsdGeom.Cube.Define(self.stage, '/Object/CollisionProxy')
        hidden.CreatePurposeAttr('guide')
        self.stage.GetRootLayer().Save()
        self.evidence = capture / 'evidence.json'
        matrix = UsdGeom.XformCache().GetLocalToWorldTransform(root.GetPrim())
        write(self.evidence, {'entities': {'chair': {'id': 'chair', 'label': 'reading chair',
              'prim_path': '/Object', 'world_transform': [list(row) for row in matrix]}}})
        self.receipt = {'source_directory': str(capture.parent), 'artifacts': [str(self.path), str(self.evidence)]}
        source = self.root / 'annotation.json'
        write(source, {})
        self.row = {'parameters': {'object': 'reading chair', 'axis': 'y', 'unit': 'cm'},
                    'provenance': {'path': str(source), 'derivation': {'schema': 'benchforge.native-derivation/v1',
                                   'oracle': 'native-mesh-axis/v1', 'entity_id': 'chair'}}}
        self.answer = {'value': 3 * math.sqrt(2) * 50, 'unit': 'cm'}

    def replay(self):
        return validate_source_binding({'id': 'C07-T01'}, self.row, self.root, self.receipt, self.answer)

    def test_transformed_face_vertices_stage_units_and_object_axes(self):
        dependencies = self.replay()
        self.assertEqual(dependencies, {self.path, self.evidence, self.root/'annotation.json'})
        self.answer['value'] += 1.
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.replay()

    def test_longest_local_span_measures_rotated_geometry_and_converts_to_cm(self):
        self.row['provenance']['derivation']['oracle'] = 'native-longest-span/v1'
        # With the fixture scales, the same longest physical span occurs on x and y.
        validate_source_binding({'id': 'C07-T02'}, self.row, self.root, self.receipt, self.answer)
        with self.assertRaisesRegex(ValueError, 'centimetres'):
            validate_source_binding({'id': 'C07-T02'}, self.row, self.root, self.receipt,
                                    {'unit': 'm', 'value': self.answer['value'] / 100})

    def test_unreviewed_file_wrong_target_and_subdivision_are_rejected(self):
        self.receipt['artifacts'].remove(str(self.path))
        with self.assertRaisesRegex(ValueError, 'service-accepted'):
            self.replay()
        self.receipt['artifacts'].append(str(self.path))
        self.row['parameters']['object'] = 'table'
        with self.assertRaisesRegex(ValueError, 'public object'):
            self.replay()
        self.row['parameters']['object'] = 'chair'
        mesh = UsdGeom.Mesh(self.stage.GetPrimAtPath('/Object/Surface'))
        mesh.GetSubdivisionSchemeAttr().Set('catmullClark')
        self.stage.GetRootLayer().Save()
        with self.assertRaisesRegex(ValueError, 'polygon geometry'):
            self.replay()

    def test_derives_the_same_answer_from_a_certified_entity_selector(self):
        template = {'id': 'C07-T01', 'protocol': {'interaction_required': False}}
        self.row['oracle_version'] = 'native-mesh-axis/v1'
        derivation = self.row['provenance']['derivation']
        derivation.pop('entity_id')
        derivation['inputs'] = {'entity_id': {'path': 'capture/evidence.json', 'selector': '/entities/chair/id'}}
        self.row['parameters']['unit'] = 'centimeters'
        answer, dependencies = derive_source_answer(template, self.row, self.root, self.receipt)
        self.assertAlmostEqual(answer['value'], self.answer['value'])
        self.assertEqual(answer['unit'], 'cm')
        self.assertEqual(dependencies, self.replay())
        self.receipt['artifacts'].remove(str(self.path))
        with self.assertRaisesRegex(ValueError, 'flattened'):
            derive_source_answer(template, self.row, self.root, self.receipt)
