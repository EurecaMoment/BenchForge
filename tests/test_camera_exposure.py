"""Camera exposure survives compilation, native import and persisted USD readback."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from capabilities.isaac_sim.authoring import compile_scene
from capabilities.isaac_sim.legacy_capture import migrate_capture_program
from capabilities.isaac_sim.retained_views import _camera
from capabilities.scene_authoring.cameras.exposure import EXPOSURE_ATTRIBUTES, validate_exposure

try:
    from pxr import Sdf, Usd, UsdGeom
except ImportError:
    Sdf = Usd = UsdGeom = None


def program():
    return {
        'schema': 'benchforge.scene/v2', 'scene_id': 'camera_test', 'title': 'Camera exposure',
        'assumptions': ['Synthetic exposure regression geometry'],
        'objects': [{'id': 'floor', 'label': 'floor', 'kind': 'box', 'size': [2, 2, .1],
                     'xy': [0, 0], 'support': 'ground', 'base_z': -.1,
                     'dynamic': False, 'mass_kg': 0}],
        'cameras': [{'position': [2, -2, 2], 'target': [0, 0, 0]}],
    }


class CameraExposureTests(unittest.TestCase):
    def test_retained_camera_keeps_exposure_and_rejects_invalid_controls(self):
        value = {**program()['cameras'][0],
                 'exposure': {'compensation_ev': -.5, 'f_stop': 6.3, 'iso': 320,
                              'time_seconds': .0125, 'responsivity': .85}}
        self.assertEqual(_camera(value)['exposure'], value['exposure'])
        for exposure in ({'f_stop': 0}, {'iso': True}, {'time_seconds': -.01},
                         {'compensation_ev': float('nan')}, {'unknown': 1}):
            with self.subTest(exposure=exposure), self.assertRaises(ValueError):
                validate_exposure(exposure)

    def test_formal_preflight_blocks_black_or_overflowing_exposure_and_reports_ev(self):
        from capabilities.scene_authoring.validation.preflight import inspect_program
        with TemporaryDirectory() as directory:
            for controls in ({'iso': 0}, {'time_seconds': 0}, {'compensation_ev': 2000},
                             {'compensation_ev': -2000}):
                scene = program()
                scene['cameras'][0]['exposure'] = controls
                report = inspect_program(Path(directory), scene, policy={'enforce_realism': True})
                self.assertIn('camera_exposure_unusable', [row['code'] for row in report['issues']])
            scene = program()
            scene['render_environment'] = {'exposure': 0}
            scene['cameras'][0]['exposure'] = {'compensation_ev': 4}
            report = inspect_program(Path(directory), scene, policy={'enforce_realism': True})
            self.assertAlmostEqual(report['cameras'][0]['linear_exposure_scale'], .01411418752)
            self.assertNotIn('camera_exposure_unusable', [row['code'] for row in report['issues']])

    @unittest.skipUnless(Usd, 'requires OpenUSD')
    def test_ev_adjusts_active_preset_without_switching_to_usd_unit_exposure(self):
        from capabilities.scene_authoring.cameras.exposure import exposure_attributes
        def scale(controls, environment):
            stage = Usd.Stage.CreateInMemory()
            camera = UsdGeom.Camera.Define(stage, '/Camera')
            for name, number in exposure_attributes(controls, environment).items():
                camera.GetPrim().GetAttribute(name).Set(number)
            return camera.ComputeLinearExposureScale()

        environment = {'exposure': 0}
        base = scale({}, environment)
        for ev in (-2, 0, 4):
            with self.subTest(ev=ev):
                self.assertAlmostEqual(scale({'exposure': {'compensation_ev': ev}}, environment),
                                       base * 2 ** ev, places=7)
        self.assertAlmostEqual(scale({'exposure': {'compensation_ev': 4}}, {}), 16)
        absolute = {'exposure': {'compensation_ev': 4, 'f_stop': 2}}
        self.assertEqual(scale(absolute, environment), scale(absolute, {}))

    @unittest.skipUnless(Usd, 'requires OpenUSD')
    def test_legacy_photographic_values_survive_compile_import_save_and_reopen(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / 'source.usdc'
            stage = Usd.Stage.CreateNew(str(source))
            world = UsdGeom.Xform.Define(stage, '/World')
            stage.SetDefaultPrim(world.GetPrim())
            UsdGeom.SetStageMetersPerUnit(stage, 1)
            UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
            UsdGeom.Cube.Define(stage, '/World/Objects/floor')
            camera = UsdGeom.Camera.Define(stage, '/World/CaptureCamera')
            controls = {'compensation_ev': -.5, 'f_stop': 6.3, 'iso': 320,
                        'time_seconds': .0125, 'responsivity': .85}
            for key, number in controls.items():
                camera.GetPrim().GetAttribute(EXPOSURE_ATTRIBUTES[key]).Set(number)
            expected = camera.ComputeLinearExposureScale()
            stage.GetRootLayer().Save()
            scene = program()
            scene['schema'] = 'spatialforge.scene/v2'
            scene['render_environment'] = {'exposure': 4}
            with patch('capabilities.isaac_sim.legacy_capture.upload_asset_bundle',
                       return_value={'asset_id': 'owned-exposure', 'relative_path': 'bundle.usda'}):
                migrated = migrate_capture_program(scene, source, directory / 'portable', object())
            self.assertAlmostEqual(migrated['cameras'][0]['exposure']['f_stop'], 6.3, places=5)
            compiled = compile_scene(migrated, directory, {})
            layer = Sdf.Layer.CreateAnonymous('.usda')
            self.assertTrue(layer.ImportFromString(compiled['usd']))
            capture = Usd.Stage.CreateNew(str(directory / 'capture.usdc'))
            UsdGeom.Xform.Define(capture, '/World')
            self.assertTrue(Sdf.CopySpec(layer, '/World', capture.GetRootLayer(), '/World/Scene'))
            capture.GetRootLayer().Save()
            reopened = Usd.Stage.Open(str(directory / 'capture.usdc'))
            observed = UsdGeom.Camera(reopened.GetPrimAtPath('/World/Scene/Cameras/View0'))
            self.assertAlmostEqual(observed.ComputeLinearExposureScale(), expected, places=9)
            for key, number in controls.items():
                self.assertAlmostEqual(observed.GetPrim().GetAttribute(EXPOSURE_ATTRIBUTES[key]).Get(),
                                       number, places=5)

    @unittest.skipUnless(Usd, 'requires OpenUSD')
    def test_scene_ev_preset_and_unexposed_camera_keep_their_distinct_scales(self):
        scene = program()
        for environment, expected in (({}, 1), ({'exposure': .6}, .0013370692)):
            with self.subTest(environment=environment):
                scene['render_environment'] = environment
                compiled = compile_scene(scene, Path('.'), {})
                layer = Sdf.Layer.CreateAnonymous('.usda')
                self.assertTrue(layer.ImportFromString(compiled['usd']))
                stage = Usd.Stage.Open(layer)
                camera = UsdGeom.Camera(stage.GetPrimAtPath('/World/Cameras/View0'))
                self.assertAlmostEqual(camera.ComputeLinearExposureScale(), expected, places=9)
                mode = camera.GetPrim().GetAttribute('benchforge:exposureMode')
                self.assertEqual(mode.Get() if mode else None, None if environment else 'sceneMeter')
