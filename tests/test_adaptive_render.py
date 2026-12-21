import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from capabilities.capture.capture_scope import adaptive_view_samples, capture_scope
from capabilities.isaac_sim.view_resolution import adaptive_render_plan


class AdaptiveRenderTests(unittest.TestCase):
    def test_target_projection_and_explicit_floor_freeze_original_cameras(self):
        camera = {'position': [0, 0, 1], 'target': [4, 0, 1]}
        program = {'cameras': [
            dict(camera), {**camera, 'required_object_ids': ['large']},
            {**camera, 'required_object_ids': ['small']}, dict(camera),
        ]}
        paths = ['/C0', '/C1', '/C2', '/C3']
        scope = capture_scope(program, {
            'view_indices': [2, 0, 3, 1], 'resolution_policy': 'adaptive',
            'view_resolutions': {'3': 1536},
        })
        entities = {
            'small': {'world_aabb': {'min': [3.9, -.05, .95], 'max': [4.1, .05, 1.05]}},
            'large': {'world_aabb': {'min': [3., -1., 0.], 'max': [5., 1., 2.]}},
        }
        with TemporaryDirectory() as folder:
            attempt = Path(folder)
            plan = adaptive_render_plan(attempt, scope, program, paths, entities)
            self.assertEqual([row['index'] for row in plan['views']], [2, 0, 3, 1])
            self.assertEqual([row['size'] for row in plan['views']], [2048, 1024, 1536, 1536])
            self.assertEqual(plan['samples_per_pixel'], 1024)
            self.assertEqual(adaptive_render_plan(attempt, scope, program, paths, {}), plan)
            with self.assertRaisesRegex(ValueError, 'Frozen adaptive'):
                adaptive_render_plan(attempt, scope, program, list(reversed(paths)), {})
            changed_optics = deepcopy(program)
            changed_optics['cameras'][2]['focal_length_mm'] = 50
            with self.assertRaisesRegex(ValueError, 'Frozen adaptive'):
                adaptive_render_plan(attempt, scope, changed_optics, paths, {})

    def test_adaptive_program_samples_and_denoise_preserve_frozen_legacy_scope(self):
        program = {'cameras': [{}, {}], 'render_environment': {'samples_per_pixel': 64}}
        options = {'resolution_policy': 'adaptive', 'view_resolutions': {'0': 2048}}
        scope = capture_scope(program, options)
        self.assertEqual(adaptive_view_samples(scope), {0: 64, 1: 64})
        self.assertTrue(scope['rgb_denoise'])

        explicit = capture_scope(program, {
            **options, 'view_samples': {'0': 32}, 'rgb_denoise': False,
        })
        self.assertEqual(adaptive_view_samples(explicit), {0: 32, 1: 64})
        self.assertFalse(explicit['rgb_denoise'])

        legacy = capture_scope(program, options, use_program_sampling=False)
        self.assertEqual(adaptive_view_samples(legacy), {0: 1024, 1: 1024})
        self.assertNotIn('rgb_denoise', legacy)

    def test_fixed_mode_preserves_existing_scope_and_rejects_adaptive_override(self):
        program = {'cameras': [{}, {}]}
        self.assertEqual(capture_scope(program), capture_scope(program, {'resolution_policy': 'fixed'}))
        for options in (
            {'view_resolutions': {'0': 1536}},
            {'resolution_policy': 'adaptive', 'view_resolutions': {'0': 768}},
            {'resolution_policy': 'adaptive', 'view_indices': [1], 'view_resolutions': {'0': 1536}},
            {'resolution_policy': 'adaptive', 'frames': [1]},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                capture_scope(program, options)


if __name__ == '__main__':
    unittest.main()
