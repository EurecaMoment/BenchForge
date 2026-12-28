import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from PIL import Image

from capabilities.dataset_authoring.camera_publication import publish_certified_rgbd
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.native_questions import draft_native_question
from capabilities.dataset_authoring.stock_calibrated_views import _matrix_choice, rotation_choice
from capabilities.dataset_authoring.stock_object_views import bind_instance_markers, match_objects
from storage.artifacts import write


class CorrespondenceBindings(TestCase):
    def test_bind_and_publish_only_verified_instance_pixels(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            entities = {key: {'id': key, 'prim_path': '/' + key} for key in ('first', 'second')}
            write(capture / 'evidence.json', {'entities': entities})
            media = []
            for frame in ('view_4', 'view_7'):
                image = capture / (frame + '.png')
                media.append(str(image))
                Image.new('RGB', (128, 80), 'gray').save(image)
                write(capture / (frame + '.json'), {
                    'frame_id': frame, 'image': image.name,
                    'objects': [{'object_id': key, 'mask': {'area_px': 3000}} for key in entities],
                    'instance_info': {'idToLabels': {'1': '/first', '2': '/second'}}})
                mask = np.ones((80, 128), np.uint16)
                mask[:, 64:] = 2
                mask[35:45, 27:37] = 0
                np.save(capture / (frame + '_instance.npy'), mask)
            receipt = {'source_directory': folder, 'artifacts': list(capture.iterdir())}
            record = {'media': media}
            source = Capture(record, root, receipt)
            draft = {'media': media, 'provenance': {}, 'evidence_row_id': 'row-1', 'native_question': True}
            draft_native_question(draft, {'id': 'C27-T03'}, root, receipt)
            answer = match_objects(source, draft['parameters'])
            self.assertEqual(set(answer['matches'].values()), {'C', 'D'})
            self.assertNotIn('first', str(draft['question_spec']))
            self.assertNotIn('native_question', draft)
            self.assertTrue(draft['derive_answer'])
            authored = {'objects': ['A', 'B'],
                        'viewA': {'index': 0, 'marker_entities': {'A': 'first', 'B': 'second'}},
                        'viewB': {'index': 1, 'marker_entities': {'X': 'second', 'Y': 'first'}}}
            bound = bind_instance_markers(source, authored)
            self.assertNotIn('first', str(bound))
            self.assertEqual(match_objects(source, bound), {'matches': {'A': 'Y', 'B': 'X'}})
            self.assertEqual(bind_instance_markers(source, bound), bound)
            record.update(parameters=bound, question_spec={
                'stem': 'Match the objects in Figure 1 and Figure 2.', 'context': [],
                'conditions': ['Match by object identity.'], 'response': 'Return a JSON map.',
                'media_labels': ['Figure 1', 'Figure 2'], 'options': [], 'parameter_bindings': bound})
            deps = publish_certified_rgbd(record, {'id': 'C27-T03'}, root, receipt, root / 'public', {})
            self.assertEqual(len(record['assets']), 2)
            self.assertIn(capture / 'view_7_instance.npy', deps)
            self.assertEqual([ref['role'] for ref in record['question_spec']['observation_inputs'][-2:]],
                             ['marker_image', 'marker_image'])
            # A destination fragment below the visibility-summary threshold
            # cannot support either a marker or an assertion of absence.
            fragment = {'id': 'fragment', 'prim_path': '/fragment', 'kind': 'mesh'}
            entities['fragment'] = fragment
            write(capture / 'evidence.json', {'entities': entities})
            for frame in ('view_4', 'view_7'):
                path = capture / (frame + '.json')
                view = json.loads(path.read_text())
                view['instance_info']['idToLabels']['3'] = '/fragment'
                if frame == 'view_4':
                    view['objects'].append({'object_id': 'fragment', 'mask': {'area_px': 3400}})
                write(path, view)
                array = capture / (frame + '_instance.npy')
                pixels = np.load(array)
                if frame == 'view_4':
                    pixels[:27, :] = 3
                else:
                    pixels[0, 0] = 3
                np.save(array, pixels)
            retry = {'media': media, 'provenance': {}, 'evidence_row_id': 'row-2', 'native_question': True}
            draft_native_question(retry, {'id': 'C27-T03'}, root, receipt)
            second_source = Capture(retry, root, receipt)
            self.assertEqual(set(match_objects(second_source, retry['parameters'])['matches'].values()), {'C', 'D'})
            with self.assertRaisesRegex(ValueError, 'independent of the original capture'):
                source.view(7)
            with self.assertRaisesRegex(ValueError, 'without simultaneous'):
                bind_instance_markers(source, {**authored, 'viewB': {**authored['viewB'], 'markers': {}}})
            del bound['viewB']['markers']['Y']
            with self.assertRaisesRegex(ValueError, 'Missing destination'):
                match_objects(source, bound)

    def test_wrong_axis_candidates_remain_rejected_with_conversion_hint(self):
        options = {'A': np.eye(3).tolist(), 'B': np.diag([-1, -1, 1]).tolist()}
        with self.assertRaisesRegex(ValueError, '0 matches.*R_B @ R_A'):
            _matrix_choice(options, np.diag([-1, 1, -1]))

    def test_camera_draft_preserves_slot_and_uses_one_true_column_rotation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            media = []
            for frame, pose in [('view_2', np.eye(4)), ('view_8', np.diag([-1, 1, -1, 1]))]:
                image = capture / (frame + '.png')
                Image.new('RGB', (128, 80), 'gray').save(image)
                media.append(str(image))
                write(capture / (frame + '.json'), {
                    'frame_id': frame, 'image': image.name, 'camera': {
                        'T_world_camera_usd': pose.tolist(), 'matrix_layout': 'usd_row_vectors'}})
            receipt = {'source_directory': folder, 'artifacts': list(capture.iterdir())}
            template = {'id': 'C21-T03'}
            slot = {'seed': 500, 'slot': 12}
            request = {'media': media, 'provenance': {}, 'evidence_row_id': 'pair-1',
                       'native_question': True, 'question_spec': {'difficulty': slot}}
            draft = dict(request)
            draft_native_question(draft, template, root, receipt)
            self.assertEqual(draft['question_spec']['difficulty'], slot)
            self.assertNotIn('answer', draft)
            params = draft['parameters']
            answer = rotation_choice(Capture(draft, root, receipt), params)
            choices = dict(option.split(': ', 1) for option in draft['question_spec']['options'])
            self.assertEqual({key: json.loads(text) for key, text in choices.items()}, params['rotations'])
            self.assertEqual(params['rotations'][answer['choice_id']], np.diag([-1, 1, -1]).tolist())
            for change in ({'answer_selector': '/choice_id'}, {'parameters': {}},
                           {'media': [media[0], media[0]]}, {'oracle_version': 'unknown'},
                           {'provenance': {'derivation': {'oracle': 'unknown'}}}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    draft_native_question({**request, **change}, template, root, receipt)

    def test_repair_contract_offers_only_supported_drafts(self):
        from pipelines.benchmark.execution.production_stages import annotation_repair_contract

        contract = annotation_repair_contract(['C01-T01', 'C21-T01', 'C21-T03', 'C27-T03', 'C01-T02'])
        self.assertEqual(set(contract['native_questions']), {'C01-T01', 'C21-T01', 'C21-T03', 'C27-T03'})
        self.assertIn('C01-T02', contract['templates'])

    def test_metric_draft_excludes_occluded_centers(self):
        from unittest.mock import patch
        from capabilities.dataset_authoring.native_questions import _distance

        class Static:
            references = []

            def entities(self):
                return {key: {'kind': 'mesh'} for key in 'abc'}

        rows = [{'object_id': key, 'pixel': {'column': index * 30, 'row': 30}, 'status': 'visible'}
                for index, key in enumerate('abc')]
        with patch('capabilities.dataset_authoring.native_questions.center_projections', return_value=rows):
            rows[0]['status'] = 'occluded_or_outside_silhouette'
            parameters, question = _distance(Static())
            self.assertEqual([parameters['A'], parameters['B']], ['b', 'c'])
            self.assertEqual(question['marker_labels'], {'b': 'A', 'c': 'B'})
            rows[1]['status'] = 'outside_view'
            with self.assertRaisesRegex(ValueError, 'two depth-valid centers'):
                _distance(Static())
