"""Task constraints reach the standard FLUX layout and original-image geometry stages."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from copy import deepcopy
import json

import numpy as np
from PIL import Image, ImageDraw

from capabilities.asset_generation.layout import prepare_layout, validate_layout
from capabilities.asset_generation.reference_layout_stage import prepare_reference_layout
from capabilities.asset_generation.task_layout import prepare_task_layout


TASK_MODULE = 'capabilities.asset_generation.task_layout'
LAYERS_MODULE = 'capabilities.asset_generation.layout_layers'
STAGE_MODULE = 'capabilities.asset_generation.reference_layout_stage'
CAMERA = {'position': [0, -7, 3], 'target': [0, 0, 1], 'up': [0, 0, 1],
          'focal_length_mm': 24, 'horizontal_aperture_mm': 36}
OBJECTS = [
    {'object_id': 'chair', 'label': 'wooden chair', 'size': [.7, .7, 1.2], 'xy': [-1.2, .4]},
    {'object_id': 'stool', 'label': 'metal stool', 'size': [.5, .5, .7], 'xy': [1.2, .4]},
]
PLAN = {
    'capability_targets': ['Left/right relation while a cart passes the chair'],
    'constraints': [{'type': 'left_of', 'source': 'chair', 'target': 'stool'},
                    {'type': 'trajectory', 'trajectory_id': 'cart', 'min_m': .15,
                     'require_visible': True}],
    'candidates': [
        {'camera': CAMERA, 'objects': [{**OBJECTS[0], 'xy': [1.2, 0]},
                                       {**OBJECTS[1], 'xy': [-1.2, 0]}],
         'trajectories': {'cart': [[-2, 0, .3], [2, 0, .3]]}},
        {'camera': CAMERA, 'objects': OBJECTS,
         'trajectories': {'cart': [[-2, -1, .3], [2, -1, .3]]}},
    ],
}
GENERATE = {'name': 'Test passage', 'description': 'Place the chair left of the stool and leave a clear path.',
            'layout': {'mode': 'generate', 'prompt': 'A furnished room', 'camera': CAMERA,
                       'capability_targets': ['Determine whether the objects obstruct the cart path.']}}


class TaskLayoutTests(TestCase):
    def test_count_hints_are_expanded_before_model_call(self):
        spec = {'objects': [{'object_id': 'crate_1', 'label': 'crate', 'count': 2}]}
        plan = {
            'capability_targets': ['Count the crates'],
            'constraints': [],
            'candidates': [{'camera': CAMERA, 'objects': [
                {**obj, 'object_id': f'crate_1_{index}', 'label': 'crate'}
                for index, obj in enumerate(OBJECTS, 1)
            ]}],
        }
        with TemporaryDirectory() as temp, patch(TASK_MODULE + '.completion', return_value=plan) as call:
            receipt, _ = prepare_task_layout(spec, 'Two crates', Path(temp), Event(), None, None, (256, 256))
        prompt = call.call_args.args[0]
        self.assertIn('"object_id": "crate_1_1", "label": "crate", "count": 1', prompt)
        self.assertIn('"object_id": "crate_1_2", "label": "crate", "count": 1', prompt)
        self.assertEqual({row['source'] for row in receipt['constraints']}, {'crate_1_1', 'crate_1_2'})

    def test_generated_layout_uses_selected_preview_and_maps_original_masks(self):
        with TemporaryDirectory() as temp:
            revision = Path(temp) / 'task' / 'revision_0'
            revision.mkdir(parents=True)
            tools = Mock()
            inventory = [{'object_id': 'chair', 'label': 'wooden chair', 'box': [.2, .3, .4, .6]}]
            scene_design = {
                'source': {'kind': 'scene_plan', 'path': '/test/plan.json', 'scene_design_id': 'passage'},
                'plan_version': [1200, 17], 'summary': 'Workspace with a visible passage.',
                'object_roles': [{'object_id': 'chair', 'role': 'Landmark'}, {'object_id': 'stool', 'role': 'Furniture'}],
                'relations': [{'type': 'supported_by', 'source': 'stool', 'target': 'ground',
                               'description': 'The stool rests on the floor.'}],
                'hard_requirements': [{'index': 0, 'requirement': 'Retain a continuous travel corridor.'}],
                'cameras': 'One low frontal view', 'spatial_reference': None,
            }
            intent = {**GENERATE, 'scene_design': scene_design}

            def flux(tool, request, directory, stop):
                self.assertEqual(tool, 'diffusion')
                self.assertEqual(Path(request['image']).name, 'task_layout_preview.png')
                self.assertIn('cart path', request['prompt'])
                self.assertIn('Retain a continuous travel corridor.', request['prompt'])
                self.assertIn('One low frontal view', request['prompt'])
                with Image.open(request['image']) as preview:
                    self.assertEqual(preview.size, (request['width'], request['height']))
                    Image.new('RGB', preview.size, (220, 200, 180)).save(request['output'])
                return {'model': 'configured-flux'}

            def estimate(tools, reference, spec, work, stop, **kwargs):
                self.assertEqual(reference.name, 'reference.png')
                self.assertEqual(spec['camera'], CAMERA)
                with Image.open(reference) as image:
                    size = image.size
                w, h = size
                return {'status': 'ready', 'image_size': list(size), 'reference_image': str(reference),
                        'camera_assumption': {'camera': spec['camera']},
                        'scene_program_draft': {'provenance': {'sources': []}},
                        'objects': [{'object_id': 'chair', 'mask': {'source_path': 'original_mask.png',
                                     'bbox_xyxy_px': [.2*w, .3*h, .4*w, .6*h]}}]}

            tools.execute.side_effect = flux
            with (patch(TASK_MODULE + '.completion', return_value=deepcopy(PLAN)) as model,
                  patch(LAYERS_MODULE + '.sketch_inventory', return_value=inventory) as observed,
                  patch(STAGE_MODULE + '.prepare_reference_layout', side_effect=estimate)):
                result = prepare_layout(tools, intent, revision, Event())
                prepare_layout(tools, intent, revision, Event())
            model.assert_called_once()
            tools.execute.assert_called_once()
            self.assertEqual(result, revision / 'layout_reference.png')
            actual = json.loads((revision / 'task_layout.json').read_text())
            self.assertGreater(len(actual['candidates']), 1)
            self.assertEqual(actual['scene_design'], scene_design)
            self.assertIn({'type': 'supported_by', 'source': 'stool', 'target': 'ground'}, actual['constraints'])
            draft = json.loads((revision / 'scene_program_draft.json').read_text())
            self.assertEqual(draft['provenance']['sources'], [scene_design['source']])
            self.assertEqual(actual['selected']['candidate'], 1)
            self.assertTrue(all(check['passed'] for check in actual['selected']['checks']))
            hints = observed.call_args.args[1]
            self.assertIn('planned_box', hints[0])
            data = json.loads((revision / 'task_layout_correspondence.json').read_text())
            rows = {row['object_id']: row for row in data['objects']}
            self.assertEqual(rows['chair']['mask_path'], 'original_mask.png')
            self.assertEqual(rows['chair']['observed_mask_box_normalized'], [.2, .3, .4, .6])
            self.assertEqual(rows['stool']['status'], 'missing')
            self.assertIn('task_layout_correspondence', json.loads((revision / 'layout_estimate.json').read_text()))

    def test_supplied_reference_keeps_original_image_path_and_skips_layout_model(self):
        with TemporaryDirectory() as temp:
            revision = Path(temp) / 'task' / 'revision_0'
            revision.mkdir(parents=True)
            image = Path(temp) / 'supplied.png'
            Image.new('RGB', (48, 32), (50, 90, 150)).save(image)
            tools = Mock()
            tools.source_path.return_value = image
            intent = {**GENERATE, 'layout': {'mode': 'reference', 'source_image': str(image)}}
            with (patch(TASK_MODULE + '.completion') as model,
                  patch(LAYERS_MODULE + '.sketch_inventory', return_value=[
                      {'object_id': 'chair', 'label': 'chair', 'box': [.2, .3, .4, .6]}]),
                  patch(STAGE_MODULE + '.prepare_reference_layout',
                        return_value={'status': 'ready', 'objects': []}) as stage):
                output = prepare_layout(tools, intent, revision, Event())
            model.assert_not_called()
            tools.execute.assert_not_called()
            self.assertNotIn('camera', stage.call_args.args[2])
            with Image.open(output) as copied:
                self.assertEqual(copied.getpixel((0, 0)), (50, 90, 150))
            self.assertFalse((revision / 'task_layout.json').exists())

    def test_target_shape_is_validated_with_layout_schema(self):
        validate_layout(GENERATE['layout'])
        with self.assertRaisesRegex(ValueError, 'capability_targets'):
            validate_layout({**GENERATE['layout'], 'capability_targets': 'a path'})

    def test_guided_design_reuse_does_not_regenerate_the_reference(self):
        with TemporaryDirectory() as temp:
            design = Path(temp) / 'design' / 'revision_0'
            scene = Path(temp) / 'scene' / 'revision_0'
            design.mkdir(parents=True)
            scene.mkdir(parents=True)
            Image.new('RGB', (32, 32), (25, 80, 160)).save(design / 'layout_reference.png')
            (design / 'layout_reference.json').write_text(json.dumps({
                'role': 'design_reference_only', 'gt_source': False,
                'task_layout': {'file': 'task_layout.json', 'checks': []},
            }))
            (design / 'layout_estimate.json').write_text(json.dumps({
                'objects': [], 'status': 'ready', 'task_layout_correspondence': {'objects': []},
            }))
            (design / 'task_layout.json').write_text('{}')
            (design / 'task_layout_correspondence.json').write_text('{"objects": []}')
            intent = {**GENERATE, 'layout': {'mode': 'reference',
                                           'design_task_id': 'sf_0123456789abcdef.scene0'}}
            tools = Mock()
            with patch(TASK_MODULE + '.completion') as model:
                output = prepare_layout(tools, intent, scene, Event(), design_directory=design)
            tools.execute.assert_not_called()
            model.assert_not_called()
            self.assertEqual(output.read_bytes(), (design / 'layout_reference.png').read_bytes())
            self.assertEqual((scene / 'task_layout.json').read_text(), '{}')
            self.assertEqual(json.loads((scene / 'layout_estimate.json').read_text())[
                'task_layout_correspondence'], {'objects': []})


    def test_generated_reference_reversal_stops_before_reconstruction(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            stop = Event()
            with patch(TASK_MODULE + '.completion', return_value=deepcopy(PLAN)):
                plan, _ = prepare_task_layout(GENERATE['layout'], GENERATE['description'],
                                              directory, stop, None, None, (96, 96))
            reference = directory / 'reference.png'
            Image.new('RGB', (96, 96)).save(reference)
            segmentation = directory / 'segmentation'
            segmentation.mkdir()
            depth_path = directory / 'depth.npy'
            np.save(depth_path, np.full((96, 96), 4., dtype=np.float32))
            boxes = {'chair': [65, 32, 85, 58], 'stool': [12, 34, 30, 56]}
            rows, instances = [], []
            for identity, box in boxes.items():
                mask = Image.new('L', (96, 96))
                ImageDraw.Draw(mask).rectangle(box, fill=255)
                mask.save(segmentation / f'{identity}.png')
                rows.append({'instance_id': identity, 'mask': f'{identity}.png', 'box': box})
                instances.append({'object_id': identity, 'label': identity, 'requires_articulation': False,
                                  'box': [value / 96 for value in box], 'count': 1})
            tools = Mock()

            def analysis(_tools, _image, _spec, _work, _stop, executor):
                result = {'depth': str(depth_path), 'depth_type': 'metric_depth', 'units': 'meters'}
                return {'segments': rows}, executor.submit(lambda: result), segmentation

            with (patch(STAGE_MODULE + '._run_image_analysis', side_effect=analysis),
                  patch(STAGE_MODULE + '.instance_sources') as reconstruct):
                with self.assertRaisesRegex(ValueError, 'reverses a required spatial relation'):
                    prepare_reference_layout(tools, reference, {'objects': instances, 'camera': CAMERA,
                                             'task_layout': plan}, directory, stop)
            reconstruct.assert_not_called()
            guard = json.loads((directory / 'task_layout_correspondence.json').read_text())
            self.assertEqual(guard['geometry_guard']['status'], 'blocked')
            self.assertEqual(guard['constraint_checks'][0]['status'], 'contradicted')
            self.assertEqual(guard['objects'][0]['box_basis'], 'original_image_mask')
