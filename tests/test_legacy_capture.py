from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from pxr import Gf, Usd, UsdGeom, UsdPhysics

from capabilities.isaac_sim.legacy_capture import migrate_capture_program


class LegacyCaptureTests(TestCase):
    def test_pinned_object_keeps_meter_units_and_world_bounds_after_export(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source.usdc'
            stage = Usd.Stage.CreateNew(str(source))
            world = UsdGeom.Xform.Define(stage, '/World')
            stage.SetDefaultPrim(world.GetPrim())
            UsdGeom.SetStageMetersPerUnit(stage, 1)
            UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
            UsdGeom.Xform.Define(stage, '/World/Objects')
            body = UsdGeom.Xform.Define(stage, '/World/Objects/table')
            body.AddTranslateOp().Set(Gf.Vec3d(2, 3, 1))
            body.AddRotateZOp().Set(30)
            cube = UsdGeom.Cube.Define(stage, '/World/Objects/table/Geometry')
            cube.CreateSizeAttr(2)
            UsdPhysics.CollisionAPI.Apply(cube.GetPrim()).CreateCollisionEnabledAttr(True)
            stage.GetRootLayer().Save()
            program = {'schema': 'spatialforge.scene/v2', 'scene_id': 'legacy', 'title': 'legacy',
                       'objects': [{'id': 'table', 'label': 'table', 'kind': 'box',
                                    'size': [2, 2, 2], 'xy': [2, 3], 'base_z': 0,
                                    'support': 'ground', 'yaw_deg': 30,
                                    'dynamic': False, 'mass_kg': 0}],
                       'cameras': []}
            destination = root / 'portable'
            with patch('capabilities.isaac_sim.legacy_capture.upload_asset_bundle',
                       return_value={'asset_id': 'owned-test', 'relative_path': 'bundle.usda'}):
                migrated = migrate_capture_program(program, source, destination, object())
            pinned = Usd.Stage.Open(str(destination / 'table.usdc'))
            self.assertTrue(pinned.HasAuthoredMetadata('metersPerUnit'))
            self.assertEqual(UsdGeom.GetStageMetersPerUnit(pinned), 1)
            self.assertEqual(str(UsdGeom.GetStageUpAxis(pinned)), 'Z')
            self.assertEqual(migrated['schema'], 'benchforge.scene/v2')
            for value in migrated['objects'][0]['native_asset']['size']:
                self.assertAlmostEqual(value, 2)
            self.assertEqual(migrated['objects'][0]['xy'], [2, 3])
