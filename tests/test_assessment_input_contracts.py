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
    project_provided_information,
    project_references,
    project_public_json,
    validate_reference_payload,
)


class AssessmentInputContractTests(unittest.TestCase):
    def test_generated_metric_grids_require_all_three_public_projections(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from capabilities.dataset_authoring.production import produce
        from capabilities.dataset_authoring.observation_inputs import references
        from storage.artifacts import rows

        ids = [f'{task}-T0{variant}' for task in ('C01', 'C04') for variant in (1, 2, 3)]
        with (
            TemporaryDirectory() as path,
            patch('capabilities.dataset_authoring.production.claim_partitions'),
            patch('capabilities.dataset_authoring.production.load_policy',
                  return_value={'execution_mode': 'development'}),
            patch('capabilities.dataset_authoring.production.SceneReceipts') as receipts,
        ):
            receipts.return_value.receipts = {}
            args = {'selections': [{'template_ids': [tid], 'count': 1} for tid in ids], '_workspace': path}
            report = produce(args, path)
            self.assertEqual(report['accepted'], len(ids))
            for row in rows(Path(path) / 'dataset/questions.jsonl'):
                self.assertEqual([r['index'] for r in references(row)], [0, 1, 2])
                with self.assertRaisesRegex(ValueError, 'three generated'):
                    references({**row, 'media': row['media'][:2]})
                with self.assertRaisesRegex(ValueError, 'three generated'):
                    references({**row, 'scene_group_id': 'native'})

    def test_stock_siblings_bind_only_their_explicit_observation_policies(self):
        from capabilities.task_catalog.benchmark import catalog_definitions

        for template in catalog_definitions():
            tid = template['id']
            with self.subTest(template=tid):
                bound = bind_presentation({}, tid)
                if contract_required(tid):
                    policy = bound['assessment_input_contract']
                    self.assertEqual(policy['template_id'], tid)
                    self.assertTrue(set(policy['required_roles']) <= set(policy['allowed_roles']))
                    if policy['required_roles']:
                        with self.assertRaisesRegex(ValueError, 'missing required target evidence'):
                            project_references({'template_id': tid}, [])
        self.assertNotIn('sensor_data', contract_for_template('C62-T01')['allowed_roles'])
        self.assertIn('sensor_data', contract_for_template('C66-T01')['required_roles'])
        for unknown in ('C62-T99', 'C66-T-unknown', 'C15-T02-extra'):
            with self.assertRaisesRegex(ValueError, 'No registered'):
                bind_presentation({}, unknown)

    def test_detection_requires_point_cloud_and_excludes_box_answers(self):
        from capabilities.dataset_authoring.observation_inputs import DETECTION_VOCABULARY

        ref = {'role': 'sensor_data', 'representation': 'sensor_files'}
        validate_reference_payload(ref, {'sensor': 'rgbd_point_cloud'}, template_id='C66-T01')
        with self.assertRaisesRegex(ValueError, 'rgbd_point_cloud'):
            validate_reference_payload(ref, {'sensor': 'imu'}, template_id='C66-T01')
        vocab = {'role': 'detection_vocabulary', 'representation': 'public_json'}
        data = {'schema': DETECTION_VOCABULARY, 'allowed_classes': ['sphere']}
        validate_reference_payload(vocab, data)
        with self.assertRaisesRegex(ValueError, 'detection_vocabulary'):
            validate_reference_payload(vocab, {**data, 'boxes': []})

    def test_forward_axis_views_publish_only_optical_rotation_and_degrees(self):
        tid = 'C21-T01'
        contract = contract_for_template(tid)
        calibration = {'T_world_camera_usd': [[1, 0, 0, 0], [0, 1, 0, 0],
                                               [0, 0, 1, 0], [1, 2, 3, 1]],
                       'position_world_m': [1, 2, 3], 'hidden_pose': [3, 2, 1]}
        public, _ = project_public_json(calibration, 'calibration', contract)
        self.assertEqual(public, {'camera_rotation_to_world_3x3': [[1, 0, 0], [0, -1, 0], [0, 0, -1]]})
        with self.assertRaisesRegex(ValueError, 'rotation'):
            project_public_json({'K': []}, 'calibration', contract)
        historical = {**contract, 'calibration_fields': None}
        refs = [{'source': 'media', 'index': 0, 'label': 'View', 'role': 'rgb', 'representation': 'image',
                 'camera_pose': {'position_world_m': [1, 2, 3]}}]
        refs.extend({'source': 'assets', 'index': index, 'role': 'calibration',
                     'label': f'View {index}', 'representation': 'public_json'} for index in range(2))
        presentation = {'stem': 'Estimate the angle between the forward axes of two camera orientations.',
                        'conditions': ['Use camera forward directions.'], 'context': ['Camera position is given.'],
                        'response': 'Submit your answer as JSON: {"value": <number>, "unit": "degrees"}.',
                        'options': [], 'assessment_input_contract': historical, 'observation_inputs': refs}
        row = {'template_id': tid, 'media': ['view_0.png'], 'assets': ['calibration_1.json', 'calibration_2.json']}
        projected, _ = project_presentation(presentation, tid, row)
        self.assertEqual(projected['assessment_input_contract'], contract)
        self.assertIn('viewing directions', projected['stem'])
        self.assertIn('"degrees"', projected['response'])
        self.assertNotIn('"value"', projected['response'])
        self.assertNotIn('camera_pose', projected['observation_inputs'][0])
        self.assertIn('camera_pose', refs[0])
        self.assertEqual(projected, project_presentation(projected, tid, row)[0])
        with self.assertRaisesRegex(ValueError, 'distinct calibration'):
            project_presentation({**presentation, 'observation_inputs': refs[:-1]}, tid, row)
        with self.assertRaisesRegex(ValueError, 'excluded evidence roles'):
            project_presentation({**presentation, 'stem': 'Use camera position [1,2,3].'}, tid, row)
        with self.assertRaisesRegex(ValueError, 'frozen template policy'):
            bind_presentation({'assessment_input_contract': {**historical, 'allowed_roles': ['camera_pose']}}, tid)

    def test_world_rotation_is_optical_and_excludes_translation(self):
        pose = [[0, 1, 0, 0], [-1, 0, 0, 0], [0, 0, 1, 0], [2, 3, 4, 1]]
        contract = contract_for_template('C24-T01')
        public, _ = project_public_json({'T_world_camera_usd': pose}, 'calibration', contract)
        self.assertEqual(public, {'camera_rotation_to_world_3x3': [[0, 1, 0], [1, 0, 0], [0, 0, -1]]})
        for column, value in ((3, 1), (1, -1)):
            malformed = [row[:] for row in pose]
            malformed[0][column] = value
            with self.assertRaisesRegex(ValueError, 'rigid USD'):
                project_public_json({'T_world_camera_usd': malformed}, 'calibration', contract)

    def test_planned_composition_uses_its_own_inputs_only_within_scope(self):
        from capabilities.task_catalog.benchmark import catalog_definitions
        from capabilities.task_catalog.template_admission import planned_template_scope
        from tests.test_template_proposal_v3 import proposal

        design = proposal({'task_id': 'C01', 'base_template_id': 'C01-T01'})
        tid = 'C01-T-views'
        with planned_template_scope([{'design': design, 'candidate_key': 'views'}], catalog_definitions()):
            policy = contract_for_template(tid)
            self.assertEqual(policy['template_id'], tid)
            self.assertEqual(policy['required_roles'], ['rgb'])
            self.assertIn('camera_pose', policy['allowed_roles'])
            self.assertNotIn('depth', policy['allowed_roles'])
            pose = {'position_world_m': [0, 0, 0], 'entity_centers_world_m': {'a': [1, 2, 3]}}
            ref = {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'View', 'camera_pose': pose}
            projected, _ = project_references({'template_id': tid, 'media': ['view_0.png']}, [ref])
            self.assertEqual(projected[0]['camera_pose'], {'position_world_m': [0, 0, 0]})
            with self.assertRaisesRegex(ValueError, 'frozen template policy'):
                bind_presentation({'assessment_input_contract': contract_for_template('C01-T01')}, tid)
        with self.assertRaisesRegex(ValueError, 'No registered'):
            bind_presentation({}, tid)
        self.assertFalse(contract_required('N06-T01'))
        self.assertTrue(contract_required('N06-T-imu-peak-delta-v4'))

    def test_registered_wording_version_inherits_only_its_own_parent(self):
        from unittest.mock import patch

        tid = 'C04-T02-T-reworded'
        approved = {'id': tid, 'base_template_id': 'C04-T02'}
        with patch('capabilities.task_catalog.template_admission.approved_templates', return_value=[approved]):
            policy = contract_for_template(tid)
            self.assertEqual(policy['template_id'], tid)
            self.assertEqual(policy['required_roles'], contract_for_template('C04-T02')['required_roles'])
            row = {'template_id': tid, 'media': ['view_0.png', 'view_1.png']}
            self.assertIn('T_world_camera_usd', contract_for_row(row)['calibration_fields'])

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

    def test_typed_json_role_uses_payload_for_custom_filenames(self):
        reference = {'source': 'assets', 'index': 0, 'representation': 'public_json',
                     'label': 'Camera calibration', 'role': 'calibration'}
        row = {'assets': ['left_camera_metadata.json']}
        self.assertEqual(input_role(row, reference), 'calibration')
        validate_reference_payload(reference, {'K': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
                                               'T_world_camera_usd': [[1, 0, 0, 0], [0, 1, 0, 0],
                                                                      [0, 0, 1, 0], [0, 0, 0, 1]]})
        with self.assertRaisesRegex(ValueError, 'does not match declared assessment role'):
            validate_reference_payload(reference, {'schema': 'public-temporal-goal/v1'})
        with self.assertRaisesRegex(ValueError, 'conflicts with file type'):
            input_role({'assets': ['measurement_card.json']}, reference)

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

    def test_public_availability_flags_follow_the_immutable_roles(self):
        facts = {'public_camera_calibration': True, 'public_object_labels': True, 'scene_state': 'static'}
        visible = project_provided_information('C63-T03', facts)
        self.assertEqual(visible, {'public_object_labels': True, 'scene_state': 'static'})
        self.assertEqual(project_provided_information('C01-T01', facts), facts)
        prose = ['Use the camera calibration provided with Figure 1.']
        self.assertEqual(project_provided_information('C63-T03', prose), prose)
        from capabilities.dataset_authoring.observation_inputs import required_rgbd_roles
        presentation = {'stem': 'Which views show the table?', 'context': [], 'conditions': []}
        self.assertEqual(required_rgbd_roles(presentation, facts), {'calibration'})
        self.assertEqual(required_rgbd_roles(presentation, {**facts, 'public_camera_calibration': False}), set())

    def test_public_input_role_lists_follow_projection_without_deleting_prose(self):
        declarations = ['rgb_view', 'camera_calibration', 'depth_map', 'pixel coordinates', 'scene_state']
        self.assertEqual(project_provided_information('C06-T01', declarations),
                         ['depth_map', 'pixel coordinates', 'scene_state'])
        self.assertEqual(project_provided_information('C01-T01', declarations), declarations)

    def test_depth_ordering_retains_raster_interpretation_after_projection(self):
        row = {'template_id': 'C06-T01', 'media': ['view_0.png'],
               'assets': ['calibration.json', 'depth_mm.png']}
        presentation = {
            'stem': 'In Figure 1, the marked points are P and R. Sort by optical depth.',
            'context': [],
            'conditions': ['Use the camera calibration card and depth map to compare the pixels.'],
            'observation_inputs': [
                {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                {'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Calibration'},
                {'source': 'assets', 'index': 1, 'representation': 'image', 'label': 'Depth'},
            ],
        }
        projected, _ = project_presentation(presentation, 'C06-T01', row)
        self.assertEqual(projected['stem'], 'The marked points are P and R. Sort by optical depth.')
        self.assertIn('larger values indicating greater depth', projected['conditions'][0])
        self.assertEqual([ref['role'] for ref in projected['observation_inputs']], ['depth'])

    def test_intrinsics_only_question_omits_world_center_claims(self):
        from capabilities.dataset_authoring.assessment_input_contracts import _role_terms

        role = _role_terms()['camera_pose']
        for text in ('Published world centers (metres)', 'World-frame centres for each target',
                     'Object center world coordinates are provided'):
            self.assertRegex(text, role)
        self.assertNotRegex('Compare the centres in the camera optical frame.', role)

    def test_public_evidence_claims_handle_string_and_structured_metadata(self):
        from capabilities.dataset_authoring.observation_inputs import (
            claimed_calibration_fields, required_named_attachment_files, required_rgbd_roles,
        )

        spec = {'stem': 'Which view shows the object?', 'context': [], 'conditions': []}
        self.assertEqual(required_named_attachment_files(spec, 'Public attachment pose.json'),
                         {'pose.json'})
        self.assertEqual(required_rgbd_roles(spec, {'public_depth_map': True,
                                                   'public_camera_calibration': False}),
                         {'depth image'})
        self.assertEqual(claimed_calibration_fields(spec, {'provided T_world_camera_usd': False}),
                         set())

    def test_authored_option_records_keep_the_public_identifier(self):
        from capabilities.dataset_authoring.quality import validate_choice
        from capabilities.dataset_authoring.question_writing import normalize_authored_options, validate_spec
        spec = {'stem': 'Which route can reach the target?', 'context': [],
                'conditions': ['Use only the edges shown.'], 'response': 'Give a route ID.',
                'media_labels': [], 'parameter_bindings': {},
                'options': [{'id': 'R2', 'value': 'Across the room'},
                            '{"id":"R1","value":"Around the table"}']}
        normalize_authored_options(spec)
        result = validate_spec(spec, {}, 0)
        self.assertEqual(result['options'], ['R2: Across the room', 'R1: Around the table'])
        validate_choice({'output_kind': 'choice'}, {'choice_id': 'R1'}, result)
        with self.assertRaisesRegex(ValueError, 'id/value pairs with text'):
            normalize_authored_options({**spec, 'options': [{'id': 'R2', 'value': 'Across the room', 'answer': True}]})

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
