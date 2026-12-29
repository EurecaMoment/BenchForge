import unittest

from capabilities.dataset_authoring.assessment_input_contracts import input_role
from capabilities.dataset_authoring.observation_inputs import required_rgbd_roles
from capabilities.dataset_authoring.question_writing import contract, validate_difficulty, validate_spec


class AuthoringFieldTests(unittest.TestCase):
    def test_single_representation_preserves_original_and_multiple_are_rejected(self):
        spec = contract()['example']
        spec['parameter_bindings'] = {}
        entry = {'source': 'media', 'index': 0, 'label': 'Figure 1', 'representation': ['image']}
        spec['observation_inputs'] = [entry]
        packet = validate_spec(spec, {}, 1)
        self.assertEqual('image', packet['observation_inputs'][0]['representation'])
        self.assertEqual(['image'], entry['representation'])
        entry['representation'].append('public_json')
        with self.assertRaisesRegex(ValueError, 'representation'):
            validate_spec(spec, {}, 1)

    def test_role_feedback_only_recommends_permitted_roles(self):
        ref = {'source': 'media', 'index': 0, 'representation': 'image', 'role': 'primary'}
        row = {'template_id': 'C15-T01', 'media': ['view_0.png']}
        with self.assertRaisesRegex(ValueError, 'infer rgb'):
            input_role(row, ref)
        with self.assertRaisesRegex(ValueError, 'depth') as error:
            input_role({**row, 'template_id': 'C06-T01'}, ref)
        self.assertNotIn('infer rgb', str(error.exception))

    def test_missing_or_wrong_seed(self):
        self.assertNotIn('difficulty', contract()['required_fields'])
        self.assertIsNone(validate_difficulty({}, 'C15-T01', 42))
        with self.assertRaisesRegex(ValueError, 'inputs.seed=42'):
            validate_difficulty({'difficulty': {'seed': 99, 'slot': 0}}, 'C15-T01', 42)
        with self.assertRaisesRegex(ValueError, 'Verified-program difficulty'):
            validate_difficulty({}, 'custom', 42, template={'reasoning_contract': True})

    def test_invalid_metadata_has_a_field_specific_error(self):
        packet = {'stem': 'Which object?', 'context': [], 'conditions': []}
        with self.assertRaisesRegex(ValueError, 'provided_information'):
            required_rgbd_roles(packet, [{'depth': True}])
        with self.assertRaisesRegex(ValueError, 'question_spec.context'):
            required_rgbd_roles({**packet, 'context': [{}]})
