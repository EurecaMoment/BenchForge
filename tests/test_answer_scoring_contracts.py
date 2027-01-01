"""Published static answer formats accept correct and equivalent answers only."""
from copy import deepcopy
import json
from unittest import TestCase

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.answer_contracts import AnswerContractError
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.task_catalog.benchmark import catalog_definitions


class AnswerScoringContracts(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {}
        for template in catalog_definitions():
            if template['id'] == 'P003-T01':
                cls.templates['text'] = template
            else:
                cls.templates.setdefault(template['output_kind'], template)

    def examples(self):
        grid = [['free'] * 10 for _ in range(10)]
        return {
            'boolean': ({'value': False}, {'value': True}),
            'integer': ({'value': 2}, {'value': 3}),
            'label': ({'label': 'left'}, {'label': 'right'}),
            'numeric': ({'value': .7, 'unit': 'm'}, {'value': .9, 'unit': 'm'}),
            'angle': ({'degrees': 10}, {'degrees': 20}),
            'vector3': ({'vector': [1, 2, 3], 'unit': 'm', 'frame': 'worldXYZ'},
                        {'vector': [1, 2, 3], 'unit': 'm', 'frame': 'camera'}),
            'point2d': ({'point': [0, 0]}, {'point': [2.01, 0]}),
            'box2d': ({'box': [0, 0, 1, 1]}, {'box': [2, 2, 3, 3]}),
            'boxes2d': ({'detections': [{'class': 'chair', 'box': [0, 0, 1, 1]}]},
                        {'detections': [{'class': 'table', 'box': [0, 0, 1, 1]}]}),
            'boxes3d': ({'detections': [{'class': 'chair', 'center': [0, 0, 0], 'size': [1, 1, 1]}]},
                        {'detections': [{'class': 'chair', 'center': [2, 0, 0], 'size': [1, 1, 1]}]}),
            'choice': ({'choice_id': 'A'}, {'choice_id': 'B'}),
            'id_set': ({'ids': ['a', 'b']}, {'ids': ['a', 'c']}),
            'ordered_ids': ({'sequence': ['a', 'b']}, {'sequence': ['b', 'a']}),
            'ordered_groups': ({'groups': [['a', 'b'], ['c']]},
                               {'groups': [['c'], ['a', 'b']]}),
            'location': ({'location': 'room-a'}, {'location': 'room-b'}),
            'action_and_stop': ({'action': 'STOP', 'completed': True},
                                {'action': 'STOP', 'completed': False}),
            'action_sequence': ({'actions': [{'action': 'wait'}]},
                                {'actions': [{'action': 'close'}]}),
            'add_remove': ({'add': ['a'], 'remove': ['b']},
                           {'add': ['b'], 'remove': ['a']}),
            'grid_map': ({'grid': grid, 'objects': {'a': [1, 1]}},
                         {'grid': grid, 'objects': {'a': [1, 2]}}),
            'boxes_and_text': (
                {'objects': [{'id': 'a', 'box3d': {'center': [0, 0, 0], 'size': [1, 1, 1]},
                              'description': f'{historic.center_at}{historic.open_paren}0,0,0{historic.close_paren}{historic.meter}'}]},
                {'objects': [{'id': 'a', 'box3d': {'center': [0, 0, 0], 'size': [1, 1, 1]},
                              'description': f'{historic.center_at}{historic.open_paren}1,0,0{historic.close_paren}{historic.meter}'}]}),
            'text': ({'text': historic.left}, {'text': historic.right}),
        }

    def test_static_answer_kinds_have_correct_wrong_and_format_rejection(self):
        for kind, (answer, wrong) in self.examples().items():
            template = self.templates[kind]
            gold = {'answer': answer, 'tolerance': {'absolute': .1, 'relative': 0}}
            with self.subTest(kind=kind):
                self.assertTrue(score(gold, deepcopy(answer), template)['success'])
                self.assertFalse(score(gold, wrong, template)['success'])
                with self.assertRaises(AnswerContractError):
                    score(gold, {'undeclared': True}, template)
                with self.assertRaises(AnswerContractError):
                    score(gold, [], template)

    def test_unordered_and_periodic_equivalence_preserve_success(self):
        cases = [
            ('id_set', {'ids': ['a', 'b']}, {'ids': ['b', 'a']}),
            ('choice', {'choice_id': ['A', 'B']}, {'choice_id': ['B', 'A']}),
            ('choice', {'choice_id': ['A']}, {'choice_id': 'A'}),
            ('ordered_groups', {'groups': [['a', 'b'], ['c']]},
                               {'groups': [['b', 'a'], ['c']]}),
            ('text', {'text': historic.left}, {'text': f' A {historic.at} B {historic.possessive_left_side}{historic.period} '}),
            ('angle', {'degrees': 180}, {'degrees': -180}),
            ('boxes2d', {'detections': [
                {'class': 'chair', 'box': [0, 0, 1, 1]},
                {'class': 'table', 'box': [2, 2, 3, 3]}]},
                {'detections': [
                    {'class': 'table', 'box': [2, 2, 3, 3]},
                    {'class': 'chair', 'box': [0, 0, 1, 1]}]}),
        ]
        for kind, answer, equivalent in cases:
            with self.subTest(kind=kind):
                self.assertTrue(score({'answer': answer, 'tolerance': {'absolute': .02}},
                                      equivalent, self.templates[kind])['success'])

    def test_geometric_thresholds_and_false_positive_detections(self):
        self.assertTrue(score({'answer': {'point': [0, 0]}}, {'point': [2, 0]},
                              self.templates['point2d'])['success'])
        box = {'box': [0, 0, 1, 1]}
        self.assertTrue(score({'answer': box}, {'box': [0, 0, 2, 1]},
                              self.templates['box2d'])['success'])
        self.assertFalse(score({'answer': box}, {'box': [0, 0, 2.01, 1]},
                               self.templates['box2d'])['success'])
        detection = {'class': 'chair', 'box': [0, 0, 1, 1]}
        result = score({'answer': {'detections': [detection]}},
                       {'detections': [detection, detection]}, self.templates['boxes2d'])
        self.assertFalse(result['success'])
        self.assertEqual(result['false_positive'], 1)
        self.assertTrue(score({'answer': {'detections': []}}, {'detections': []},
                              self.templates['boxes2d'])['success'])

    def test_shortest_path_accepts_alternative_optimum_and_rejects_detour(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C71-T01')
        parameters = {'grid': [[0, 0], [0, 0]], 'start': [0, 0], 'goal': [1, 1]}
        answer = {'path': [[0, 0], [0, 1], [1, 1]], 'cost': 2}
        gold = {'answer': answer, 'parameters': parameters}
        alternative = {'path': [[0, 0], [1, 0], [1, 1]], 'cost': 2}
        detour = {'path': [[0, 0], [0, 1], [0, 0], [1, 0], [1, 1]], 'cost': 4}
        self.assertTrue(score(gold, alternative, template)['success'])
        self.assertFalse(score(gold, detour, template)['success'])
        self.assertFalse(score(gold, {**alternative, 'cost': 3}, template)['success'])

    def test_scoring_receipts_roundtrip_as_strict_json(self):
        for kind, (answer, _) in self.examples().items():
            with self.subTest(kind=kind):
                receipt = score({'answer': answer, 'tolerance': {'absolute': .1, 'relative': 0}},
                                deepcopy(answer), self.templates[kind])
                self.assertEqual(json.loads(json.dumps(receipt, allow_nan=False)), receipt)

    def test_numeric_length_aliases_preserve_scale_and_tolerance(self):
        template = self.templates['numeric']
        gold = {'answer': {'value': 7.694459466254072, 'unit': 'm'},
                'tolerance': {'absolute': .02, 'relative': .05}}
        self.assertTrue(score(gold, {'value': 7.56, 'unit': 'meter'}, template)['success'])
        self.assertTrue(score(gold, {'value': 7.56, 'unit': historic.meter}, template)['success'])
        self.assertFalse(score(gold, {'value': 7.56, 'unit': 'cm'}, template)['success'])
        self.assertFalse(score(gold, {'value': 6, 'unit': 'meter'}, template)['success'])
        gold['answer'] = {'value': 1, 'unit': 'meter'}
        self.assertTrue(score(gold, {'value': 1, 'unit': 'm'}, template)['success'])
        self.assertFalse(score(gold, {'value': 1, 'unit': 'unknown'}, template)['success'])

    def test_numeric_tolerance_includes_the_boundary(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
        gold = {'answer': {'value': 1, 'unit': 'm'},
                'tolerance': {'absolute': .125, 'relative': 0}}
        for value, expected in [(1.124, True), (1.125, True), (1.126, False)]:
            with self.subTest(value=value):
                self.assertEqual(score(gold, {'value': value, 'unit': 'm'}, template)['success'], expected)

    def test_vector_scales_axes_and_blind_recovery_are_independent(self):
        from capabilities.evaluation.benchmark.delivery_quality import (
            QualityWorkRequired, check_blind_response, control_preserves,
        )

        template = self.templates['vector3']
        truth = {'vector': [1, 2, 3], 'unit': 'm', 'frame': 'world XYZ'}
        gold = {'answer': truth, 'tolerance': {'absolute': .02}}
        proof = {'result': {'status': 'answerable', 'answer': truth}}
        for unit, frame in [('meters', 'world XYZ'), ('m', 'world XYZ meters'), ('metre', 'world XYZ')]:
            answer = {**truth, 'vector': [1.0005, 2, 3], 'unit': unit, 'frame': frame}
            self.assertTrue(score(gold, answer, template)['success'])
            proof['result']['answer'] = answer
            check_blind_response(gold, proof, template)
        for value, fields in [({'frame': 'world XZY'}, ['frame']), ({'unit': 'cm'}, ['unit']),
                              ({'frame': 'world XYZ mm'}, ['frame']),
                              ({'unit': 'km', 'frame': 'camera XYZ'}, ['unit', 'frame'])]:
            answer = {**truth, **value}
            self.assertEqual(score(gold, answer, template)['format_error_fields'], fields)
            with self.assertRaisesRegex(ValueError, 'measurement format'):
                control_preserves(gold, template, {'oracle': answer}, None)
            proof['result']['answer'] = answer
            for attempt, check in [(1, 'independent_review'), (3, 'answer_instructions')]:
                with self.assertRaises(QualityWorkRequired) as failure:
                    check_blind_response(gold, {**proof, 'attempt': attempt}, template)
                self.assertEqual(failure.exception.check, check)
                self.assertEqual(failure.exception.format_fields, fields)
        proof['result']['answer'] = {**truth, 'unit': 'meters', 'vector': [1.021, 2, 3]}
        with self.assertRaises(QualityWorkRequired) as failure:
            check_blind_response(gold, proof, template)
        self.assertEqual(failure.exception.check, 'blind_answer_disagreement')

    def test_route_without_reported_cost_must_still_be_shortest(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C71-T01')
        gold = {'answer': {'path': [[0, 0], [0, 1], [1, 1]], 'cost': 2},
                'parameters': {'grid': [[0, 0], [0, 0]], 'start': [0, 0], 'goal': [1, 1]}}
        self.assertTrue(score(gold, {'path': [[0, 0], [1, 0], [1, 1]]}, template)['success'])
        self.assertFalse(score(gold, {'path': [[0, 0], [0, 1], [0, 0], [1, 0], [1, 1]]},
                               template)['success'])

    def test_multiple_choice_requires_the_complete_set(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C02-T02')
        gold = {'answer': {'choice_id': ['A', 'B']}}
        self.assertTrue(score(gold, {'choice_id': ['B', 'A']}, template)['success'])
        self.assertFalse(score(gold, {'choice_id': 'A'}, template)['success'])
        self.assertFalse(score(gold, {'choice_id': ['A', 'B', 'C']}, template)['success'])
