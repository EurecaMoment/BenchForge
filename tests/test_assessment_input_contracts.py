import json
import unittest
from pathlib import Path

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.assessment_input_contracts import (
    SCHEMA,
    audit_packet,
    audit_wire_references,
    bind_presentation,
    contract_for_template,
    contract_for_row,
    contract_required,
    input_role,
    project_interaction_observation,
    project_presentation,
    project_references,
    project_public_json,
    validate_reference_payload,
)


class AssessmentInputContractTests(unittest.TestCase):
    def test_policy_is_frozen_by_exact_template_version(self):
        contract = contract_for_template('C73-T01')
        self.assertEqual(contract['schema'], SCHEMA)
        self.assertEqual(contract['target_capability'], 'structured_screen_space_calculation')
        self.assertEqual(contract['allowed_roles'], ['identity_card'])
        self.assertEqual(contract['target_roles'], ['identity_card'])
        self.assertIsNone(contract_for_template('unknown-T01'))
        self.assertTrue(contract_required('C73-T99'))
        self.assertFalse(contract_required('Z99-T99'))
        with self.assertRaisesRegex(ValueError, 'No registered assessment input policy'):
            bind_presentation({}, 'C73-T99')

        with self.assertRaisesRegex(ValueError, 'frozen template policy'):
            bind_presentation({'assessment_input_contract': {'schema': SCHEMA}}, 'C73-T01')

    def test_calibrated_visual_variants_keep_their_own_policy_and_required_evidence(self):
        for template_id, base in (('C01-T02', 'C01-T01'), ('C01-T03', 'C01-T01'),
                                  ('C04-T02', 'C04-T01'), ('C04-T03', 'C04-T01')):
            with self.subTest(template=template_id):
                row = {'template_id': template_id, 'media': ['view_0.png', 'view_1.png'],
                       'question_presentation': bind_presentation({}, template_id)}
                policy = contract_for_row(row)
                self.assertEqual(policy['template_id'], template_id)
                self.assertEqual(policy['required_roles'], contract_for_template(base)['required_roles'])
                self.assertIn('T_world_camera_usd', policy['calibration_fields'])
                image = {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'Figure 1'}
                self.assertEqual(input_role(row, image), 'rgb')
                with self.assertRaisesRegex(ValueError, 'missing required target evidence:.*depth'):
                    project_references(row, [image])

    def test_role_classification_uses_typed_reference_and_rejects_conflicts(self):
        row = {'template_id': 'C01-T01', 'media': ['observation_0.png', 'depth_mm.png'],
               'assets': ['calibration.json']}
        self.assertEqual(input_role(row, {'source': 'media', 'index': 0, 'representation': 'image',
                                          'label': 'RGB'}), 'rgb')
        self.assertEqual(input_role(row, {'source': 'media', 'index': 1, 'representation': 'image',
                                          'label': 'Depth'}), 'depth')
        self.assertEqual(input_role(row, {'source': 'assets', 'index': 0, 'representation': 'public_json',
                                          'label': 'Calibration'}), 'calibration')
        with self.assertRaisesRegex(ValueError, 'conflicts with file type'):
            input_role(row, {'source': 'media', 'index': 1, 'representation': 'image',
                             'label': 'Depth', 'role': 'rgb'})
        with self.assertRaisesRegex(ValueError, 'conflicts with representation'):
            input_role(row, {'source': 'assets', 'index': 0, 'representation': 'public_json',
                             'label': 'Calibration', 'role': 'rgb'})

    def test_answer_bearing_inputs_must_be_declared_as_targets(self):
        from capabilities.dataset_authoring import assessment_input_contracts as contracts

        template_id = 'TEST-T01'
        original = contracts._POLICIES.get(template_id)
        contracts._POLICIES[template_id] = (
            'visual_geometry', {'rgb', 'measurement_card'}, {'rgb'},
            {'rgb'}, ())
        try:
            with self.assertRaisesRegex(ValueError, 'outside its target capability'):
                contract_for_template(template_id)
        finally:
            if original is None:
                contracts._POLICIES.pop(template_id, None)
            else:
                contracts._POLICIES[template_id] = original

    def test_wire_allowlist_rejects_roles_outside_the_frozen_contract(self):
        row = {
            'template_id': 'C01-T01',
            'media': ['observation_0.png'],
            'assets': ['calibration.json', 'sensor.json'],
        }
        references = [
            {'source': 'media', 'index': 0, 'representation': 'image',
             'label': 'RGB', 'role': 'rgb'},
            {'source': 'assets', 'index': 0, 'representation': 'public_json',
             'label': 'Calibration', 'role': 'calibration'},
            {'source': 'assets', 'index': 1, 'representation': 'sensor_files',
             'label': 'Sensor', 'role': 'sensor_data'},
        ]
        with self.assertRaisesRegex(ValueError, 'outside the frozen capability contract'):
            audit_wire_references(row, references)

    def test_excluded_evidence_in_options_is_rejected(self):
        row = {
            'template_id': 'C06-T01',
            'media': [],
            'assets': ['depth_mm.png'],
        }
        presentation = {
            'stem': 'Sort the points by optical depth.',
            'context': [],
            'conditions': [],
            'options': ['Consult the calibration card before answering.'],
            'response': 'Return the order.',
            'observation_inputs': [
                {'source': 'assets', 'index': 0, 'representation': 'image',
                 'label': 'Depth'},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'mentions excluded evidence roles'):
            project_presentation(presentation, 'C06-T01', row)

    def test_legacy_and_current_options_still_reject_excluded_evidence(self):
        row = {'template_id': 'C06-T01', 'media': [], 'assets': ['depth_mm.png']}
        presentation = {'stem': 'Compare points in the depth image.',
                        'context': [], 'conditions': [], 'response': 'Give the order.',
                        'observation_inputs': [{'source': 'assets', 'index': 0,
                                                'representation': 'image', 'label': 'Depth'}]}
        projected, _ = project_presentation(presentation, 'C06-T01', row)
        self.assertEqual(projected['stem'], presentation['stem'])
        for option in ('Consult the calibration card.', 'Use the camera intrinsics.',
                       'See the annotated image.', historic.inspect_calibration):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, 'excluded evidence'):
                project_presentation({**presentation, 'options': [option]}, 'C06-T01', row)

    def test_candidate_packet_strips_unapproved_camera_pose_metadata(self):
        row = {
            'template_id': 'C77-T01',
            'media': ['observation_0.png'],
            'assets': [],
        }
        presentation = {
            'stem': 'Plan your next action from the current image.',
            'context': [],
            'conditions': [],
            'options': [],
            'response': 'Submit the action.',
            'observation_inputs': [{
                'source': 'media', 'index': 0, 'representation': 'image',
                'label': 'RGB', 'camera_pose': {
                    'position_world_m': [1, 2, 3],
                    'forward_world': [0, 0, -1],
                },
            }],
        }
        projected, _ = project_presentation(presentation, 'C77-T01', row)
        self.assertNotIn('camera_pose', projected['observation_inputs'][0])

    def test_single_image_projection_drops_depth_and_calibration(self):
        row = {
            'template_id': 'C09-T01',
            'media': ['observation_0.png', 'markers.png', 'depth_mm.png'],
            'assets': ['measurement_card.json', 'calibration.json'],
        }
        presentation = {
            'stem': 'Examine the provided center marker image: See the measurement card for dimensions.',
            'context': ['Scene description.', 'The depth map and calibration card are additional attachments.'],
            'conditions': [],
            'observation_inputs': [
                {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                {'source': 'media', 'index': 1, 'representation': 'image', 'label': 'Markers'},
                {'source': 'media', 'index': 2, 'representation': 'image', 'label': 'Depth'},
                {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Measurement'},
                {'source': 'assets', 'index': 1, 'representation': 'public_json', 'label': 'Calibration'},
            ],
        }
        projected, decisions = project_presentation(presentation, 'C09-T01', row)
        self.assertEqual([entry['role'] for entry in projected['observation_inputs']],
                         ['measurement_card'])
        self.assertEqual(projected['context'], ['Scene description.'])
        self.assertEqual(projected['stem'], 'See the measurement card for dimensions.')
        self.assertNotIn('center marker image', projected['stem'])
        self.assertNotIn('red circle', projected['stem'])
        unknown = {**presentation, 'stem': 'Infer the dimension from an annotated image.'}
        with self.assertRaisesRegex(ValueError, 'excluded evidence roles'):
            project_presentation(unknown, 'C09-T01', row)
        self.assertEqual(sum(not entry['visible'] for entry in decisions), 4)
        self.assertTrue(audit_packet({**row, 'question_presentation': projected},
                                     projected['observation_inputs'])['passed'])

    def test_multiview_geometry_keeps_only_needed_camera_extrinsics(self):
        row = {
            'template_id': 'C01-T01',
            'media': ['observation_0.png', 'observation_1.png'],
            'assets': ['calibration_1.json', 'calibration_2.json'],
            'question_presentation': {
                'observation_inputs': [
                    {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'view 1'},
                    {'source': 'media', 'index': 1, 'representation': 'image', 'label': 'view 2'},
                    {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'calibration 1'},
                    {'source': 'assets', 'index': 1, 'representation': 'public_json', 'label': 'calibration 2'},
                ],
            },
        }
        contract = contract_for_row(row)
        self.assertIn('camera_to_world_4x4', contract['calibration_fields'])
        calibration = {
            'image_size': {'width': 10, 'height': 10},
            'camera_matrix': [[10, 0, 5], [0, 10, 5], [0, 0, 1]],
            'camera_to_world_4x4': [[1, 0, 0, 3], [0, 1, 0, 4],
                                    [0, 0, 1, 5], [0, 0, 0, 1]],
            'depth_unit': 'mm',
        }
        projected, removed = project_public_json(calibration, 'calibration', contract)
        self.assertIn('camera_to_world_4x4', projected)
        self.assertNotIn('depth_unit', removed)
        single = {**row, 'media': ['observation_0.png']}
        single_contract = contract_for_row(single)
        projected, _ = project_public_json(calibration, 'calibration', single_contract)
        self.assertNotIn('camera_to_world_4x4', projected)

    def test_measurement_card_drops_precomputed_answer_field(self):
        contract = contract_for_template('C09-T01')
        source = {'objects': [{'id': 'A', 'declared_local_size_m': [1, 2, 3],
                               'longest_local_span_m': 3}]}
        projected, removed = project_public_json(source, 'measurement_card', contract)
        self.assertEqual(projected, {'objects': [{'id': 'A', 'declared_local_size_m': [1, 2, 3]}]})
        self.assertEqual(removed, ['objects[0].longest_local_span_m'])

        calibration = {
            'image_size': {'width': 12, 'height': 12},
            'camera_matrix': [[10, 0, 6], [0, 10, 6], [0, 0, 1]],
            'camera_to_world_4x4': [[1, 0, 0, 9], [0, 1, 0, 8],
                                    [0, 0, 1, 7], [0, 0, 0, 1]],
            'depth_unit': 'mm',
        }
        projected, removed = project_public_json(
            calibration, 'calibration', contract_for_template('C01-T01'))
        self.assertEqual(set(projected), {'image_size', 'camera_matrix', 'depth_unit'})
        self.assertNotIn('camera_to_world_4x4', projected)
        self.assertIn('camera_to_world_4x4', removed)

        projected, _ = project_public_json(
            calibration, 'calibration', contract_for_template('C24-T01'))
        self.assertEqual(projected['camera_rotation_to_world_3x3'],
                         [[1, 0, 0], [0, 1, 0], [0, 0, 1]])
        self.assertNotIn('camera_to_world_4x4', projected)
        with self.assertRaisesRegex(ValueError, 'does not match declared assessment role'):
            validate_reference_payload({'representation': 'public_json', 'role': 'measurement_card'},
                                       {'schema': 'public-temporal-goal/v1'})

    def test_excluded_measurement_card_preserves_the_frozen_radius(self):
        row = {'template_id': 'C11-T01', 'media': ['observation_0.png', 'markers.png', 'depth_mm.png'],
               'assets': ['measurement_card.json', 'calibration.json']}
        spec = {'stem': 'Count objects using the radius provided on the public measurement card.',
                'context': ['The supplied radius is 2.5 m.'], 'conditions': [],
                'observation_inputs': [
                    {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                    {'source': 'media', 'index': 1, 'representation': 'image', 'label': 'Markers'},
                    {'source': 'media', 'index': 2, 'representation': 'image', 'label': 'Depth'},
                    {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Measurement'},
                    {'source': 'assets', 'index': 1, 'representation': 'public_json', 'label': 'Calibration'},
                ]}
        projected, _ = project_presentation(spec, 'C11-T01', row)
        self.assertEqual(projected['stem'], 'Count objects using the given radius.')
        self.assertEqual(projected['context'], spec['context'])
        self.assertNotIn('measurement_card', [entry['role'] for entry in projected['observation_inputs']])

    def test_depth_ordering_removes_unneeded_visual_frame_claim(self):
        row = {
            'template_id': 'C06-T01',
            'media': ['observation_0.png'],
            'assets': ['markers.png', 'depth_mm.png', 'valid.png', 'calibration.json'],
        }
        presentation = {
            'stem': 'Observe the pixel marker image (a scene photograph): Use R as the reference and group the other points by optical depth.',
            'context': ['Pixel coordinates follow.', 'Depth and calibration are provided.'],
            'conditions': [],
            'observation_inputs': [
                {'source': 'assets', 'index': 0, 'representation': 'image', 'label': 'Marker'},
                {'source': 'assets', 'index': 1, 'representation': 'image', 'label': 'Depth'},
                {'source': 'assets', 'index': 2, 'representation': 'image', 'label': 'Validity'},
                {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                {'source': 'assets', 'index': 3, 'representation': 'public_json', 'label': 'Calibration'},
            ],
        }
        projected, _ = project_presentation(presentation, 'C06-T01', row)
        self.assertEqual(projected['stem'], 'Use R as the reference and group the other points by optical depth.')
        self.assertEqual([entry['role'] for entry in projected['observation_inputs']],
                         ['depth', 'validity_mask'])
        self.assertEqual(projected['context'], ['Pixel coordinates follow.'])

    def test_structured_temporal_templates_remove_images_and_rewrite_stem(self):
        row = {'template_id': 'C73-T01', 'media': ['observation_0.png'],
               'assets': ['identity_card_000.json']}
        presentation = {
            'stem': 'Review the historical images in chronological order. In frame 2, using the supplied identity card, is the center of box A to the left or right of the center of box B?',
            'context': [], 'conditions': [],
            'observation_inputs': [
                {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'History'},
                {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Identity card'},
            ],
        }
        projected, _ = project_presentation(presentation, 'C73-T01', row)
        self.assertEqual([entry['role'] for entry in projected['observation_inputs']], ['identity_card'])
        historical = (f'{historic.review_history}{historic.period}'
                      f'{historic.ordinal}2{historic.frame_within}{historic.comma}{historic.per_identity_card}')
        previous, _ = project_presentation({**presentation, 'stem': historical}, 'C73-T01', row)
        self.assertEqual(previous['stem'], f'{historic.within_card_ordinal}2{historic.frame}')
        self.assertIn('identity card for frame 2', projected['stem'])
        self.assertNotIn('historical images', projected['stem'])

        row = {'template_id': 'C76-T01', 'media': ['observation_0.png'],
               'assets': ['goal_card_000.json']}
        presentation = {
            'stem': 'View 6 historical images and the synchronized pose table. Which frames?',
            'context': [], 'conditions': [],
            'observation_inputs': [
                {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'History'},
                {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Goal card'},
            ],
        }
        projected, _ = project_presentation(presentation, 'C76-T01', row)
        self.assertEqual(projected['stem'], 'Using the synchronized pose table, which frames?')
        self.assertEqual([entry['role'] for entry in projected['observation_inputs']], ['goal_card'])

    def test_unified_candidate_packet_and_model_adapter_apply_the_same_allowlist(self):
        import base64
        import tempfile
        from capabilities.evaluation.benchmark.model_observations import build
        from capabilities.evaluation.benchmark.reports import _assessment_packet_sources

        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aGZsAAAAASUVORK5CYII=')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for filename in ('observation_0.png', 'markers.png', 'depth_mm.png'):
                (root / filename).write_bytes(png)
            calibration = {
                'image_size': {'width': 1, 'height': 1},
                'camera_matrix': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
                'camera_to_world_4x4': [[1, 0, 0, 10], [0, 1, 0, 20],
                                        [0, 0, 1, 30], [0, 0, 0, 1]],
                'depth_unit': 'mm',
            }
            (root / 'calibration.json').write_text(json.dumps(calibration), encoding='utf-8')
            row = {
                'template_id': 'C01-T01',
                'item_id': 'item-test',
                'question': 'Find the distance between the two points.',
                'question_presentation': {
                    'stem': 'Use RGB, markers and depth observations to find the distance between the points.',
                    'context': ['The camera position is in assets/source_0/calibration.json.'],
                    'conditions': [],
                    'options': [],
                    'response': 'Number',
                    'media_labels': ['RGB', 'Marker', 'Depth'],
                    'observation_inputs': [
                        {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                        {'source': 'media', 'index': 1, 'representation': 'image', 'label': 'Marker'},
                        {'source': 'media', 'index': 2, 'representation': 'image', 'label': 'Depth'},
                        {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Calibration'},
                    ],
                },
                'media': ['observation_0.png', 'markers.png', 'depth_mm.png'],
                'assets': ['calibration.json'],
            }
            items_path = root / 'items.jsonl'
            items_path.write_text(json.dumps(row) + '\n', encoding='utf-8')
            packet = _assessment_packet_sources(row, items_path)
            self.assertEqual(packet['media_sources'], [root / 'observation_0.png',
                                                       root / 'markers.png',
                                                       root / 'depth_mm.png'])
            self.assertNotIn('camera position', packet['question'].lower())
            self.assertEqual(packet['presentation']['observation_inputs'][-1]['role'], 'calibration')

            def read_bytes(path, limit=64 * 1024 * 1024):
                data = Path(path).read_bytes()
                if len(data) > limit:
                    raise ValueError('test input too large')
                return data

            content, receipt = build(row, root, {}, read_bytes, lambda value, base=None: base / value)
            serialized = '\n'.join(part.get('text', '') for part in content if part.get('type') == 'text')
            self.assertIn('camera_matrix', serialized)
            self.assertNotIn('camera_to_world_4x4', serialized)
            self.assertNotIn('"10"', serialized)
            self.assertEqual([item.get('role') for item in receipt if item.get('role')],
                             ['rgb', 'marker_image', 'depth', 'calibration'])

    def test_interactive_feedback_does_not_expose_structured_navigation_state(self):
        observation = {
            'state_version': 'v3', 'physics_tick': 12, 'budget': 8, 'steps': 2,
            'position': [4, 1], 'objects': [{'label': 'target', 'distance_m': 0.5}],
            'ledger': {'A': ['objects']}, 'image_png_base64': 'image',
        }
        projected = project_interaction_observation(observation, 'C77-T01')
        self.assertEqual(set(projected), {'state_version', 'physics_tick', 'budget', 'steps', 'image_png_base64'})
        self.assertEqual(projected['image_png_base64'], 'image')

        information = project_interaction_observation(observation, 'P005-T01')
        self.assertIn('ledger', information)
        self.assertNotIn('objects', information)


if __name__ == '__main__':
    unittest.main()
