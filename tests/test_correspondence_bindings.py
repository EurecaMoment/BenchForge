import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from PIL import Image

from capabilities.dataset_authoring.camera_publication import marker_layout, publish_certified_rgbd
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.native_questions import draft_native_question
from capabilities.dataset_authoring.stock_calibrated_views import _matrix_choice, rotation_choice
from capabilities.dataset_authoring.stock_object_views import bind_instance_markers, match_objects
from storage.artifacts import write


class CorrespondenceBindings(TestCase):
    def test_view_rosters_follow_their_own_marker_maps_on_creation_and_repair(self):
        from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query

        template = {'id': 'variant', 'base_template_id': 'C27-T03'}
        parameters = {'viewA': {'marker_entities': {'K': 'private1', 'Y': 'private2'}},
                      'viewB': {'markers': {'P': [22, 7], 'T': [80, 5]}}}
        spec = {'context': ['Source markers: Y, K.', 'Destination markers: P, K.', 'Keep the route.'],
                'conditions': ['View A markers: Q.', 'Use the same physical object.'],
                'options': ['Marker T', 'Marker P']}
        for _ in range(2):
            bind_frozen_public_query(template, parameters, spec)
            self.assertEqual(spec['context'], ['Source markers: Y, K.', 'Destination markers: P, T.', 'Keep the route.'])
            self.assertEqual(spec['conditions'], ['View A markers: K, Y.', 'Use the same physical object.'])
            self.assertEqual(spec['options'], ['Marker T', 'Marker P'])
        spec['options'][0] = 'Marker K'
        with self.assertRaisesRegex(ValueError, 'viewB.markers'):
            bind_frozen_public_query(template, parameters, spec)
        bind_frozen_public_query({**template, 'operator_program': {}}, parameters, spec)
        bind_frozen_public_query({'id': 'C27-T02'}, parameters, spec)

    def test_matching_rejects_answer_hints_and_updates_view_rosters(self):
        from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query

        template = {'id': 'variant', 'base_template_id': 'C27-T03'}
        parameters = {'viewA': {'markers': {'A': [10, 15], 'B': [40, 30]}},
                      'viewB': {'markers': {'C': [40, 15], 'D': [10, 30]}}}
        spec = {'context': ['Destination markers in View B: Q, T.']}
        bind_frozen_public_query(template, parameters, spec)
        self.assertEqual(spec['context'], ['Destination markers: C, D.'])
        for text in ('B should map to null.', 'A -> D', 'A matches C.',
                     'The object marked as A continues into Figure 2 where it is marked as C.'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'explicit marker'):
                bind_frozen_public_query(template, parameters, {'conditions': [text]})

    def test_matching_requires_recognizable_overlap_and_keeps_supported_surfaces(self):
        from types import SimpleNamespace
        from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
        from capabilities.dataset_authoring.stock_object_views import matching_candidates, matching_view_pair

        entities = {'wall': {'id': 'wall', 'size': [3, .1, 5]}, 'lamp': {}, 'box': {}}
        capture = SimpleNamespace(entities=lambda: entities)

        def view(**areas):
            return {'objects': [{'object_id': key, 'mask': {'area_px': area}} for key, area in areas.items()]}

        left = view(wall=50000, lamp=6000, box=3500)
        for right in (view(wall=30000), view(wall=30000, lamp=140), view(box=75)):
            with self.assertRaisesRegex(EvidenceDependencyError, 'overlapping view') as failure:
                matching_candidates(capture, left, right)
            self.assertEqual(failure.exception.dependency['kind'], 'shared_visible_landmark')
        source, target, landmarks = matching_candidates(capture, left, view(wall=40000, box=3200, lamp=150))
        self.assertEqual(source.keys() & target.keys(), {'wall', 'box'})
        self.assertEqual(landmarks, {'lamp', 'box'})
        capture.media = [view(wall=50000), view(box=3500), left]
        capture.view = capture.media.__getitem__
        self.assertEqual(matching_view_pair(capture), {'view_indices': [2, 1], 'shared_landmarks': ['box']})
        capture.media.pop()
        with self.assertRaises(EvidenceDependencyError) as failure:
            matching_view_pair(capture)
        self.assertEqual(failure.exception.dependency['checked_views'], 2)

    def test_native_matching_tries_separated_foreground_alternatives_before_background(self):
        from random import Random
        from types import SimpleNamespace
        from unittest.mock import patch

        from capabilities.dataset_authoring.native_questions import _correspondence

        with TemporaryDirectory() as folder:
            media = [Path(folder) / f'view_{index}.png' for index in range(2)]
            for path in media:
                Image.new('RGB', (240, 120)).save(path)
            points = {'pavement': [120, 80], 'box': [40, 60], 'lamp': [44, 61], 'tree': [160, 60]}
            rows = [{'object_id': key, 'mask': {'area_px': area}}
                    for key, area in zip(points, [12000, 1200, 900, 700])]
            capture = SimpleNamespace(media=media, entities=lambda: {key: {} for key in points},
                                      view=lambda _: {'objects': rows})

            def bind(_, request):
                name, desc = next(iter(request.items()))
                return {name: {'markers': {label: points[key] for label, key in desc['marker_entities'].items()}}}

            with patch('capabilities.dataset_authoring.native_questions.bind_instance_markers', bind):
                params, _ = _correspondence(capture, Random(2))
            for name in ('viewA', 'viewB'):
                self.assertCountEqual(params[name]['markers'].values(), [points['box'], points['tree']])

    def test_marker_layout_uses_free_sides_without_moving_measurement_points(self):
        markers = {'A': [60, 30], 'B': [60, 47], 'C': [60, 64]}
        _, placements = marker_layout((120, 96), markers)
        self.assertEqual({label: [x, y] for label, x, y, *_ in placements}, markers)
        for label, x, y, box, *_ in placements:
            if label == 'B':
                self.assertTrue(box[2] < x - 5 or box[0] > x + 5)
        self.assertIsNone(marker_layout((120, 96), {'A': [14, 19], 'B': [16, 20]}))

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
            legacy = {'objects': ['second', 'first'],
                      'viewA': {**bound['viewA'], 'index': 4},
                      'viewB': {**bound['viewB'], 'index': 7}}
            self.assertEqual(bind_instance_markers(source, legacy), {**bound, 'objects': ['B', 'A']})
            self.assertEqual(legacy['viewA']['index'], 4)
            unknown = {**legacy, 'objects': ['first', 'wrong']}
            with self.assertRaisesRegex(ValueError, 'source markers'):
                match_objects(source, bind_instance_markers(source, unknown))
            mixed = {**legacy, 'viewA': bound['viewA']}
            with self.assertRaisesRegex(ValueError, 'zero-based'):
                match_objects(source, bind_instance_markers(source, mixed))
            self.assertEqual(list(draft['parameters']['viewA']['markers']), ['A', 'B'])
            self.assertEqual(list(draft['parameters']['viewB']['markers']), ['C', 'D'])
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
            # A full resubmission can reference same-named images from an older ordering.
            expected = [Path(asset).read_bytes() for asset in record['assets']]
            for asset in record['assets']:
                with Image.open(asset) as overlay:
                    self.assertEqual(overlay.getpixel((63, 10)), (0, 255, 255))
                    self.assertEqual(overlay.getpixel((64, 10)), (0, 255, 255))
                    self.assertEqual(overlay.getpixel((10, 10)), (128, 128, 128))
            record['assets'].reverse()
            publish_certified_rgbd(record, {'id': 'variant', 'base_template_id': 'C27-T03'},
                                   root, receipt, root / 'revision', {})
            self.assertEqual(sum('Cyan outlines' in text for text in record['question_spec']['conditions']), 1)
            self.assertEqual([Path(asset).read_bytes() for asset in record['assets']], expected)
            self.assertEqual([ref['index'] for ref in record['question_spec']['observation_inputs']
                              if ref.get('role') == 'marker_image'], [0, 1])
            record['assets'] = []
            publish_certified_rgbd(record, {'id': 'C27-T03'}, root, receipt, root / 'recovered', {})
            self.assertEqual([Path(asset).read_bytes() for asset in record['assets']], expected)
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

    def test_single_view_drafts_use_native_labels_and_depth_verified_centers(self):
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters
        from capabilities.dataset_authoring.fixed_geometry import referring_pixel
        from capabilities.dataset_authoring.stock_calibrated_views import axis_members, validate_axis_depth_observability
        from capabilities.task_catalog.benchmark import all_templates

        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            image = capture / 'view_3.png'
            Image.new('RGB', (256, 128), 'gray').save(image)
            entities = {key: {'id': key, 'label': label, 'prim_path': '/' + key, 'current_center': [x, 0, -2]}
                        for key, label, x in [('left', 'Cabinet', -1), ('middle', 'Desk', 0), ('right', 'Plant', 1)]}
            write(capture / 'evidence.json', {'entities': entities})
            write(capture / 'view_3.json', {
                'frame_id': 'view_3', 'image': image.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'K': [[128, 0, 128.5], [0, 128, 64.5], [0, 0, 1]],
                           'pixel_center_offset_px': [.5, .5], 'matrix_layout': 'usd_row_vectors',
                           'T_world_camera_usd': np.eye(4).tolist()},
                'objects': [{'object_id': key, 'mask': {'area_px': 1024}} for key in entities],
                'instance_info': {'idToLabels': {str(i): '/' + key for i, key in enumerate(entities, 1)}}})
            mask = np.zeros((128, 256), np.uint16)
            for i in range(1, 4):
                mask[48:80, i * 64 - 16:i * 64 + 16] = i
            np.save(capture / 'view_3_instance.npy', mask)
            np.save(capture / 'view_3_valid.npy', np.ones(mask.shape, bool))
            np.save(capture / 'view_3_depth.npy', np.full(mask.shape, 2., dtype=np.float32))
            receipt = {'source_directory': folder, 'artifacts': list(capture.iterdir())}
            request = {'media': [str(image)], 'provenance': {}, 'evidence_row_id': 'row-1', 'native_question': True}
            templates = {t['id']: t for t in all_templates()}
            for tid in ('C14-T01', 'C24-T03'):
                draft = dict(request)
                draft_native_question(draft, templates[tid], root, receipt)
                prepare_parameters(templates[tid], draft, authored_options=True)
                params = draft['parameters']
                source = Capture(draft, root, receipt)
                if tid == 'C14-T01':
                    self.assertIn(params['referring'], draft['question_spec']['stem'])
                    selected = referring_pixel(source, params)['choice_id']
                    self.assertIn(selected, params['points'])
                else:
                    validate_axis_depth_observability(source, params)
                    self.assertEqual(len(axis_members(source, params)['ids']), 1)
                publish_certified_rgbd(draft, templates[tid], root, receipt, root / tid, {}, native_points=tid == 'C14-T01')
                roles = {ref['role'] for ref in draft['question_spec']['observation_inputs']}
                self.assertIn('marker_image', roles)
                if tid == 'C24-T03':
                    self.assertTrue({'depth', 'calibration'} <= roles)
                    from capabilities.dataset_authoring.camera_publication import (
                        AXIS_PIXELS, AXIS_SAMPLE_RULE, needs_axis_rebinding,
                    )
                    from capabilities.dataset_authoring.production import repaired_question_spec

                    spec = draft['question_spec']
                    legend = next(line for line in spec['context'] if line.startswith(AXIS_PIXELS))
                    self.assertFalse(needs_axis_rebinding(templates[tid], spec))
                    self.assertTrue(needs_axis_rebinding(templates[tid], {**spec, 'context': []}))
                    edited = repaired_question_spec(spec, {'context': ['Use the view.'], 'conditions': ['World frame.']})
                    self.assertIn(legend, edited['context'])
                    self.assertIn(AXIS_SAMPLE_RULE, edited['conditions'])
                    for patch in ({'context': [legend + ' invalid']}, {'observation_inputs': []},
                                  {'conditions': ['Compare 3x3 median depth.']}):
                        with self.assertRaises(ValueError):
                            repaired_question_spec(spec, patch)

                    # An externally drawn overlay cannot replace the measured coordinates.
                    marker = next(ref for ref in spec['observation_inputs'] if ref['role'] == 'marker_image')
                    draft['assets'][marker['index']] = str(image)
                    publish_certified_rgbd(draft, templates[tid], root, receipt, root / 'republish', {})
                    self.assertNotEqual(draft['assets'][marker['index']], str(image))
                    self.assertEqual(draft['question_spec']['context'].count(legend), 1)
            entities['middle']['label'] = entities['left']['label']
            write(capture / 'evidence.json', {'entities': entities})
            with self.assertRaisesRegex(ValueError, 'uniquely labeled'):
                draft_native_question(dict(request), templates['C14-T01'], root, receipt)
            mask[64, 64] = 0
            np.save(capture / 'view_3_instance.npy', mask)
            with self.assertRaisesRegex(ValueError, 'anchor and two'):
                draft_native_question(dict(request), templates['C24-T03'], root, receipt)
