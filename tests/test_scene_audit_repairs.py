"""Focused regressions for source-aware exposure and review recovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import numpy as np

from capabilities.isaac_sim.evidence import render_metadata
from capabilities.isaac_sim.capture_stage import frozen_visual_source
from capabilities.capture.capture_scope import capture_scope
from capabilities.isaac_sim.exposure_preflight import (
    ExposurePreflightFailed, assess_exposure, check_final_exposure,
)
from capabilities.scene_authoring.validation.diagnostics import SceneDiagnostics
from capabilities.scene_authoring.validation.preflight import _object_admission
from pipelines.scene_production.repair_progress import comparison_images
from pipelines.scene_production.review import complete_life_observations


class SceneAuditRepairTests(unittest.TestCase):
    def test_actual_visibility_implementation_is_kept_in_frame_receipts(self):
        frame = {'render_mode': 'hybrid', 'camera_library_abi': 252,
                 'primary_surface_visibility': 'usd_orientation_and_sidedness/v1'}
        self.assertEqual(render_metadata(frame), frame)

    def test_new_capture_uses_native_rgb_even_with_a_first_build_preview(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            preview = (Path('review'), {'objects': []})
            scope = capture_scope({'cameras': [{}]})
            self.assertIsNone(frozen_visual_source(attempt, None, scope, preview, 'review'))
            self.assertEqual(json.loads((attempt / 'rgb-source.json').read_text()), {'source': 'native'})
            self.assertFalse((attempt / 'threejs-capture.json').exists())
            self.assertIsNone(frozen_visual_source(attempt, {'program': {}}, scope, preview, 'review'))

    def test_frozen_threejs_attempt_keeps_its_original_source(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            (attempt / 'threejs-capture.json').write_text(json.dumps({'review_id': 'original'}))
            preview = (Path('review'), {'objects': []})
            self.assertEqual(frozen_visual_source(attempt, {'program': {}}, {'view_indices': [0]},
                                                preview, 'original'), preview)
            self.assertFalse((attempt / 'rgb-source.json').exists())

    def test_explicit_threejs_source_is_frozen_and_resumed(self):
        with TemporaryDirectory() as temporary:
            attempt = Path(temporary)
            preview = (Path('review'), {'objects': []})
            scope = capture_scope({'cameras': [{}]}, {'rgb_source': 'threejs'})
            self.assertEqual(frozen_visual_source(attempt, None, scope, preview, 'review'), preview)
            self.assertEqual(json.loads((attempt / 'rgb-source.json').read_text()), {'source': 'threejs'})
            self.assertEqual(frozen_visual_source(attempt, {'program': {}}, scope, preview, 'review'), preview)

    def test_real_registered_cube_keeps_the_general_asset_checks(self):
        obj = {'id': 'cube_yellow', 'label': 'Yellow storage cube', 'kind': 'mesh',
               'asset_id': 'real_cube', 'size': [1, 1, 1], 'base_z': 0,
               'support': 'ground', 'dynamic': False, 'metadata': {}}
        diagnostics = SceneDiagnostics()
        with patch('capabilities.scene_authoring.validation.preflight.registered_mesh_status',
                   return_value='imported'):
            _object_admission(Path('.'), {'objects': [obj]}, [obj], {obj['id']: 0},
                              {'enabled': True}, None, None, True, diagnostics,
                              False, frozenset())
        self.assertNotIn('geometry_exception_required', [row['code'] for row in diagnostics.issues])

    def test_selected_native_rgb_exposure_blocks_before_review(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            attempt = directory / 'attempt'
            attempt.mkdir()
            rgb = np.zeros((32, 32, 3), np.uint8)
            instances = np.zeros((32, 32), np.uint32)
            instances[8:24, 8:24] = 1
            stats = assess_exposure(rgb, instances, {'target': [1]})
            frame = {'frame_id': 'view_0', 'quality': {'target_exposure': stats},
                     'render_settings': {'render_mode': 'hybrid'},
                     'visual_alignment_fallback': {'source': 'native_hybrid'}}
            with self.assertRaises(ExposurePreflightFailed) as raised:
                check_final_exposure(attempt, directory, [frame], ['/Camera'])
            self.assertEqual(Path(raised.exception.evidence_path).as_posix(), 'attempt/final_rgb_exposure.json')
            saved = json.loads((attempt / 'final_rgb_exposure.json').read_text())
            self.assertFalse(saved['passed'])
            self.assertEqual(saved['views'][0]['rgb_source']['render_mode'], 'hybrid')

    def test_good_selected_source_does_not_inherit_unused_fallback_failure(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            frame = {'frame_id': 'view_0', 'quality': {'exposure': {'reason': None}},
                     'native_fallback_exposure': {'reason': 'target_underexposed'},
                     'render_settings': {'render_mode': 'threejs'}}
            check_final_exposure(directory, directory, [frame], ['/Camera'])
            self.assertFalse((directory / 'final_rgb_exposure.json').exists())

    def test_recovery_asks_only_missing_views_and_preserves_failed_checks(self):
        check = {'check': 'scene_completeness', 'passed': True,
                 'evidence': [{'view': 'view_0.png', 'observation': 'The room enclosure is visible.'}]}
        failed = {'check': 'object_identity', 'passed': False, 'issue': 'A required handle is missing.'}
        review = {'life_review': {'checks': [check, failed]}}
        images = [Path('capture') / f'view_{i}.png' for i in range(3)]
        recovered = {'life_review': {'checks': [{'check': 'scene_completeness', 'passed': True,
                      'evidence': [{'view': name, 'observation': 'The work surface and room boundary are visible.'}
                                   for name in ('view_1.png', 'view_2.png')]}]}}
        with patch('pipelines.scene_production.review.completion', return_value=recovered) as call:
            complete_life_observations(review, images, Path('trace'), context=None, model=None, stop=Event())
        self.assertEqual(call.call_args.args[2], images[1:])
        self.assertEqual({row['view'] for row in check['evidence']}, {image.name for image in images})
        self.assertFalse(failed['passed'])
        self.assertEqual(failed['issue'], 'A required handle is missing.')

    def test_recovered_failure_is_preserved(self):
        check = {'check': 'scene_completeness', 'passed': True, 'evidence': []}
        review = {'life_review': {'checks': [check]}}
        recovered = {'life_review': {'checks': [{'check': 'scene_completeness', 'passed': False,
                     'issue': 'The doorway opens into an unmodeled void.',
                     'evidence': [{'view': 'view_0.png', 'observation': 'The doorway has no adjacent floor.'}]}]}}
        with patch('pipelines.scene_production.review.completion', return_value=recovered):
            complete_life_observations(review, [Path('view_0.png')], Path('trace'),
                                       context=None, model=None, stop=Event())
        self.assertFalse(check['passed'])
        self.assertEqual(check['issue'], 'The doorway opens into an unmodeled void.')

    def test_baseline_byte_identical_views_are_sent_once(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / 'old'
            new = root / 'new'
            old.mkdir()
            new.mkdir()
            for index in (0, 1):
                (old / f'view_{index}.png').write_bytes(b'actual-baseline')
                (new / f'view_{index}.png').write_bytes(b'actual-baseline' if index == 0 else b'changed')
            images, reused = comparison_images({'images': sorted(old.glob('*.png'))}, sorted(new.glob('*.png')))
            self.assertEqual(images, [old / 'view_1.png'])
            self.assertEqual(reused, {'view_0.png': 'view_0.png'})


if __name__ == '__main__':
    unittest.main()
