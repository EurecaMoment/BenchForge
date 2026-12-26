import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from capabilities.capture.quality import assess_view
from capabilities.isaac_sim.capture_stage import execute_capture
from capabilities.isaac_sim.exposure_preflight import (
    ExposurePreflightFailed, assess_exposure, run_exposure_preflight,
)
from pipelines.scene_production.service_failures import stage_failure


class ExposurePreflightTests(TestCase):
    def test_uncertain_depth_coverage_reaches_formal_review_but_measured_gap_blocks(self):
        from capabilities.isaac_sim.exposure_preflight import save_report
        from capabilities.scene_authoring.validation.visual_fidelity import native_view_coverage

        program = {'rooms': [{'id': 'room', 'bounds': {'center': [0, 0, 0], 'size': [8, 8, 8]}}]}
        camera = {'T_world_camera_usd': np.eye(4).tolist(), 'depth_convention': 'camera-forward Z',
                  'K': [[256, 0, 256], [0, 256, 256], [0, 0, 1]]}
        depth = np.full((512, 512), 4., dtype=np.float32)
        depth[200:212, 3:5] = 0
        coverage = native_view_coverage(program, camera, depth)
        self.assertFalse(coverage['passed'])
        self.assertTrue(coverage['needs_visual_confirmation'])
        context = {'mode': 'persistent_scene', 'physics_tick': 180, 'size': 128, 'spp': 1}
        frame = {'camera_index': 0, 'frame_id': 'view_0', 'reason': None, 'environment_coverage': coverage}
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            report = save_report(attempt, context, [frame], ['probe'])
            self.assertTrue(report['passed'])
            self.assertEqual(ExposurePreflightFailed(report, attempt, attempt).issues, [])
            # Actual first-hit geometry beyond the declared boundary remains blocking.
            depth[200:212, 3:5] = 6.
            frame['environment_coverage'] = native_view_coverage(program, camera, depth)
            self.assertFalse(frame['environment_coverage']['needs_visual_confirmation'])
            report = save_report(attempt, context, [frame], ['probe'])
            self.assertFalse(report['passed'])
            self.assertEqual(ExposurePreflightFailed(report, attempt, attempt).issues[0]['code'],
                             'capture_environment_uncovered')

    def test_exposure_extremes_and_dark_scene_details(self):
        rgb = np.zeros((128, 128, 3), dtype=np.uint8)
        self.assertEqual(assess_exposure(rgb)['reason'], 'underexposed')
        rgb[:] = 255
        self.assertEqual(assess_exposure(rgb)['reason'], 'overexposed')
        rgb[:] = 2
        rgb[:3] = 48
        self.assertIsNone(assess_exposure(rgb)['reason'])
        rgb[:] = 20
        self.assertIsNone(assess_exposure(rgb)['reason'])

    def test_low_contrast_near_white_plateau_and_in_range_white_surface(self):
        for code in range(250, 255):
            with self.subTest(code=code):
                rgb = np.full((32, 32, 3), code, np.uint8)
                self.assertEqual(assess_exposure(rgb)['reason'], 'overexposed')
        rgb[:, :, :] = np.resize(np.arange(250, 255), (32, 32, 1))
        self.assertEqual(assess_exposure(rgb)['reason'], 'overexposed')
        in_range = {'pre_display_all_channels_above_white_fraction': 0.0}
        self.assertIsNone(assess_exposure(rgb, photometry=in_range)['reason'])
        rgb[:3] = [110, 120, 130]
        self.assertIsNone(assess_exposure(rgb)['reason'])
        self.assertTrue(assess_view(rgb, np.ones((32, 32)), [{}], photometry=in_range)['passed'])

    def test_target_exposure_preserves_bright_material_background_and_small_masks(self):
        rgb = np.full((128, 128, 3), 80, dtype=np.uint8)
        instances = np.zeros((128, 128), dtype=np.uint32)
        rgb[:42] = 255
        instances[:42] = 8
        instances[50:70, 20:40] = 21
        rgb[50:70, 20:40] = 252
        rgb[50:58, 20:40] = 255
        instances[72:76, 20:25] = 22
        rgb[72:76, 20:25] = 255
        targets = {'white_asset': [21], 'tiny_obstruction': [22]}
        result = assess_exposure(rgb, instances, targets)
        self.assertIsNone(result['reason'])
        self.assertEqual(result['clipped_targets'], [])
        rgb[50:70, 20:40] = 255
        identifiable = assess_exposure(rgb, instances, targets)
        self.assertIsNone(identifiable['reason'])
        self.assertFalse(identifiable['clipped_targets'][0]['blocking'])
        rgb[49:71, 19:41] = 255
        self.assertEqual(assess_exposure(rgb, instances, targets)['reason'], 'target_overexposed')

    def test_partial_clipping_white_materials_and_specular_highlights(self):
        rgb = np.full((100, 100, 3), 60, dtype=np.uint8)
        depth = np.ones((100, 100))
        rgb[:71] = 255
        self.assertGreater(assess_exposure(rgb)['rgb_std'], 5)
        self.assertEqual(assess_exposure(rgb)['reason'], 'overexposed')
        captured = assess_view(rgb, depth, [{}])
        self.assertTrue(captured['passed'])
        self.assertEqual(captured['exposure']['diagnostic'], 'overexposed')

        linear = {'mode': 'manual', 'pre_display_all_channels_above_white_fraction': 0.0}
        mask = np.zeros(depth.shape, dtype=np.uint32)
        mask[:71] = 1
        self.assertIsNone(assess_exposure(rgb, mask, {'white_wall': [1]}, photometry=linear)['reason'])
        self.assertTrue(assess_view(rgb, depth, [{}], photometry=linear)['passed'])
        linear['pre_display_all_channels_above_white_fraction'] = .72
        self.assertEqual(assess_exposure(rgb, photometry=linear)['reason'], 'overexposed')
        self.assertFalse(assess_view(rgb, depth, [{}], photometry=linear)['passed'])

        rgb[:71] = np.linspace(241, 254, 71, dtype=np.uint8)[:, None, None]
        rgb[:3] = 255
        self.assertIsNone(assess_exposure(rgb, mask, {'white_wall': [1]})['reason'])
        self.assertTrue(assess_view(rgb, depth, [{}])['passed'])
        self.assertIsNone(assess_exposure(rgb, photometry=linear)['reason'])

    def test_preflight_preserves_order_and_reuses_durable_report(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            cameras = ['/World/Camera0', '/World/Camera1', '/World/Camera2']
            image = attempt / 'test.png'
            Image.new('RGB', (128, 128), (2, 2, 2)).save(image)
            requests = Mock(stop=Event())
            requests.extension.return_value = (SimpleNamespace(job_id='probe'), {
                'physics_tick': 180, 'frames': [
                    {'camera': cameras[i], 'resolution': [128, 128], 'image': 'artifact://img'}
                    for i in (2, 0)],
            })
            requests.download.return_value = [{'artifact_id': 'img', 'source_path': image}]
            args = (requests, attempt, 'original-session', 180, cameras, [2, 0],
                    {'size': 2048, 'spp': 256, 'annotations': True})
            report = run_exposure_preflight(*args)
            self.assertEqual(run_exposure_preflight(*args), report)
            requests.extension.assert_called_once_with('exposure-0', 'scene.capture', {
                'session_id': 'original-session', 'cameras': [cameras[2], cameras[0]],
                'size': 128, 'spp': 8, 'annotations': False,
            })
            self.assertEqual([row['frame_id'] for row in report['views']], ['view_2', 'view_0'])
            self.assertFalse(report['passed'])
            # v2 missed large clipped areas with high variance. Restore its
            # previous pass and replay the same immutable probe request.
            legacy = dict(report, schema='benchforge.capture_exposure_preflight/v2', passed=True)
            legacy['inputs'] = {k: v for k, v in report['inputs'].items() if k != 'render_mode'}
            (attempt / 'exposure_preflight.json').write_text(json.dumps(legacy))
            mixed = Image.new('RGB', (128, 128), 'white')
            mixed.paste('black', (0, 0, 128, 36))
            mixed.save(image)
            upgraded = run_exposure_preflight(*args)
            self.assertFalse(upgraded['passed'])
            self.assertEqual(upgraded['views'][0]['reason'], 'overexposed')
            self.assertEqual(requests.extension.call_args_list[0], requests.extension.call_args_list[1])
            self.assertEqual(run_exposure_preflight(*args), upgraded)
            self.assertEqual(requests.extension.call_count, 2)

    def test_hybrid_uses_its_own_native_probe_after_old_path_trace_receipt(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            camera = '/World/Camera0'
            image = attempt / 'probe.png'
            Image.new('RGB', (128, 128), 'white').save(image)
            request = Mock(stop=Event())
            frame = {'camera': camera, 'resolution': [128, 128], 'image': 'artifact://img'}
            request.extension.return_value = (SimpleNamespace(job_id='probe'), {'physics_tick': 180, 'frames': [frame]})
            request.download.return_value = [{'artifact_id': 'img', 'source_path': image}]
            args = (request, attempt, 'scene', 180, [camera], [0])
            path_report = run_exposure_preflight(*args, {'size': 1024, 'spp': 32})
            path_report.update(schema='benchforge.capture_exposure_preflight/v2', passed=True)
            del path_report['inputs']['render_mode']
            (attempt / 'exposure_preflight.json').write_text(json.dumps(path_report))
            with self.assertRaisesRegex(ValueError, 'render mode differs'):
                run_exposure_preflight(*args, {'size': 1024, 'spp': 32, 'render_mode': 'hybrid'})
            frame.update(render_mode='hybrid', render_backend='tianshu', requested_spp=1, spp=1, path_bounces=0)
            hybrid = run_exposure_preflight(*args, {'size': 1024, 'spp': 32, 'render_mode': 'hybrid'})
            request.extension.assert_called_with('exposure-hybrid-0', 'scene.capture', {
                'session_id': 'scene', 'cameras': [camera], 'size': 128, 'spp': 1,
                'annotations': False, 'render_mode': 'hybrid'})
            self.assertEqual(hybrid['views'][0]['render_mode'], 'hybrid')
            self.assertIn('100.0% of pixels are white in all three channels, RGB standard deviation 0.00',
                          str(ExposurePreflightFailed(hybrid, attempt, attempt)))
            self.assertEqual(run_exposure_preflight(*args, {'size': 1024, 'spp': 32, 'render_mode': 'hybrid'}), hybrid)

    def test_native_linear_luminance_provides_a_camera_adjustment_for_clipping(self):
        from capabilities.isaac_sim.exposure_preflight import exposure_adjustment

        self.assertEqual(exposure_adjustment({'reason': 'overexposed'}, 184.32),
                         {'linear_luminance_median': 184.32, 'suggested_exposure_delta_ev': -10.0})
        self.assertEqual(exposure_adjustment({'reason': 'underexposed'}, .00140625),
                         {'linear_luminance_median': .00140625, 'suggested_exposure_delta_ev': 7.0})
        self.assertEqual(exposure_adjustment({'reason': 'target_overexposed'}, .5), {})
        self.assertEqual(exposure_adjustment({'reason': 'overexposed'}, None), {})

    def test_mixed_modes_use_matching_probes_and_preserve_authored_order(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            image = attempt / 'probe.png'
            Image.fromarray(np.tile(np.arange(128, dtype=np.uint8), (128, 1))).save(image)
            requests = Mock(stop=Event())
            requests.download.return_value = [{'artifact_id': 'probe', 'source_path': image}]
            def extension(key, operation, args):
                mode = args['render_mode']
                frames = [{'camera': camera, 'resolution': [128, 128], 'image': 'artifact://probe',
                           'render_mode': mode, 'render_backend': 'tianshu', 'spp': args['spp'],
                           'path_bounces': 0 if mode == 'hybrid' else 32} for camera in args['cameras']]
                return SimpleNamespace(job_id=key), {'physics_tick': 180, 'frames': frames}
            requests.extension.side_effect = extension
            cameras = ['/A', '/B', '/C']
            kw = {'view_modes': {2: 'hybrid', 0: 'path_trace', 1: 'hybrid'}}
            args = (requests, attempt, 'session', 180, cameras, [2, 0, 1], {'size': 1024, 'spp': 32})
            result = run_exposure_preflight(*args, **kw)
            self.assertEqual([r['camera_index'] for r in result['views']], [2, 0, 1])
            self.assertEqual([r['spp'] for r in result['views']], [1, 8, 1])
            self.assertEqual([c.args[2]['cameras'] for c in requests.extension.call_args_list], [['/C','/B'], ['/A']])
            self.assertEqual(run_exposure_preflight(*args, **kw), result)
            self.assertEqual(requests.extension.call_count, 2)

    def test_formal_requests_with_or_without_acknowledged_submission_bypass_preflight(self):
        for filename in ('request.json', 'receipt.json'):
            with self.subTest(filename=filename), TemporaryDirectory() as temporary:
                attempt = Path(temporary)
                formal = attempt / 'jobs' / 'views-0' / filename
                formal.parent.mkdir(parents=True)
                formal.touch()
                requests = Mock()
                self.assertIsNone(run_exposure_preflight(requests, attempt, 'original-session',
                    180, ['/World/Camera0'], [0], {'size': 2048, 'spp': 256}))
                requests.extension.assert_not_called()

    def test_capture_stops_before_inspection_export_and_formal_budget(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'program.json').write_text(json.dumps({'objects': []}), encoding='utf-8')
            layer = directory / 'fixture.usda'
            layer.write_text('#usda 1.0\n', encoding='utf-8')
            probe = directory / 'overexposed.png'
            Image.new('RGB', (128, 128), 'white').save(probe)
            client = Mock()
            store = Mock(root=directory)
            store.directory.return_value = directory
            task = {'id': 'original-task', 'unit': {'revision': 0, 'intent': {}}}
            responses = {
                'import': {'session_id': 'original-session'}, 'settle': {},
                'observe': {'physics_tick': 180}, 'close': {},
                'exposure-0': {'physics_tick': 180, 'frames': [
                    {'camera': '/World/Camera0', 'resolution': [128, 128], 'image': 'artifact://img'},
                ]},
            }
            requests = Mock(stop=Event())
            requests.extension.side_effect = lambda key, *_, **__: (SimpleNamespace(job_id=key), responses[key])
            requests.download.return_value = [{'artifact_id': 'img', 'source_path': probe}]
            prefix = 'capabilities.isaac_sim.capture_stage.'
            with (
                patch('capabilities.isaac_sim.unified_capture.try_unified', return_value=False),
                patch(prefix + 'capture_scope', return_value={'view_indices': [0]}),
                patch(prefix + 'validate_scene_requirements'),
                patch(prefix + '_compile_for_task', return_value={
                    'usd': '#usda 1.0', 'imports': [], 'cameras': ['/World/Camera0'], 'entities': {},
                }),
                patch(prefix + 'capture_layer', return_value=layer),
                patch(prefix + 'upload_asset_bundle', return_value='asset://fixture'),
                patch(prefix + 'checked_service_issues', return_value=[]),
                patch(prefix + 'DurableTasks', return_value=requests),
                self.assertRaises(ExposurePreflightFailed) as caught,
            ):
                execute_capture(store, task, Event(), config={}, client=client)
            self.assertEqual([call.args[0] for call in requests.extension.call_args_list],
                             ['import', 'settle', 'observe', 'exposure-0', 'close'])
            store.reserve_capture.assert_not_called()
            store.publish_capture.assert_not_called()
            failure = stage_failure(caught.exception, 'capture')
            self.assertEqual(failure['stage'], 'capture_exposure_preflight')
            self.assertFalse(failure['retry_unchanged'])
            self.assertEqual(failure['issues'][0]['path'], '/cameras/0')
            self.assertTrue((directory / failure['exposure_preflight']).is_file())
