"""Count contracts must keep exact arrival and feasible intervals distinct."""
import unittest

from capabilities.dataset_authoring.answer_contracts import (
    AnswerContractError, validate_answer, validate_contract_declaration,
)
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.stock_count_variants import exact_steps, exact_step_trials
from capabilities.task_catalog.registry import contract_reference, catalog_definitions


class StockCountContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        templates = {row['id']: row for row in catalog_definitions()}
        cls.arrival = templates['C64-T02']
        cls.interval = templates['C35-T03']

    def test_complete_step_divisibility(self):
        for length, step, expected in [
            (0, 2, 0), (0.3, 0.1, 3), (0.30000000000000004, 0.1, 'impossible'),
            (1, 4, 'impossible'), (10**32 + 1, 10, 'impossible'), (10**32, 10, 10**31),
        ]:
            with self.subTest(length=length, step=step):
                answer = exact_steps({'length': length, 'step': step})
                self.assertEqual(answer, {'value': expected})
                validate_answer(self.arrival, answer)
        for length, step in [(True, 1), (1, False), (-1, 1), (1, 0), (1, float('inf')), (float('nan'), 1)]:
            with self.subTest(length=length, step=step), self.assertRaises(ValueError):
                exact_steps({'length': length, 'step': step})

    def test_impossibility_is_an_explicit_answer(self):
        gold = {'answer': {'value': 'impossible'}, **contract_reference('C64-T02', template=self.arrival)}
        for literal in ['impossible', 'cannot arrive exactly']:
            self.assertTrue(score(gold, {'value': literal}, self.arrival)['success'])
        self.assertFalse(score(gold, {'value': 0}, self.arrival)['success'])
        for value in [False, 1.0, -1, None, '3', 'Impossible', 'not possible', []]:
            with self.subTest(value=value), self.assertRaises(AnswerContractError):
                score(gold, {'value': value}, self.arrival)

    def test_arrival_controls_replay(self):
        for length, step in [(0, 1), (3, 2), (4, 2)]:
            parameters = {'length': length, 'step': step}
            gold = {'answer': exact_steps(parameters)}
            outcomes = {
                score(gold, exact_steps({**parameters, field: value}), self.arrival)['success']
                for field, value in exact_step_trials(parameters) if value != parameters[field]
            }
            self.assertEqual(outcomes, {False} if length == 4 else {True, False})

    def test_range_requires_both_endpoints(self):
        answer = {'minimum': 4, 'maximum': 8, 'unique': False}
        gold = {'answer': answer, **contract_reference('C35-T03', template=self.interval)}
        self.assertTrue(score(gold, answer, self.interval)['success'])
        unique = {'minimum': 4, 'maximum': 4, 'unique': True}
        result = score(gold, unique, self.interval)
        self.assertFalse(result['success'])
        self.assertTrue(result['minimum_correct'])
        self.assertFalse(result['maximum_correct'])
        self.assertFalse(result['unique_correct'])
        for values in [
            {'minimum': True}, {'maximum': 8.0}, {'minimum': -1}, {'minimum': 9},
            {'unique': 0}, {'unique': True}, {'maximum': 4}, {'extra': 1},
        ]:
            with self.subTest(values=values), self.assertRaises(AnswerContractError):
                score(gold, {**answer, **values}, self.interval)
        with self.assertRaises(AnswerContractError):
            validate_contract_declaration({**self.interval, 'output_schema': {'minimum': 'integer'}})
