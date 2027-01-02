from unittest import TestCase

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.stock_order_variants import order_witnesses, possible_order, aligned_order
from tests.test_fixed_template_programs import TEMPLATES, public_cases


class OrderVariants(TestCase):
    def test_exhibit_two_compatible_orderings(self):
        p, answer = public_cases()['C26-T03']
        witnesses = order_witnesses(p['facts'], p['query'])
        self.assertEqual(set(witnesses), {'less than', 'greater than'})
        for label, order in witnesses.items():
            self.assertEqual(order.index('a') < order.index('c'), label == 'less than')
            for a, b in p['facts']:
                self.assertLess(order.index(a), order.index(b))
        template = TEMPLATES['C26-T03']
        self.assertTrue(score({'answer': answer}, {'label': 'Insufficient information'}, template)['success'])
        for extra in [['b', 'a'], ['a', 'c']]:
            with self.assertRaises(ValueError):
                possible_order({**p, 'facts': [*p['facts'], extra]})

    def test_aligned_queries_require_consistent_observations(self):
        p, _ = public_cases()['C26-T02']
        with self.assertRaises(ValueError):
            aligned_order({**p, 'transforms': {'A': 1, 'B': 1}})
        with self.assertRaises(ValueError):
            aligned_order({**p, 'matches': {'A': p['matches']['A'], 'B': {'x': 'd', 'y': 'd'}}})

    def test_controls(self):
        for tid in ('C26-T02', 'C26-T03'):
            p, answer = public_cases()[tid]
            template = TEMPLATES[tid]
            record = {'parameters': p, 'provenance': {}, 'question_spec': {'media_labels': []}}
            gold = {'parameters': p, 'answer': answer, 'quality_input': {'record': record}}
            roles = set()
            for trial in projected_controls(gold, template):
                variant = apply_public_control(record, template, trial)
                values = variant['parameters']
                actual = PUBLIC_PROGRAMS[tid](values)
                spec = validate_spec(variant['question_spec'], values, 0)
                validate_choice(template, actual, spec, parameters=values)
                self.assertEqual(score(gold, actual, template)['success'], trial[0] == 'invariant')
                roles.add(trial[0])
            self.assertEqual(roles, {'changed', 'invariant'})
