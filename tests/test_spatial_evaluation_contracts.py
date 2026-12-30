"""Spatial answer submissions preserve ordering and unique question identities."""
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from capabilities.evaluation.spatial.evaluation import evaluate
from capabilities.dataset_authoring.answer_scoring import score as score_answer
from storage.artifacts import jsonl, read, rows


score = partial(score_answer, protocol="spatial")


class SpatialOrderingTests(unittest.TestCase):
    def setUp(self):
        self.authority = {'scorer': 'ordering', 'answer': ['a', 'b', 'c'],
                          'facts': [['a', 'left_of', 'b']]}

    def test_equivalent_orders_obey_the_same_partial_order(self):
        for prediction in (['a', 'b', 'c'], ['c', 'a', 'b'], '["a","c","b"]'):
            with self.subTest(prediction=prediction):
                self.assertTrue(score(self.authority, prediction)['success'])

    def test_duplicate_missing_extra_and_reversed_elements_fail(self):
        for prediction in (['a', 'a', 'b', 'c'], ['a', 'a', 'b'], ['a', 'b'], ['a', 'b', 'c', 'd'],
                           ['b', 'a', 'c'], ['a', 'b', None], 'invalid json', None):
            with self.subTest(prediction=prediction):
                result = score(self.authority, prediction)
                self.assertFalse(result['success'])
                self.assertEqual(result['score'], 0.)

    def test_impossible_order_requires_the_explicit_null_answer(self):
        authority = {**self.authority, 'answer': None}
        self.assertTrue(score(authority, None)['success'])
        self.assertFalse(score(authority, [])['success'])


class SpatialScoreBoundaryTests(unittest.TestCase):
    def test_numeric_tolerance_includes_exact_boundary(self):
        authority = {'answer': 1.0, 'scorer': 'numeric', 'tolerance': .125}
        self.assertTrue(score(authority, 1.125)['success'])
        self.assertFalse(score(authority, 1.126)['success'])

    def test_path_requires_waypoint_and_optimal_cost(self):
        def edge(a, b, cost):
            return {'a': a, 'b': b, 'cost': cost, 'width': 1, 'open': True}
        graph = {'nodes': ['a', 'b', 'c', 'd'], 'directed': False, 'body_width': 1,
                 'edges': [edge('a', 'b', 1), edge('b', 'c', 1), edge('a', 'c', 2), edge('a', 'd', 1)]}
        authority = {'scorer': 'path', 'answer': ['a', 'b', 'c'], 'path_graph': graph,
                     'path_rule': {'start': 'a', 'goal': 'c', 'waypoint': 'b',
                                   'feasible': True, 'optimal_cost': 2}}
        self.assertTrue(score(authority, ['a', 'b', 'c'])['success'])
        self.assertFalse(score(authority, ['a', 'c'])['success'])
        self.assertFalse(score(authority, ['a', 'd', 'a', 'b', 'c'])['success'])

    def test_a_successful_plan_cannot_include_a_precondition_violation(self):
        from capabilities.dataset_authoring.spatial.generation import make_item
        from capabilities.task_catalog.registry import profile_templates

        template = next(row for row in profile_templates() if row['id'] == 'N22.plan.reliable.v1')
        _, authority = make_item(template, 500, 1, 'scene')
        self.assertTrue(score(authority, authority['answer'])['success'])
        self.assertFalse(score(authority, [{'action': 'release'}] + authority['answer'])['success'])


class SpatialEvaluationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.dataset = self.root / 'dataset'
        self.partition = self.dataset / 'curriculum_dev'
        self.partition.mkdir(parents=True)
        self.output = self.root / 'output'
        self.output.mkdir()
        self.question = {'id': 'q1', 'template_id': 'N01.distance',
                         'capabilities': ['N01'], 'scene_group': 'scene',
                         'partition': 'curriculum_dev', 'input_mode': 'structured',
                         'difficulty': 1, 'condition': 'natural'}
        self.truth = {'id': 'q1', 'scorer': 'numeric', 'answer': 1}
        self.questions = [self.question]
        self.authority = [self.truth]

    def evaluate(self, predictions):
        jsonl(self.partition / 'questions.jsonl', self.questions)
        jsonl(self.partition / 'authority.jsonl', self.authority)
        jsonl(self.root / 'predictions.jsonl', predictions)
        return evaluate({'dataset': str(self.dataset),
                         'predictions': str(self.root / 'predictions.jsonl')}, self.output)

    def test_duplicate_and_unknown_prediction_ids_reject_before_outputs(self):
        for predictions in ([{'id': 'q1', 'prediction': 0}, {'id': 'q1', 'prediction': 1}],
                            [{'id': 'q1', 'prediction': 1}, {'id': 'unknown', 'prediction': 1}]):
            with self.subTest(predictions=predictions), self.assertRaises(ValueError):
                self.evaluate(predictions)
            self.assertFalse((self.output / 'feedback.jsonl').exists())
            self.assertFalse((self.output / 'report.json').exists())

    def test_questions_and_authority_have_unique_matching_ids(self):
        for questions, authority in (([self.question, self.question], [self.truth]),
                                     ([self.question], [self.truth, self.truth]),
                                     ([self.question], []),
                                     ([self.question], [{**self.truth, 'id': 'other'}]),
                                     ([], [])):
            self.questions, self.authority = questions, authority
            with self.subTest(questions=questions, authority=authority), self.assertRaises(ValueError):
                self.evaluate([])

    def test_missing_prediction_is_recorded_as_wrong(self):
        result = self.evaluate([])
        feedback = rows(result['feedback'])
        self.assertEqual(len(feedback), 1)
        self.assertEqual(feedback[0]['error'], 'missing_prediction')
        self.assertFalse(feedback[0]['success'])
        self.assertEqual(read(result['report'])['macro_success'], 0.)

    def test_valid_submission_scores_and_writes_readable_results(self):
        result = self.evaluate([{'id': 'q1', 'prediction': 1}])
        self.assertEqual(read(result['report'])['macro_success'], 1.)
        self.assertTrue(rows(result['feedback'])[0]['success'])

    def test_invalid_sensor_action_cannot_abort_a_valid_interactive_peer(self):
        from capabilities.dataset_authoring.spatial.generation import make_item
        from capabilities.task_catalog.registry import profile_templates

        template = next(row for row in profile_templates()
                        if row['id'] == 'N26.budget_query.delayed_feedback.v1')
        question, authority = make_item(template, 33001, 2, 'scene')
        self.questions = [{**question, 'id': key, 'partition': 'curriculum_dev'}
                          for key in ('bad', 'valid')]
        self.authority = [{**authority, 'id': key} for key in ('bad', 'valid')]
        demonstration = [step['action'] for step in authority['demonstration']['trajectory']]
        for sensor in ('absent', [], {}, 42, None):
            with self.subTest(sensor=sensor):
                result = self.evaluate([
                    {'id': 'bad', 'prediction': [{'action': 'observe', 'sensor_id': sensor}]},
                    {'id': 'valid', 'prediction': demonstration},
                ])
                feedback = rows(result['feedback'])
                self.assertEqual([row['success'] for row in feedback], [False, True])
                self.assertEqual(feedback[0]['error'], 'invalid_action')
                self.assertEqual(read(result['report'])['macro_success'], .5)

    def test_numeric_ids_are_compared_using_the_shared_identity_rule(self):
        self.questions = [{**self.question, 'id': 1}]
        self.authority = [{**self.truth, 'id': 1}]
        result = self.evaluate([{'id': '1', 'prediction': 1}])
        self.assertEqual(read(result['report'])['macro_success'], 1.)


if __name__ == '__main__':
    unittest.main()
