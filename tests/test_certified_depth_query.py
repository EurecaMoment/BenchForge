from unittest import TestCase

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.stock_depth import PIXEL_DEPTH_TEMPLATES
from capabilities.task_catalog.catalog_source import catalog_definitions


class CertifiedDepthQueryTests(TestCase):
    def setUp(self):
        self.templates = {entry['id']: entry for entry in catalog_definitions()
                          if entry['id'] in PIXEL_DEPTH_TEMPLATES}
        self.parameters = {
            'image': 'accepted view',
            'points': [{'id': f'P{i}', 'row': i, 'column': 2 * i} for i in range(1, 5)],
            'reference': {'id': 'R', 'row': 5, 'column': 10},
        }

    def row(self):
        return {'media': ['view_0.png'], 'parameters': self.parameters,
                'provided_information': ['camera_calibration', 'marker_image'],
                'question_spec': {'stem': 'The camera image marks these points.', 'options': ['P1'],
                                  'context': ['Use the calibration card.'], 'conditions': [],
                                  'response': 'Reply with a letter.', 'media_labels': ['Fake markers']}}

    def test_all_stock_depth_variants_bind_the_same_query_without_exposing_samples(self):
        for template_id, template in self.templates.items():
            with self.subTest(template=template_id):
                row = self.row()
                if template_id == 'C06-T02':
                    row['parameters'] = {**row['parameters'], 'epsilon': 0.02}
                prepare_parameters(template, row, authored_options=True)
                first = row['question_spec']
                self.assertEqual(first['context'][0], 'Reference point: "R" (5, 10)')
                self.assertIn('"P3" (3, 6)', first['context'][1])
                self.assertEqual(first['options'], [])
                self.assertNotIn('camera_calibration', row['provided_information'])
                if template_id == 'C06-T02':
                    self.assertIn('0.02 metres', first['conditions'][-1])
                prepare_parameters(template, row, authored_options=True)
                self.assertEqual(first, row['question_spec'])

    def test_duplicate_pixels_are_rejected_before_publication(self):
        row = self.row()
        row['parameters'] = {**self.parameters, 'reference': {'id': 'R', 'row': 1, 'column': 2}}
        with self.assertRaisesRegex(ValueError, 'IDs and pixels must each be distinct'):
            prepare_parameters(self.templates['C06-T01'], row, authored_options=True)

    def test_the_two_group_scorer_checks_intragroup_order(self):
        template = self.templates['C06-T01']
        expected = {'groups': [['P1', 'P2'], ['P3', 'P4']]}
        gold = {'answer': expected, 'parameters': self.parameters, 'scorer_id': 'ordered_groups'}
        self.assertTrue(score(gold, expected, template)['success'])
        self.assertFalse(score(gold, {'groups': [['P2', 'P1'], ['P3', 'P4']]}, template)['success'])
