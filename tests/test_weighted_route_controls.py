import unittest

from capabilities.dataset_authoring.stock_route_variants import (
    minimum_cost_route, require_weighted_route_comparison, weighted_trials,
)
from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.dataset_authoring.route_graph import shortest_grid
from capabilities.evaluation.benchmark.delivery_quality import intervention_issue
from capabilities.task_catalog.benchmark import all_templates


class WeightedRouteControlTests(unittest.TestCase):
    def setUp(self):
        self.parameters = {
            'map': {'nodes': ['a', 'b', 'c', 'd', 'e'],
                    'edges_directed': [['a', 'b'], ['b', 'd'], ['a', 'c'], ['c', 'd'], ['b', 'e'], ['e', 'b']]},
            'costs': [['a', 'b', 1], ['b', 'd', 1], ['a', 'c', 2], ['c', 'd', 2], ['b', 'e', 1], ['e', 'b', 1]],
            'start': 'a', 'goal': 'd', 'routes': {'first': ['a', 'b', 'd'], 'second': ['a', 'c', 'd']},
        }

    def test_rejects_a_single_feasible_route_before_question_authoring(self):
        self.parameters['routes']['second'] = ['a', 'c', 'b', 'd']
        self.assertEqual(minimum_cost_route(self.parameters), {'choice_id': 'first'})
        with self.assertRaisesRegex(ValueError, 'at least two traversable candidate routes'):
            require_weighted_route_comparison(self.parameters)

    def test_rejects_a_pure_detour_and_accepts_a_competing_path(self):
        require_weighted_route_comparison(self.parameters)
        self.assertTrue(list(weighted_trials(self.parameters)))
        self.parameters['routes']['second'] = ['a', 'b', 'e', 'b', 'd']
        with self.assertRaisesRegex(ValueError, 'merely adds a detour'):
            require_weighted_route_comparison(self.parameters)

    def test_control_receipt_names_the_effective_solver_inputs(self):
        record = {'intervention': {'parameters': {'map': {}}, 'reason': 'Add one edge.'}}
        self.assertIn('costs, map', intervention_issue(record, {'map', 'costs'}))
        record['intervention']['parameters']['costs'] = {}
        self.assertIsNone(intervention_issue(record, {'map', 'costs'}))


class ShortestGridControlTests(unittest.TestCase):
    def test_destination_and_grid_controls_replay_the_public_map(self):
        template = next(row for row in all_templates() if row['id'] == 'C71-T01')
        for grid in ([[0, 0, 0], [0, 1, 0]], [[0, 1, 0], [0, 1, 0]]):
            with self.subTest(grid=grid):
                p = {'grid': grid, 'start': [0, 0], 'goal': [0, 2]}
                record = {'parameters': p, 'question_spec': {'parameter_bindings': p},
                          'provenance': {}, 'media': ['view.png']}
                gold = {'template_id': template['id'], 'parameters': p, 'answer': shortest_grid(p),
                        'quality_input': {'record': record}}
                trials = {trial[0]: trial for trial in projected_controls(gold, template)}
                self.assertEqual(set(trials), {'changed', 'invariant'})
                changed = apply_public_control(record, template, trials['changed'])
                invariant = apply_public_control(record, template, trials['invariant'])
                self.assertNotEqual(shortest_grid(changed['parameters']), gold['answer'])
                self.assertEqual(shortest_grid(invariant['parameters']), gold['answer'])
                self.assertEqual(changed['question_spec']['parameter_bindings'], changed['parameters'])
                self.assertIn(str(changed['parameters']['goal']), changed['question_spec']['stem'])
                self.assertIn('shows the baseline', invariant['question_spec']['context'][0])
                self.assertEqual(record['parameters'], p)
