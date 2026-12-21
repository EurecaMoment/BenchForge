"""Regression coverage for recoverable image-layout stages."""
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from capabilities.asset_generation.layout import validate_layout
from pipelines.scene_production.preflight import has_code_first_reference

from capabilities.asset_generation.reference_layout_stage import (
    _inspect_crops,
    _select_detections,
    prepare_reference_layout,
)


class ReferenceLayoutStageTests(unittest.TestCase):
    def test_code_first_layout_defers_object_analysis_and_accepts_only_saved_reference_evidence(self):
        spec = validate_layout({
            'mode': 'generate',
            'prompt': 'A detailed room with natural wood and warm lighting.',
            'defer_instance_analysis': True,
        })
        self.assertTrue(spec['defer_instance_analysis'])

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'layout_reference.png').write_bytes(b'reference')
            receipt = {
                'role': 'design_reference_only',
                'gt_source': False,
                'instance_analysis': {'status': 'deferred_until_first_scene_render'},
            }
            (directory / 'layout_reference.json').write_text(
                __import__('json').dumps(receipt), encoding='utf-8')
            self.assertTrue(has_code_first_reference(directory))
            receipt['gt_source'] = True
            (directory / 'layout_reference.json').write_text(
                __import__('json').dumps(receipt), encoding='utf-8')
            self.assertFalse(has_code_first_reference(directory))

    def test_partial_crop_reviews_keep_only_unambiguous_object_ids(self):
        group = [({'object_id': key, 'label': key}, 'crop.png', None) for key in ('chair', 'table', 'cup')]
        result = [
            {'object_id': 'chair', 'missing_parts': ''},
            {'object_id': 'table', 'missing_parts': ''},
            {'object_id': 'table', 'missing_parts': 'missing leg'},
            {'object_id': 'unknown', 'missing_parts': ''},
        ]
        with patch('capabilities.asset_generation.reference_layout_stage.completion', return_value=result):
            self.assertEqual(_inspect_crops(group, None, None, None, None, partial=True), {'chair': ''})
        with patch('capabilities.asset_generation.reference_layout_stage.completion',
                   return_value={'missing_parts': 'broken rim'}):
            self.assertEqual(_inspect_crops(group[-1:], None, None, None, None), {'cup': 'broken rim'})

    def test_crop_review_validates_wrapped_and_bare_rows(self):
        group = [({'object_id': 'chair', 'label': 'chair'}, 'crop.png', None)]
        rows = [{'object_id': 'chair', 'missing_parts': 'rear leg'}]
        for result in [rows, {'objects': rows}, [], None, [{'object_id': [], 'missing_parts': ''}]]:
            with self.subTest(result=result), patch(
                'capabilities.asset_generation.reference_layout_stage.completion', return_value=result
            ):
                if result == rows or result == {'objects': rows}:
                    self.assertEqual(_inspect_crops(group, None, None, None, None), {'chair': 'rear leg'})
                else:
                    with self.assertRaisesRegex(ValueError, 'every supplied object'):
                        _inspect_crops(group, None, None, None, None)

    def test_same_prompt_does_not_assign_one_detection_to_two_objects(self):
        detections = [
            {'text_prompt': 'chair', 'box': [0, 0, 20, 20], 'score': .9, 'mask': 'first.png'},
            {'text_prompt': 'chair', 'box': [30, 30, 50, 50], 'score': .8, 'mask': 'second.png'},
        ]

        first = _select_detections(detections, 'chair', 1)
        second = _select_detections(
            detections, 'chair', 1, first)

        self.assertEqual(first[0]['mask'], 'first.png')
        self.assertEqual(second[0]['mask'], 'second.png')

    def test_mixed_prompt_layout_starts_before_depth_finishes(self):
        from concurrent.futures import ThreadPoolExecutor
        from capabilities.asset_generation.reference_layout_stage import _run_image_analysis

        depth_started = threading.Event()
        release_depth = threading.Event()

        class Tools:
            def execute(self, name, request, *_args):
                if name == 'depth':
                    depth_started.set()
                    if not release_depth.wait(4):
                        raise AssertionError('depth was not released')
                    return {'depth': 'depth.npy'}
                self.request = request
                self.depth_overlaps = depth_started.wait(2)
                return {'segments': []}

        tools = Tools()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / 'input.png'
            Image.new('RGB', (32, 32)).save(image)
            spec = {'objects': [
                {'object_id': 'first', 'label': 'cup', 'segmentation_prompt': 'cup',
                 'box': [0.1, 0.1, 0.5, 0.5]},
                {'object_id': 'second', 'label': 'cup', 'segmentation_prompt': 'cup'},
            ]}
            with ThreadPoolExecutor(max_workers=1) as executor:
                try:
                    _, depth, _ = _run_image_analysis(tools, image, spec, root, threading.Event(), executor)
                    self.assertTrue(tools.depth_overlaps)
                    self.assertFalse(depth.done())
                    self.assertEqual(tools.request['prompts'], ['cup'])
                    self.assertEqual(tools.request['instances'][0]['id'], 'first')
                finally:
                    release_depth.set()
                self.assertEqual(depth.result(), {'depth': 'depth.npy'})

    def test_partial_estimate_retries_failed_trellis_asset(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            image_path = root / 'reference.png'
            Image.new('RGB', (8, 8), 'white').save(image_path)
            segmentation = root / 'reference_layout' / 'segmentation'
            segmentation.mkdir(parents=True)
            mask_path = segmentation / 'chair.png'
            mask = np.zeros((8, 8), dtype=np.uint8)
            mask[1:7, 1:7] = 255
            Image.fromarray(mask).save(mask_path)
            depth_path = root / 'depth.npy'
            np.save(depth_path, np.full((8, 8), 2, dtype=np.float32))

            sam_result = {'segments': [{
                'text_prompt': 'chair', 'box': [1, 1, 7, 7], 'score': .9,
                'mask': 'chair.png',
            }]}
            depth_result = {
                'depth': str(depth_path), 'depth_type': 'estimated_metric_depth', 'units': 'm',
                'intrinsics': [[16, 0, 4], [0, 18, 4], [0, 0, 1]], 'intrinsics_coordinates': 'processed_image',
            }

            class _Tools:
                attempts = 0

                def generate_asset(self, *_args, **_kwargs):
                    self.attempts += 1
                    if self.attempts == 1:
                        raise RuntimeError('temporary TRELLIS failure')
                    return {'asset_id': 'chair_mesh', 'geometry': {
                        'bounds': [[-.5, -.5, -.5], [.5, .5, .5]],
                    }}

            tools = _Tools()
            spec = {
                'seed': 7,
                'objects': [{'object_id': 'chair', 'label': 'chair',
                             'segmentation_prompt': 'chair', 'count': 1,
                             'representation': 'auto', 'requires_articulation': False}],
            }
            depth = Future()
            depth.set_result(depth_result)
            with patch(
                'capabilities.asset_generation.reference_layout_stage._run_image_analysis',
                return_value=(sam_result, depth, segmentation),
            ) as analyze:
                first = prepare_reference_layout(tools, image_path, spec, root, threading.Event())
                second = prepare_reference_layout(tools, image_path, spec, root, threading.Event())

            self.assertEqual(first['status'], 'partial')
            self.assertEqual(second['status'], 'ready')
            self.assertEqual(tools.attempts, 2)
            self.assertEqual(analyze.call_count, 2)
            self.assertEqual(second['objects'][0]['mesh_asset_id'], 'chair_mesh')
            self.assertEqual(second['camera']['intrinsics_px'], depth_result['intrinsics'])


if __name__ == '__main__':
    unittest.main()
