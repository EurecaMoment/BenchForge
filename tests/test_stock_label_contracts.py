"""Exercise the native oracle, public display and scorer as a single contract."""
import unittest

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.fixed_constraints import strict_order
from capabilities.dataset_authoring.label_domains import native_domain
from capabilities.dataset_authoring.quality import AnswerInstructionError, validate_choice
from capabilities.dataset_authoring.question_writing import question_text, validate_spec
from capabilities.task_catalog.execution_support import template_program_binding
from capabilities.task_catalog.registry import catalog_definitions


class StockLabelContracts(unittest.TestCase):
    def setUp(self):
        self.templates = {row['id']: row for row in catalog_definitions()}
        self.template = self.templates['C26-T01']
        self.parameters = {
            'order_axis': {'name': 'horizontal', 'lower': 'left', 'upper': 'right'},
            'facts': [['A', 'B'], ['B', 'C']], 'query': ['A', 'C'], 'frame': 'diagram',
        }

    def test_mapped_order_and_reversed_query(self):
        for first, second, public, wrong in [('A', 'C', 'left', 'right'), ('C', 'A', 'right', 'left')]:
            parameters = {**self.parameters, 'query': [first, second]}
            spec = {
                'stem': 'Which way?', 'conditions': ['Use a single axis.'],
                'context': ['A precedes B. B precedes C.'], 'media_labels': [],
                'options': ['right: higher coordinate', 'left: lower coordinate'],
                'response': 'Give the label.', 'parameter_bindings': parameters,
            }
            presentation = validate_spec(spec, parameters, 0)
            text = question_text(presentation)
            self.assertIn(f'Compare {first} relative to {second}', text)
            self.assertIn('horizontal', text)
            answer = strict_order(parameters)
            validate_choice(self.template, answer, presentation, parameters=parameters)
            gold = {'parameters': parameters, 'answer': answer}
            self.assertTrue(score(gold, {'label': public}, self.template)['success'])
            self.assertFalse(score(gold, {'label': wrong}, self.template)['success'])
            self.assertFalse(score({'answer': answer}, {'label': public}, self.template)['success'])

    def test_direct_and_redundant_order_facts(self):
        for extra in [['A', 'C'], ['C', 'A'], ['A', 'B']]:
            parameters = {**self.parameters, 'facts': [*self.parameters['facts'], extra]}
            with self.subTest(extra=extra), self.assertRaises(AnswerInstructionError):
                validate_choice(self.template, {'label': 'less than'}, {}, parameters=parameters)

    def test_invalid_domains(self):
        for tid, truth, options, parameters in [
            ('C26-T01', 'less than', ['left', 'right'], {}),
            ('C26-T01', 'less than', ['left', 'up'], self.parameters),
            ('C26-T01', 'less than', ['left', 'right'], {
                **self.parameters, 'order_axis': {'name': 'x', 'lower': 'left', 'upper': 'left'}}),
            ('C25-T01', 'left', ['left', 'above'], {}),
            ('C25-T01', 'left', ['left'], {}),
            ('C15-T01', 'left', ['left', 'up'], {'options': ['left', 'right']}),
            ('C73-T01', '+X', ['+X', 'right'], {'frame': 'world XYZ'}),
        ]:
            with self.subTest(tid=tid, options=options), self.assertRaises(AnswerInstructionError):
                validate_choice(self.templates[tid], {'label': truth}, {'options': options}, parameters=parameters)

    def test_stock_domains(self):
        for tid, template in self.templates.items():
            if template['output_kind'] != 'label' or not template_program_binding(template):
                continue
            parameters = {'workflow': ['start', 'finish']} if tid == 'C49-T03' else {}
            self.assertGreaterEqual(len(native_domain(tid, parameters)), 2, tid)

    def test_catalog_and_rejection_expose_the_native_label_contract(self):
        from pipelines.catalog import catalog

        result = catalog({'section': 'templates', 'item_id': 'C24-T01'})
        public = result['items'][0]['question_authoring']['native_answer_labels']
        self.assertEqual(public, list(native_domain('C24-T01', {})))
        with self.assertRaisesRegex(AnswerInstructionError, 'Supported labels.*[+]X'):
            validate_choice(self.templates['C24-T01'], {'label': '+Y'},
                            {'options': ['Left Side', 'Right Side', 'Above', 'Below']})

    def test_world_signed_axis_alias_uses_the_same_frozen_scorer(self):
        from capabilities.dataset_authoring.answer_scoring import score

        template = self.templates['C24-T01']
        truth = {'label': '-Z'}
        presentation = {'options': ['positive_x', 'negative_x', 'positive_z', 'negative_z']}
        validate_choice(template, truth, presentation)
        self.assertTrue(score({'answer': truth}, {'label': 'negative_z'}, template)['success'])
        self.assertFalse(score({'answer': truth}, {'label': 'positive_z'}, template)['success'])
        with self.assertRaises(ValueError):
            validate_choice(template, truth, {'options': ['-Z', 'negative_z', '+Z']})
