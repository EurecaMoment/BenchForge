from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from PIL import Image

from capabilities.dataset_authoring.camera_publication import publish_certified_rgbd
from capabilities.dataset_authoring.evidence_contract import ReplayMismatch
from capabilities.dataset_authoring.question_controls import apply_public_control
from capabilities.dataset_authoring.question_writing import AUTHORING_SCHEMA
from capabilities.dataset_authoring.source_binding import (
    derive_source_answer, prepare_certified_answer, validate_source_binding,
)
from capabilities.evaluation.benchmark.delivery_quality import control_inputs
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.execution_support import center_inputs
from storage.artifacts import read, write


class CertifiedAuthoringTests(TestCase):
    def test_public_axis_lookup_checks_native_entity_and_relation(self):
        from unittest.mock import patch
        from capabilities.dataset_authoring import stock_calibrated_views as axis

        class Capture:
            def entities(self):
                return {'anchor': {'id': 'anchor', 'current_center': [0., 0., 0.]},
                        'target': {'id': 'target', 'current_center': [2., 0., 0.]}}

            def view(self, index):
                return {'objects': [{'object_id': identifier, 'mask': {'area_px': 8}}
                                    for identifier in self.entities()]}

        parameters = {'relation': {'anchor': 'anchor', 'signed_axis': '+X', 'epsilon_m': 1.0}}
        visible = [{'object_id': key, 'status': 'visible', 'pixel': {'column': index, 'row': 1}}
                   for index, key in enumerate(('anchor', 'target'))]
        with patch.object(axis, 'center_projections', return_value=visible), \
             patch.object(axis, 'camera_point', side_effect=([0., 0., 0.], [.5, 0., 0.])):
            with self.assertRaisesRegex(ValueError, 'different spatial relations for: target'):
                axis.validate_axis_depth_observability(Capture(), parameters)
        with patch.object(axis, 'center_projections', return_value=visible), \
             patch.object(axis, 'camera_point', side_effect=([0., 0., 0.], [1.5, 0., 0.])):
            axis.validate_axis_depth_observability(Capture(), parameters)
        visible[1]['status'] = 'occluded_or_outside_silhouette'
        with patch.object(axis, 'center_projections', return_value=visible):
            with self.assertRaisesRegex(ValueError, 'for: target'):
                axis.validate_axis_depth_observability(Capture(), parameters)

    def test_public_markers_require_visible_native_center_samples(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            rgb = capture / 'view_0.png'
            Image.new('RGB', (128, 80), 'gray').save(rgb)
            write(capture / 'view_0.json', {
                'frame_id': 'view_0', 'image': rgb.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'K': [[64, 0, 64.5], [0, 64, 40.5], [0, 0, 1]],
                           'pixel_center_offset_px': [.5, .5],
                           'T_world_camera_usd': np.eye(4).tolist(), 'matrix_layout': 'usd_row_vectors'},
                'instance_info': {'idToLabels': {'1': '/World/Scene/Objects/A', '2': '/World/Scene/Objects/B'}},
            })
            write(capture / 'evidence.json', {'entities': {
                'A': {'id': 'A', 'current_center': [-1, 0, -2]},
                'B': {'id': 'B', 'current_center': [1, 0, -2]}}})
            np.save(capture / 'view_0_depth.npy', np.full((80, 128), 1.7, dtype=np.float32))
            np.save(capture / 'view_0_valid.npy', np.ones((80, 128), bool))
            instance = np.ones((80, 128), np.uint16)
            instance[:, 64:] = 2
            np.save(capture / 'view_0_instance.npy', instance)
            parameters = {'A': 'A', 'B': 'B', 'media': 'Figure 1'}
            record = {'parameters': parameters, 'media': [str(rgb)], 'provenance': {},
                      'question_spec': {'schema': AUTHORING_SCHEMA, 'stem': 'What is the distance from A to B?',
                                        'context': [], 'conditions': ['Measure center to center.'],
                                        'response': 'Give a distance in metres.', 'media_labels': ['Figure 1'],
                                        'options': [], 'parameter_bindings': parameters}}
            receipt = {'source_directory': str(root), 'artifacts': [str(path) for path in capture.iterdir()]}
            bound = dict(record)
            deps = publish_certified_rgbd(bound, {'id': 'C01-T01'}, root, receipt, root / 'public', {})
            self.assertIn(capture / 'view_0_instance.npy', deps)
            overlay = next(ref for ref in bound['question_spec']['observation_inputs']
                           if ref.get('role') == 'marker_image')
            with Image.open(bound['assets'][overlay['index']]) as image:
                for x in [32, 96]:
                    self.assertEqual(image.getpixel((x, 40)), (128, 128, 128))
                    self.assertEqual(image.getpixel((x + 4, 40)), (255, 255, 255))
            aliased = {**record, 'question_spec': {**record['question_spec'],
                'stem': 'What is the distance from cart to workbench?',
                'marker_labels': {'A': 'cart', 'B': 'workbench'}}}
            publish_certified_rgbd(aliased, {'id': 'C01-T01'}, root, receipt, root / 'aliased', {})
            self.assertIn('marker_image', [ref.get('role') for ref in aliased['question_spec']['observation_inputs']])
            relation = {**record, 'question_spec': {**record['question_spec'],
                'stem': 'Which world axis describes cart relative to workbench?',
                'marker_labels': {'A': 'cart', 'B': 'workbench'}}}
            publish_certified_rgbd(relation, {'id': 'C24-T01'}, root, receipt, root / 'relation', {})
            self.assertEqual(sum(ref.get('role') == 'marker_image'
                                 for ref in relation['question_spec']['observation_inputs']), 1)
            request = {**record, 'question_spec': {**record['question_spec'],
                'marker_labels': {'A': 'A', 'B': 'B'}, 'observation_inputs': [
                    {'source': 'media', 'index': 0, 'label': 'Figure 1', 'representation': 'image', 'role': 'rgb'},
                    {'source': 'assets', 'index': 0, 'label': 'Centers', 'representation': 'image', 'role': 'marker_image'}]}}
            publish_certified_rgbd(request, {'id': 'C01-T01'}, root, receipt, root / 'derived', {})
            self.assertEqual(sum(ref.get('role') == 'marker_image'
                                 for ref in request['question_spec']['observation_inputs']), 1)
            dangling = {**record, 'question_spec': {**record['question_spec'], 'observation_inputs': [
                {'source': 'assets', 'index': 3, 'label': 'Overlay', 'representation': 'image', 'role': 'marker_image'}]}}
            with self.assertRaisesRegex(ValueError, 'No marker asset is bound'):
                publish_certified_rgbd(dangling, {'id': 'C24-T01'}, root, receipt, root / 'missing', {})
            invalid = {**record, 'question_spec': {**record['question_spec'],
                'marker_labels': {'A': 'cart', 'B': 'cart'}}}
            with self.assertRaisesRegex(ValueError, 'distinct short names'):
                publish_certified_rgbd(invalid, {'id': 'C01-T01'}, root, receipt, root / 'invalid', {})
            instance[40, 96] = 1
            np.save(capture / 'view_0_instance.npy', instance)
            publish_certified_rgbd(record, {'id': 'C01-T01'}, root, receipt, root / 'occluded', {})
            self.assertNotIn('marker_image', [ref.get('role') for ref in record['question_spec']['observation_inputs']])

    def test_center_operands_reproduce_world_direction_and_distance_from_public_files(self):
        import json
        from capabilities.dataset_authoring.fixed_native import dominant_direction
        from capabilities.dataset_authoring.measurement_publication import CENTER_RULE, CENTER_TABLE
        from capabilities.dataset_authoring.production import repaired_question_spec

        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            rgb = capture / 'view_0.png'
            Image.new('RGB', (160, 96), 'gray').save(rgb)
            write(capture / 'view_0.json', {
                'frame_id': 'view_0', 'image': rgb.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'K': [[96, 0, 80.5], [0, 96, 48.5], [0, 0, 1]],
                           'pixel_center_offset_px': [.5, .5], 'matrix_layout': 'usd_row_vectors',
                           'T_world_camera_usd': np.eye(4).tolist()},
                'instance_info': {'idToLabels': {'1': '/World/Scene/Objects/desk',
                                                 '2': '/World/Scene/Objects/seat'}}})
            centers = {'desk': [-.51, 0, -2], 'seat': [.72, 0, -4]}
            write(capture / 'evidence.json', {'entities': {
                key: {'id': key, 'current_center': value} for key, value in centers.items()}})
            np.save(capture / 'view_0_depth.npy', np.full((96, 160), 1.7, dtype=np.float32))
            np.save(capture / 'view_0_valid.npy', np.ones((96, 160), bool))
            instance = np.ones((96, 160), np.uint16)
            instance[:, 80:] = 2
            np.save(capture / 'view_0_instance.npy', instance)
            receipt = {'source_directory': folder, 'artifacts': list(capture.iterdir())}
            for tid in ('C01-T01', 'C24-T01', 'C32-T01'):
                params = {'A': 'desk', 'B': 'seat'}
                spec = {'stem': 'Compare J relative to K.', 'context': [], 'conditions': ['Use the centers.'],
                        'response': 'Give the requested measurement.', 'media_labels': ['Figure 1'],
                        'marker_labels': {'desk': 'J', 'seat': 'K'}, 'options': [], 'parameter_bindings': params}
                record = {'parameters': params, 'media': [str(rgb)], 'question_spec': spec}
                publish_certified_rgbd(record, {'id': tid}, root, receipt, root / tid, {})
                public = record['question_spec']
                table = next(line for line in public['context'] if line.startswith(CENTER_TABLE))
                rows = json.loads(table.removeprefix(CENTER_TABLE))
                files = {ref['role']: Path(record['assets'][ref['index']])
                         for ref in public['observation_inputs'] if ref['source'] == 'assets'}
                card = read(files['calibration'])
                with Image.open(files['depth']) as raster:
                    def delta(correct):
                        points = []
                        for label in ('J', 'K'):
                            x, y, du, dv, dz = rows[label]
                            u, v = [x + correct * du, y + correct * dv] + np.array(card['pixel_center_offset_px'])
                            z = raster.getpixel((x, y)) + correct * dz
                            points.append(z * np.linalg.solve(card['K'], [u, v, 1]))
                        return points[0] - points[1]

                    expected = np.subtract(centers['desk'], centers['seat'])
                    self.assertAlmostEqual(np.linalg.norm(delta(True)), np.linalg.norm(expected))
                    self.assertNotAlmostEqual(np.linalg.norm(delta(False)), np.linalg.norm(expected))
                    if tid != 'C01-T01':
                        axes = (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z'))
                        rotation = np.asarray(card['camera_rotation_to_world_3x3'])
                        self.assertEqual(dominant_direction(rotation @ delta(False), axes), {'label': '-X'})
                        self.assertEqual(dominant_direction(rotation @ delta(True), axes), {'label': '+Z'})
                revised = repaired_question_spec(public, {'context': [], 'conditions': ['Revised wording.']})
                self.assertIn(table, revised['context'])
                self.assertIn(CENTER_RULE, revised['conditions'])
                with self.assertRaisesRegex(ValueError, 'frozen pixel'):
                    repaired_question_spec(public, {'context': [table + ' changed']})
                with self.assertRaisesRegex(ValueError, 'Retain'):
                    repaired_question_spec(public, {'observation_inputs': []})

    def test_native_depth_is_generated_for_the_same_rgb_with_no_answer_fields(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            rgb = capture / 'view_0.png'
            Image.new('RGB', (3, 2)).save(rgb)
            write(capture / 'view_0.json', {
                'frame_id': 'view_0', 'image': rgb.name, 'depth_kind': 'optical_axis_z_m',
                'camera': {'K': [[2, 0, 1], [0, 2, 1], [0, 0, 1]], 'pixel_center_offset_px': [.5, .5]},
            })
            np.save(capture / 'view_0_depth.npy', np.array([[1.25, 2.5, 3], [4, 5, np.inf]], np.float32))
            np.save(capture / 'view_0_valid.npy', np.array([[1, 1, 0], [1, 1, 1]], bool))
            parameters = {'A': 'a', 'B': 'b', 'media': 'Figure 1'}
            record = {'parameters': parameters, 'media': [str(rgb)], 'provenance': {},
                      'provided_information': ['An attached depth image and calibration'],
                      'question_spec': {'schema': AUTHORING_SCHEMA, 'stem': 'What is the distance?',
                                        'context': [], 'conditions': ['Measure from center to center.'], 'response': 'Give a distance in metres.',
                                        'media_labels': ['Figure 1'], 'options': [], 'parameter_bindings': parameters,
                                        'image_display': {'evaluation': [
                                            {'source': 'media', 'index': 0, 'label': 'Figure 1'}]}}}
            receipt = {'source_directory': str(root), 'artifacts': [str(path) for path in capture.iterdir()]}
            dependencies = publish_certified_rgbd(record, {'id': 'C01-T01'}, root, receipt, root / 'public', {})
            references = record['question_spec']['observation_inputs']
            self.assertEqual([ref['role'] for ref in references], ['rgb', 'calibration', 'depth'])
            calibration, depth = map(Path, record['assets'])
            self.assertEqual(read(calibration)['image_size'], [3, 2])
            self.assertNotIn('entities', read(calibration))
            with Image.open(depth) as image:
                np.testing.assert_array_equal(np.asarray(image), [[1.25, 2.5, 0], [4, 5, 0]])
            self.assertIn(capture / 'view_0_depth.npy', dependencies)
            self.assertEqual(record['question_spec']['image_display']['evaluation'][-1]['source'], 'assets')
            for key, value in [('image_size', [30, 20]), ('pixel_center_offset_px', [0, 0])]:
                stale = root / 'calibration.json'
                write(stale, {**read(calibration), key: value})
                corrected = {**record, 'assets': [str(stale), str(depth)]}
                publish_certified_rgbd(corrected, {'id': 'C01-T01'}, root, receipt, root / key, {})
                self.assertEqual(read(Path(corrected['assets'][0])), read(calibration))
            raw = root / 'depth_mm.png'
            Image.fromarray(np.array([[1250, 2500, 0], [4000, 5000, 0]], np.uint16)).save(raw)
            legacy_assets = [str(calibration), str(raw)]
            legacy_references = [references[0], references[1], {**references[2], 'label': 'Depth in millimetres'}]
            legacy_spec = {**record['question_spec'], 'observation_inputs': legacy_references}
            legacy_spec.pop('image_display')
            repaired = {**record, 'assets': legacy_assets, 'question_spec': legacy_spec}
            publish_certified_rgbd(repaired, {'id': 'C01-T01'}, root, receipt, root / 'corrected', {})
            self.assertEqual(repaired['assets'][1], str(raw))
            self.assertEqual(read(Path(repaired['assets'][0]))['depth_unit'], 'mm')
            self.assertIn('0.001', read(Path(repaired['assets'][0]))['depth_convention'])
            self.assertEqual(read(calibration)['depth_unit'], 'm')
            wrong = root / 'depth_wrong_frame.tiff'
            Image.fromarray(np.array([[2.5, 1.25, 0], [4, 5, 0]], np.float32)).save(wrong)
            wrong_asset = {**record, 'assets': [str(calibration), str(wrong)]}
            with self.assertRaisesRegex(ValueError, 'does not match the certified RGB frame'):
                publish_certified_rgbd(wrong_asset, {'id': 'C01-T01'}, root, receipt, root / 'wrong-frame', {})
            extra_reference = {**references[-1], 'index': 2, 'label': 'A second supplied depth image'}
            wrong_extra = {**record, 'assets': [str(calibration), str(depth), str(wrong)],
                           'question_spec': {**legacy_spec, 'observation_inputs': [*references, extra_reference]}}
            with self.assertRaisesRegex(ValueError, 'does not match the certified RGB frame'):
                publish_certified_rgbd(wrong_extra, {'id': 'C01-T01'}, root, receipt, root / 'wrong-extra', {})
            with self.assertRaisesRegex(ValueError, 'matching native depth'):
                publish_certified_rgbd({**record, 'assets': [], 'question_spec': {
                    **record['question_spec'], 'observation_inputs': [references[0]],
                    'image_display': {'evaluation': record['question_spec']['image_display']['evaluation'][:1]}
                }}, {'id': 'C01-T01'}, root, {**receipt, 'artifacts': [
                    path for path in receipt['artifacts'] if not path.endswith('_depth.npy')]}, root / 'bad', {})

    def test_calibration_claim_checks_the_visible_fields_of_the_frozen_packet(self):
        from capabilities.dataset_authoring.production import validate_visible_input_claims

        pose = np.eye(4).tolist()
        input_ref = {'source': 'assets', 'index': 0, 'representation': 'public_json', 'role': 'calibration'}
        bundle = [(input_ref, Path('calibration.json'), {'K': np.eye(3).tolist(), 'image_size': [3, 2],
                  'T_reference_camera_optical': pose,
                  'projected_objects': [{'pixel_uv': [1, 2], 'axial_depth_m': 1.25}]}, [])]
        presentation = {'stem': 'What is the center distance?', 'context': [],
                        'conditions': ['The public calibration card provides T_reference_camera_optical, '
                                       'and each published point has pixel_uv and axial_depth_m.']}
        row = {'template_id': 'C01-T01', 'question_presentation': presentation, 'media': []}
        with self.assertRaisesRegex(ValueError, 'T_reference_camera_optical, axial_depth_m, pixel_uv'):
            validate_visible_input_claims(row, Path, bundles=bundle)
        validate_visible_input_claims({**row, 'template_id': 'C27-T01'}, Path, bundles=bundle)
        validate_visible_input_claims({**row, 'question_presentation': {
            **presentation, 'conditions': ['Use the supplied depth and calibration to reason about the image.']
        }}, Path, bundles=[*bundle, ({'representation': 'image', 'label': 'Depth'},
                                   Path('depth.png'), None, [])])

    def test_multiview_count_uses_the_same_public_candidate_population(self):
        from capabilities.dataset_authoring.stock_object_views import bind_view_count_population, count_views

        class Capture:
            def entities(self):
                return {name: {'id': name, 'kind': 'mesh'} for name in ('desk', 'chair', 'bin')}

            def view(self, index):
                objects = [('desk', 'chair'), ('desk', 'bin')][index]
                return {'objects': [{'object_id': name, 'mask': {'area_px': 12}} for name in objects]}

        scoped = {'views': [0, 1], 'condition': {'category': 'mesh'}, 'candidates': ['desk', 'chair']}
        whole = {key: value for key, value in scoped.items() if key != 'candidates'}
        spec = {'stem': 'How many of the listed candidate objects are visible?',
                'context': [], 'conditions': []}
        bind_view_count_population(scoped, spec)
        bind_view_count_population(scoped, spec)
        self.assertEqual(spec['context'], ['Eligible object IDs for this count: desk, chair.'])
        self.assertEqual(count_views(Capture(), scoped), {'value': 2})
        self.assertEqual(count_views(Capture(), whole), {'value': 3})
        with self.assertRaisesRegex(ValueError, 'stem asks about the entire scene'):
            bind_view_count_population(scoped, {
                'stem': 'Count every distinct persistent scene object visible in either view.',
                'context': [], 'conditions': [],
            })
        with self.assertRaisesRegex(ValueError, 'parameters.candidates'):
            bind_view_count_population(whole, spec)
        with self.assertRaisesRegex(ValueError, 'persistent object'):
            count_views(Capture(), {**scoped, 'candidates': ['unknown']})

    def test_model_visible_metadata_claims_match_the_effective_observations(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from PIL import Image
        from capabilities.dataset_authoring.observation_inputs import require_claimed_rgbd

        presentation = {'stem': 'Compare the marked points.', 'context': [], 'conditions': []}
        provided = {'model_visible': ['RGB view attachment (Figure 1)'],
                    'verifier_private': 'A calibration file remains private.'}
        with TemporaryDirectory() as directory:
            depth = Path(directory) / 'depth.tiff'
            Image.new('I;16', (2, 2), 1).save(depth)
            projected_depth = ({'source': 'assets', 'representation': 'image', 'role': 'depth',
                                'label': 'Depth image'}, depth, None, ())
            with self.assertRaisesRegex(ValueError, 'missing from evaluation: RGB image'):
                require_claimed_rgbd(presentation, [projected_depth], provided)
        projected_rgb = ({'source': 'media', 'representation': 'image', 'role': 'rgb',
                          'label': 'Figure 1'}, Path('rgb.png'), None, ())
        require_claimed_rgbd(presentation, [projected_rgb], provided)
        provided = {'model_visible': ['Published camera calibration'], 'verifier_private': 'RGB image'}
        with self.assertRaisesRegex(ValueError, 'missing from evaluation: calibration'):
            require_claimed_rgbd(presentation, [projected_rgb], provided)

    def test_camera_pose_claim_respects_the_actual_public_calibration(self):
        from capabilities.dataset_authoring.production import validate_visible_input_claims

        reference = {'representation': 'public_json', 'role': 'calibration'}
        data = {'K': np.eye(3).tolist(), 'image_size': [3, 2],
                'T_world_camera_usd': np.eye(4).tolist()}
        bundles = [(reference, Path('calibration.json'), data, [])]
        row = {'template_id': 'C01-T01', 'media': [],
               'question_presentation': {'stem': 'Measure the distance.', 'context': [], 'conditions': []},
               'provided_information': ['Camera calibration card: intrinsics K, depth convention, units, camera pose.']}
        with self.assertRaisesRegex(ValueError, 'claimed fields: camera pose'):
            validate_visible_input_claims(row, Path, bundles=bundles)
        validate_visible_input_claims({**row, 'template_id': 'C27-T01'}, Path, bundles=bundles)
        validate_visible_input_claims({**row, 'provided_information': [
            'The distance is invariant under changes of camera pose.',
        ]}, Path, bundles=bundles)

    def test_replay_matches_the_declared_translation_object_encoding(self):
        from capabilities.dataset_authoring.fixed_temporal import moves_between

        start, end = np.array([0., 0., 0.]), np.array([0., -.5, .25])
        spec = {'step_m': .25, 'actions': [{'action': 'translate', 'delta_m': [.25, 0., 0.]}],
                'action_schema': {'action': 'translate', 'delta_m': 'signed world XYZ translation'}}
        expected = [{'action': 'translate', 'delta_m': [0., -.25, 0.]},
                    {'action': 'translate', 'delta_m': [0., -.25, 0.]},
                    {'action': 'translate', 'delta_m': [0., 0., .25]}]
        self.assertEqual(moves_between(start, end, spec), expected)
        self.assertEqual(moves_between(start, end, {'step_m': .25, 'actions': {'y-': 'south', 'z+': 'up'}}),
                         [{'action': 'south'}, {'action': 'south'}, {'action': 'up'}])
        with self.assertRaisesRegex(ValueError, 'single signed axis'):
            moves_between(start, end, {**spec, 'actions': [{'action': 'translate', 'delta_m': [.25, .25, 0.]}]})

    def test_point_bindings_preserve_the_declared_pixel_roles(self):
        from copy import deepcopy
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters

        template = next(row for row in all_templates() if row['id'] == 'C27-T01')
        parameters = {'viewA': 0, 'viewB': 1, 'point': {'object_id': 'a', 'pixel': [1, 2]},
                      'markers': ['P', 'Q']}
        xyz = {'P': [3, 4], 'Q': [5, 6]}
        record = {'parameters': parameters, 'question_spec': {'parameter_bindings': parameters},
                  'provenance': {'derivation': {'oracle': 'c27-t01/v1',
                                                'inputs': {'point': [1, 2], 'markers': xyz}}}}
        normalized = deepcopy(record)
        changes = prepare_parameters(template, normalized)
        self.assertIn('markers', changes)
        self.assertEqual(normalized['parameters']['point'], [1, 2])
        self.assertEqual(normalized['parameters']['markers'], xyz)
        self.assertEqual(normalized['parameters'], normalized['question_spec']['parameter_bindings'])
        self.assertEqual(prepare_parameters(template, normalized), [])
        record['provenance']['derivation']['inputs']['markers'] = {'P': [3, 4], 'X': [5, 6]}
        with self.assertRaisesRegex(ValueError, 'candidate marker ID'):
            prepare_parameters(template, record)

    def test_ranked_candidates_use_the_public_anchor_and_the_entire_declared_set(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'capture' / 'evidence.json'
            write(source, {'entities': {
                key: {'id': key, 'current_center': [position, 0, 0]}
                for key, position in {'anchor': 0, 'a': 10, 'b': 1, 'c': 3}.items()
            }})
            receipt = {'source_directory': str(root), 'artifacts': [str(source)]}
            template = next(row for row in all_templates() if row['id'] == 'C04-T02')
            parameters = {'anchor': 'anchor', 'objects': ['a', 'b', 'c']}
            record = {'parameters': parameters, 'provenance': {}}
            self.assertTrue(prepare_certified_answer(record, template, root, receipt))
            # Existing authoring can encode the anchor separately. Its result
            # still needs to rank all three public candidates.
            record['provenance']['derivation']['inputs'] = {
                'anchor': center_inputs(source, ['anchor'])[0], 'objects': center_inputs(source, ['a', 'b', 'c'])}
            answer, dependencies = derive_source_answer(template, record, root, receipt)
            self.assertEqual(answer, {'sequence': ['b', 'c', 'a']})
            self.assertEqual(dependencies, {source})
            with self.assertRaises(ReplayMismatch):
                validate_source_binding(template, record, root, receipt, {'sequence': ['c', 'b']})

    def test_controls_join_a_sibling_shard_and_certify_an_independent_permutation(self):
        tid = 'C24-T01'
        template = next(row for row in all_templates() if row['id'] == tid)
        with TemporaryDirectory() as folder:
            root = Path(folder)

            def item(name, first, answer):
                question = {'item_id': name, 'template_id': tid}
                record = {**question, 'parameters': {'A': first, 'B': 'stationary'},
                          'provenance': {'task_id': 'scene', 'revision': 0, 'path': 'source.json'},
                          'question_spec': {'options': ['+X', '-X', '+Y', '-Y']}}
                gold = {**question, 'answer': {'label': answer}, 'parameters': record['parameters'],
                        'quality_input': {'record': record, 'base': str(root / name)}}
                return question, gold

            primary, gold = item('baseline', 'right', '+X')
            sibling, contrast = item('sibling', 'left', '-X')
            answers = {row['item_id']: row for row in (gold, contrast)}
            projections = {}
            variants, bases = control_inputs(root, [primary], answers, {tid: template}, {}, {},
                                             projections=projections, candidate_questions=(sibling,))
            pair = variants[primary['item_id']]
            self.assertEqual(pair['changed']['item_id'], 'sibling')
            self.assertEqual(bases['baseline']['changed'], root / 'sibling')
            invariant = apply_public_control(pair['invariant'], template, projections['baseline']['invariant'])
            self.assertEqual(invariant['question_spec']['options'], ['-Y', '+Y', '-X', '+X'])
            self.assertEqual(pair['invariant']['question_spec']['options'], ['+X', '-X', '+Y', '-Y'])
            self.assertEqual(invariant['parameters'], gold['parameters'])


    def test_public_arithmetic_control_pairs_hold_only_one_parameter_out(self):
        from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
        from capabilities.dataset_authoring.question_controls import projected_controls
        from capabilities.dataset_authoring.question_writing import validate_spec

        templates = {template['id']: template for template in all_templates()}
        for template_id, parameters in (
            ('C10-T01', {'width': .501, 'opening': .9, 'margin': .05}),
            ('C10-T01', {'width': 2., 'opening': 1., 'margin': 0.}),
            ('C61-T01', {'container_size': [12, 12, 12], 'box_size': [3, 3, 3]}),
            ('C64-T01', {'length': 4., 'step': 1.}),
        ):
            with self.subTest(template=template_id, parameters=parameters):
                template = templates[template_id]
                program = PUBLIC_PROGRAMS[template_id]
                record = {'parameters': parameters, 'provenance': {}, 'media': ['baseline.png'],
                          'question_spec': {'stem': 'Use the original amounts.', 'context': [],
                                            'conditions': ['Use the original amounts.'], 'response': 'Answer.',
                                            'options': [], 'media_labels': ['Reference scene'],
                                            'parameter_bindings': parameters}}
                gold = {'parameters': parameters, 'answer': program(parameters),
                        'quality_input': {'record': record}}
                variants = {}
                for trial in projected_controls(gold, template):
                    variants.setdefault(trial[0], trial)
                self.assertEqual(set(variants), {'changed', 'invariant'})
                for role, projection in variants.items():
                    controlled = apply_public_control(record, template, projection)
                    self.assertEqual(controlled['media'], record['media'])
                    changed_fields = {key for key, value in parameters.items()
                                      if controlled['parameters'][key] != value}
                    self.assertEqual(changed_fields, {projection[1]})
                    self.assertEqual(program(controlled['parameters']) == gold['answer'], role == 'invariant')
                    self.assertNotIn('original amounts', controlled['question_spec']['stem'])
                    self.assertIn('hypothetical', controlled['question_spec']['context'][0])
                    validate_spec(controlled['question_spec'], controlled['parameters'], 1)


    def test_public_provenance_caption_is_normalized_without_allowing_a_revealed_answer(self):
        from capabilities.dataset_authoring.question_writing import validate_spec

        view = {'source': 'media', 'index': 0, 'label': 'Figure 1: accepted scene view'}
        reading = {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Sensor readings'}
        authored = {'stem': 'Which marker is closer?', 'context': [], 'options': ['P', 'Q'],
                    'conditions': ['Use the camera frame.'], 'response': 'Return one choice.',
                    'parameter_bindings': {}, 'image_display': {'evaluation': [view]},
                    'observation_inputs': [{**view, 'representation': 'image'}, reading]}
        result = validate_spec(authored, {}, 1, ['sensor.json'])
        bad = {**authored, 'image_display': {'evaluation': [{**view, 'index': 1}]}}
        with self.assertRaisesRegex(ValueError, r'image_display.evaluation\[0\].index.*0 to 0 within media'):
            validate_spec(bad, {}, 1, ['sensor.json'])
        public = 'Figure 1: scene view'
        self.assertEqual(result['media_labels'], [public])
        self.assertEqual(result['image_display']['evaluation'][0]['label'], public)
        self.assertEqual(result['observation_inputs'][0]['label'], public)
        self.assertEqual(view['label'], 'Figure 1: accepted scene view')
        leaked = {**reading, 'label': 'The answer is P.'}
        with self.assertRaisesRegex(ValueError, 'direct answer disclosure'):
            validate_spec({**authored, 'observation_inputs': [authored['observation_inputs'][0], leaked]},
                          {}, 1, ['sensor.json'])
        with self.assertRaisesRegex(ValueError, 'answer margin'):
            validate_spec({**authored, 'conditions': ['The difference is much larger than the other gaps.']},
                          {}, 1, ['sensor.json'])

    def test_typed_observations_may_extend_existing_captions_for_identical_images(self):
        from capabilities.dataset_authoring.question_writing import validate_spec

        display = [{'source': 'media', 'index': 0, 'label': 'Figure 1: Scene'},
                   {'source': 'media', 'index': 1, 'label': 'Figure 2: Markers'}]
        refs = [{**entry, 'representation': 'image'} for entry in display]
        refs[1]['label'] += ' with identifier labels'
        authored = {'stem': 'What is the distance?', 'conditions': ['Measure in metres.'],
                    'response': 'Return a value.', 'context': [], 'options': [],
                    'media_labels': ['Figure 1', 'Figure 2'], 'parameter_bindings': {},
                    'image_display': {'evaluation': display}, 'observation_inputs': refs}
        presentation = validate_spec(authored, {}, 2)
        expected = [{k: ref[k] for k in ('source', 'index', 'label')} for ref in refs]
        self.assertEqual(presentation['image_display']['evaluation'], expected)
        with self.assertRaisesRegex(ValueError, 'order and labels'):
            validate_spec({**authored, 'observation_inputs': list(reversed(refs))}, {}, 2)
        with self.assertRaisesRegex(ValueError, 'order and labels'):
            validate_spec({**authored, 'observation_inputs': [refs[0], {**refs[1], 'label': 'Figure 3'}]}, {}, 2)


    def test_typed_packet_projects_primary_captions_and_explicit_supporting_images(self):
        from capabilities.dataset_authoring.question_writing import validate_spec

        primary = {'source': 'assets', 'index': 0, 'label': 'Figure 1: Marked view'}
        base = {'source': 'media', 'index': 0, 'label': 'Unmarked base image'}
        depth = {'source': 'assets', 'index': 1, 'label': 'Registered depth map'}
        references = [{**item, 'representation': 'image'} for item in (base, depth, primary)]
        spec = {'stem': 'What is the distance in Figure 1?', 'response': 'Return the distance.',
                'context': [], 'conditions': ['Use metres.'], 'options': [], 'media_labels': ['Base'],
                'parameter_bindings': {}, 'observation_inputs': references,
                'image_display': {'evaluation': [primary, primary]}}
        assets = ['marked.png', 'depth.png']
        projected = validate_spec(spec, {}, 1, assets)
        self.assertEqual(projected['image_display']['evaluation'], [base, depth, primary])
        self.assertEqual(projected['observation_inputs'], references)
        with self.assertRaisesRegex(ValueError, 'order and labels'):
            validate_spec({**spec, 'image_display': {'evaluation': [primary], 'related': [depth]}},
                          {}, 1, assets)
        with self.assertRaisesRegex(ValueError, 'order and labels'):
            validate_spec({**spec, 'image_display': {'evaluation': [primary, base]}}, {}, 1, assets)

    def test_typed_captions_bind_media_without_duplicating_attachment_labels(self):
        from capabilities.dataset_authoring.collection_recovery import prepare_parameters
        from capabilities.dataset_authoring.question_writing import validate_spec

        refs = [
            {'source': 'assets', 'index': 0, 'label': 'Marked image', 'representation': 'image'},
            {'source': 'media', 'index': 0, 'label': 'Original view', 'representation': 'image'},
        ]
        spec = {'stem': 'What is the distance?', 'response': 'Return a distance.', 'context': [],
                'conditions': ['Use metres.'], 'options': [], 'observation_inputs': refs}
        row = {'media': ['capture.png'], 'question_spec': spec}
        prepare_parameters({'id': 'C01-T01', 'parameters': [{'name': 'media'}]}, row)
        self.assertEqual(row['parameters'], {'media': 'Original view'})
        assets = ['marked.png']
        for fields in ({}, {'media_labels': ['Marked image', 'Original view']}):
            presentation = validate_spec({**spec, **fields}, row['parameters'], 1, assets)
            self.assertEqual(presentation['media_labels'], ['Original view'])
            self.assertEqual(presentation['observation_inputs'], refs)
        with self.assertRaisesRegex(ValueError, 'media_labels'):
            validate_spec({**spec, 'observation_inputs': refs[:1]}, row['parameters'], 1, assets)
        with self.assertRaisesRegex(ValueError, 'out of range'):
            validate_spec({**spec, 'observation_inputs': [{**refs[0], 'index': 5}, refs[1]]},
                          row['parameters'], 1, assets)

    def test_public_weighted_route_data_matches_the_solver_without_exposing_the_key(self):
        import json

        from capabilities.dataset_authoring.stock_route_variants import (
            minimum_cost_route, route_presentation, weighted_route_context,
        )
        parameters = {'map': {'nodes': ['a', 'b', 'c'], 'edges_directed': [['a', 'b'], ['b', 'c'], ['a', 'c']],
                              'private_note': 'private reference'},
                      'costs': [['a', 'b', 1], ['b', 'c', 2], ['a', 'c', 4]], 'start': 'a', 'goal': 'c',
                      'routes': {'short': ['a', 'b', 'c'], 'direct': ['a', 'c']}}
        public = weighted_route_context(parameters)
        self.assertEqual(route_presentation('C53-T02', parameters)['context'], [public])
        self.assertNotIn('private reference', public)
        facts = json.loads(public[public.index('{'):])
        self.assertEqual(set(facts), {'start', 'goal', 'nodes', 'moves'})
        self.assertEqual(facts['moves'], [['a', 'b', 1], ['a', 'c', 4], ['b', 'c', 2]])
        self.assertEqual(minimum_cost_route(parameters), {'choice_id': 'short'})

    def test_route_controls_can_change_a_candidate_on_a_single_corridor(self):
        from capabilities.dataset_authoring.fixed_constraints import grid_route, route_candidate_trials

        parameters = {'map': {'nodes': ['a', 'b', 'c'], 'edges_undirected': [['a', 'b'], ['b', 'c']]},
                      'start': 'a', 'goal': 'c', 'routes': {'A': ['a', 'b', 'c'], 'B': ['a', 'c']}}
        self.assertEqual(grid_route(parameters), {'choice_id': 'A'})
        routes, = route_candidate_trials(parameters)
        self.assertEqual(routes['B'], ['a', 'b', 'a', 'b', 'c'])
        self.assertEqual(grid_route({**parameters, 'routes': routes}), {'choice_id': 'B'})

    def test_native_controls_keep_views_and_change_only_the_registered_query(self):
        from capabilities.dataset_authoring.question_controls import native_control_trials

        templates = {template['id']: template for template in all_templates()}
        for tid, parameters, field in (
            ('C11-T01', {'anchor': 'desk', 'radius': 1.1, 'counting_set': ['cup', 'chair']}, 'count_radius'),
            ('C25-T01', {'A': 'chair', 'B': 'desk', 'C': 'sofa'}, 'observer_roles'),
            ('C55-T01', {'A': 'chair', 'B': 'desk', 'turn': 15}, 'camera_yaw'),
        ):
            with self.subTest(tid=tid):
                template = templates[tid]
                record = {'parameters': parameters, 'provenance': {'task_id': 'accepted'},
                          'media': ['view.png'], 'assets': ['marker.png'],
                          'question_spec': {'stem': 'The original view names all target objects.'}}
                trial = next(iter(native_control_trials(record, template)))
                self.assertEqual(trial[0], field)
                projected = apply_public_control(record, template, ('changed', *trial))
                self.assertEqual(projected['media'], record['media'])
                self.assertEqual(projected['assets'], record['assets'])
                self.assertEqual(projected['provenance'], record['provenance'])
                self.assertNotEqual(projected['parameters'], parameters)
                self.assertEqual(projected['question_spec']['parameter_bindings'], projected['parameters'])
                self.assertIn(record['question_spec']['stem'], projected['question_spec']['context'][0])
                with self.assertRaisesRegex(ValueError, 'registered intervention'):
                    apply_public_control(record, template, ('changed', field, 'invalid'))


    def test_depth_tolerance_controls_use_the_same_native_frame_and_targets(self):
        from capabilities.dataset_authoring.question_controls import projected_controls
        from capabilities.dataset_authoring.source_binding import _camera_depth_order

        template = next(row for row in all_templates() if row['id'] == 'C05-T01')
        source = {'camera': {'id': 'view_0', 'transform': np.eye(4).tolist(),
                             'matrix_layout': 'usd_row_vectors', 'depth_kind': 'optical_axis_z_m',
                             'convention': 'USD camera -Z forward +Y up'},
                  'objects': [{'id': 'A', 'center': [0, 0, -2]}, {'id': 'B', 'center': [0, 0, -2.5]}]}
        for baseline in (.1, .6):
            with self.subTest(baseline=baseline):
                parameters = {'A': 'A', 'B': 'B', 'epsilon': baseline, 'camera': 'view_0'}
                record = {'parameters': parameters, 'provenance': {'task_id': 'accepted'},
                          'media': ['view_0.png'], 'assets': ['depth.tiff'],
                          'question_spec': {'stem': 'Compare depth of object A to object B.'}}
                gold = {'parameters': parameters, 'answer': _camera_depth_order(source, parameters),
                        'quality_input': {'record': record}}

                def replay(current, selected, projection):
                    trial = apply_public_control(record, selected, projection)
                    self.assertEqual(trial['media'], record['media'])
                    self.assertEqual(trial['assets'], record['assets'])
                    self.assertEqual(trial['provenance'], record['provenance'])
                    self.assertIn(str(projection[2]), trial['question_spec']['conditions'][0])
                    return _camera_depth_order(source, trial['parameters'])

                controls = {role for role, field, _ in projected_controls(gold, template, replay_trial=replay)
                            if field == 'depth_tolerance'}
                self.assertEqual(controls, {'changed', 'invariant'})

    def test_camera_turn_controls_are_classified_by_native_replay(self):
        from capabilities.dataset_authoring.fixed_geometry import displacement_after_yaw
        from capabilities.dataset_authoring.question_controls import projected_controls
        from capabilities.dataset_authoring.fixed_native import Capture

        template = next(row for row in all_templates() if row['id'] == 'C55-T01')
        with TemporaryDirectory() as work:
            root = Path(work)
            capture = root / 'capture'
            camera = {'T_world_camera_usd': np.eye(4).tolist(), 'matrix_layout': 'usd_row_vectors'}
            image = capture / 'view_0.png'
            write(capture / 'view_0.json', {'frame_id': 'view_0', 'image': image.name, 'camera': camera})
            Image.new('RGB', (3, 2)).save(image)
            write(capture / 'evidence.json', {'entities': {
                'a': {'id': 'a', 'current_center': [2, 0, -3]},
                'b': {'id': 'b', 'current_center': [0, 0, -1]},
            }})
            receipt = {'source_directory': work, 'artifacts': [str(path) for path in capture.iterdir()]}
            parameters = {'A': 'a', 'B': 'b', 'turn': 0, 'scene': 'Figure 1'}
            record = {'parameters': parameters, 'provenance': {'task_id': 't', 'revision': 1},
                      'media': [str(image)], 'question_spec': {'stem': 'Figure 1 identifies objects A and B.'}}
            source = Capture(record, root, receipt)
            gold = {'template_id': template['id'], 'parameters': parameters,
                    'answer': displacement_after_yaw(source, parameters), 'quality_input': {'record': record}}

            def replay(current, selected, projection):
                trial = apply_public_control(record, selected, projection)
                return displacement_after_yaw(source, trial['parameters'])

            observed = {role for role, field, _ in projected_controls(gold, template, replay_trial=replay)
                        if field == 'camera_yaw'}
            self.assertEqual(observed, {'changed', 'invariant'})
            self.assertEqual(record['parameters']['turn'], 0)

    def test_camera_controls_require_a_matching_accepted_calibration(self):
        from capabilities.dataset_authoring.fixed_native import Capture, camera_angle, optical_rotation
        from capabilities.dataset_authoring.question_controls import calibrated_views, camera_pair_trials

        template = next(t for t in all_templates() if t['id'] == 'C21-T01')
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            images, cards, files = [], [], []
            for index, angle in enumerate((0, 60, -60)):
                c, s = np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle))
                camera = {'matrix_layout': 'usd_row_vectors',
                          'T_world_camera_usd': [[c, 0, s, 0], [0, 1, 0, 0], [-s, 0, c, 0], [0, 0, 0, 1]],
                          'K': [[1., 0, 1.], [0, 1., 1.], [0, 0, 1.]], 'pixel_center_offset_px': [.5, .5]}
                image = capture / f'view_{index}.png'
                Image.new('RGB', (2, 2)).save(image)
                write(image.with_suffix('.json'), {'frame_id': image.stem, 'image': image.name, 'camera': camera})
                card = root / f'calibration_{index}.json'
                write(card, {'schema': 'benchforge.camera-calibration/v1', 'image_size': [2, 2],
                             'K': camera['K'], 'pixel_center_offset_px': [.5, .5],
                             'camera_rotation_to_world_3x3': optical_rotation(camera).tolist()})
                images.append(str(image))
                cards.append(str(card))
                files.extend([str(image), str(image.with_suffix('.json'))])
            receipt = {'source_directory': str(root), 'artifacts': files}
            refs = [{'source': source, 'index': i, 'role': role, 'representation': representation, 'label': f'{role} {i}'}
                    for source, role, representation in [('media', 'rgb', 'image'), ('assets', 'calibration', 'public_json')]
                    for i in range(2)]
            record = {'provenance': {'kind': 'simulation', 'task_id': 'scene', 'revision': 0, 'path': 'source.json'},
                      'oracle_version': 'c21-t01/v1', 'media': images[:2], 'assets': cards[:2],
                      'question_spec': {'observation_inputs': refs}}
            pool = calibrated_views({**record, 'media': images[1:], 'assets': cards[1:]})
            answers = []
            for field, value in camera_pair_trials(record, pool):
                trial = apply_public_control(record, template, ('changed', field, value), receipt=receipt)
                answers.append(round(camera_angle(Capture(trial, root, receipt), trial['parameters'])['degrees']))
            self.assertEqual(answers, [120, 60])
            self.assertEqual(record['media'], images[:2])
            for image, card in [(images[2], cards[0]), (images[0], cards[0]), (str(root / 'view_2.png'), cards[2])]:
                with self.assertRaises(ValueError):
                    apply_public_control(record, template, ('changed', 'calibrated_view', [0, image, card]), receipt=receipt)

    def test_visibility_controls_replace_one_accepted_real_view(self):
        from capabilities.dataset_authoring.question_controls import native_control_trials
        from capabilities.dataset_authoring.question_writing import validate_spec

        template = next(t for t in all_templates() if t['id'] == 'C28-T03')
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            views = [str(capture / f'view_{i}.png') for i in range(4)]
            receipt = {'source_directory': str(root), 'artifacts': [
                *views, *(str(Path(view).with_suffix('.json')) for view in views[:3])]}
            record = {'parameters': {'viewA': 0, 'viewB': 1, 'object': 'chair'},
                      'provenance': {'task_id': 'accepted', 'revision': 0}, 'view_indices': [0, 1],
                      'media': views[:2], 'assets': ['overlay.png', 'target.png'],
                      'question_spec': {'observation_inputs': [
                          {'source': 'assets', 'index': 1, 'role': 'target_reference'}]}}
            trials = list(native_control_trials(record, template, receipt))
            self.assertEqual(trials, [('view_substitution', [views[0], views[2]]),
                                      ('view_substitution', [views[2], views[1]])])
            for trial in trials:
                projected = apply_public_control(record, template, ('changed', *trial), receipt=receipt)
                self.assertEqual(projected['provenance'], record['provenance'])
                self.assertEqual(projected['parameters']['object'], 'chair')
                self.assertEqual(projected['assets'], ['target.png'])
                self.assertNotIn('view_indices', projected)
                validate_spec(projected['question_spec'], projected['parameters'], 2, projected['assets'])
            with self.assertRaisesRegex(ValueError, 'registered intervention'):
                apply_public_control(record, template, ('changed', 'view_substitution', [views[1], views[0]]),
                                     receipt=receipt)
