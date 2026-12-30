"""Public route programs, candidate boundaries and S5 projection replay."""

from unittest import TestCase

from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.dataset_authoring.stock_route_variants import local_instruction, minimum_cost_route
from capabilities.task_catalog.catalog_source import catalog_definitions


class StockRouteTests(TestCase):
    def setUp(self):
        self.weighted = {
            'map': {'nodes': ['S', 'A', 'B', 'G'],
                    'edges_directed': [['S', 'A'], ['A', 'G'], ['S', 'B'], ['S', 'G']],
                    'edges_undirected': [['G', 'B']]},
            'costs': [['S', 'A', 0.1], ['A', 'G', 0.2], ['S', 'B', 0.4], ['G', 'B', 0], ['S', 'G', 0]],
            'routes': {'viaA': ['S', 'A', 'G'], 'viaB': ['S', 'B', 'G'], 'illegal': ['S', 'B', 'A', 'G']},
            'start': 'S', 'goal': 'G',
        }
        self.local = {
            'position': [2, 3], 'heading': 'east', 'route': [[2, 3], [2, 4], [3, 4]],
            'actions': {'go': 'forward', 'cw': 'right', 'ccw': 'left', 'back': 'turn around'},
        }

    def test_minimum_among_candidates_excludes_illegal_and_unlisted_shortcuts(self):
        self.assertEqual(minimum_cost_route(self.weighted), {'choice_id': 'viaA'})
        bad = {'reverse': ['G', 'A', 'S'], 'illegal': ['S', 'A', 'B', 'G']}
        with self.assertRaisesRegex(ValueError, 'No traversable'):
            minimum_cost_route({**self.weighted, 'routes': bad})

    def test_exact_decimal_tie_and_malformed_costs(self):
        costs = self.weighted['costs']
        tied = [*costs[:2], ['S', 'B', 0.3], *costs[3:]]
        with self.assertRaisesRegex(ValueError, 'tie'):
            minimum_cost_route({**self.weighted, 'costs': tied})
        for invalid in (costs[:-1], [*costs, ['B', 'G', 0]], [*costs, ['A', 'S', 0]],
                        *([['S', 'A', cost], *costs[1:]] for cost in (True, -1, float('inf')))):
            with self.subTest(costs=invalid), self.assertRaises(ValueError):
                minimum_cost_route({**self.weighted, 'costs': invalid})

    def test_local_rotation_and_invalid_successors(self):
        for heading, expected in [('north', 'go'), ('east', 'ccw'), ('south', 'back'), ('west', 'cw')]:
            self.assertEqual(local_instruction({**self.local, 'heading': heading}), {'choice_id': expected})
        for route in ([[2, 3]], [[2, 2], [2, 3]], [[2, 3], [3, 4]], [[2, 3], [2, 4], [2, 6]]):
            with self.assertRaises(ValueError):
                local_instruction({**self.local, 'route': route})

    def test_structured_unit_motion_is_equivalent_and_multi_step_motion_is_not(self):
        actions = {'go': {'forward': 1}, 'cw': {'turn': 'right'},
                   'ccw': {'turn': 'left'}, 'back': {'turn': 'around'}}
        self.assertEqual(local_instruction({**self.local, 'actions': actions}), {'choice_id': 'ccw'})
        degree_actions = {'go': {'forward_cells': 1}, 'cw': {'turn_deg': -90},
                          'ccw': {'turn_deg': 90}, 'back': {'turn_deg': 180}}
        self.assertEqual(local_instruction({**self.local, 'actions': degree_actions}), {'choice_id': 'ccw'})
        self.assertEqual(local_instruction({**self.local, 'heading': 90, 'actions': degree_actions}),
                         {'choice_id': 'go'})
        actions['go'] = {'forward': 2}
        with self.assertRaisesRegex(ValueError, 'one unit step'):
            local_instruction({**self.local, 'actions': actions})

    def test_changed_and_preserved_controls_recompute_from_the_projected_parameters(self):
        templates = {row['id']: row for row in catalog_definitions()}
        for tid, parameters, program in [('C53-T02', self.weighted, minimum_cost_route),
                                         ('C53-T03', self.local, local_instruction)]:
            template = templates[tid]
            record = {'parameters': parameters, 'provenance': {}, 'question_spec': {}}
            gold = {'answer': program(parameters), 'parameters': parameters, 'quality_input': {'record': record}}
            roles = set()
            for projection in projected_controls(gold, template):
                projected = apply_public_control(record, template, projection)
                self.assertEqual(program(projected['parameters']) == gold['answer'], projection[0] == 'invariant')
                self.assertEqual(projected['question_spec']['parameter_bindings'], projected['parameters'])
                self.assertEqual(projected['question_spec']['response'], 'Return one option ID.')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'})


class PublicGridRouteBindingTests(TestCase):
    def test_distinct_grid_queries_render_different_public_questions(self):
        from capabilities.dataset_authoring.collection_recovery import candidate_identity, prepare_parameters
        from capabilities.task_catalog.catalog_source import catalog_definitions

        template = next(row for row in catalog_definitions() if row['id'] == 'C71-T01')
        params = {'grid': [[0, 0], [1, 0]], 'start': [0, 0], 'goal': [0, 1]}
        spec = {'stem': 'Find a shortest route.', 'context': ['Use the given map.'],
                'conditions': ['Use four-neighbor moves.'], 'options': [], 'media_labels': [],
                'response': 'Return ordered grid cells.'}
        first = {'parameters': params, 'question_spec': dict(spec), 'provenance': {}}
        second = {'parameters': {**params, 'goal': [1, 1]}, 'question_spec': dict(spec), 'provenance': {}}
        self.assertNotEqual(candidate_identity(template, first, '.')[1],
                            candidate_identity(template, second, '.')[1])
        prepare_parameters(template, first)
        prepare_parameters(template, first)
        context = first['question_spec']['context']
        self.assertEqual(len(context), 2)
        self.assertIn('Start [0, 0]. Goal [0, 1].', context[-1])
        self.assertIn('00\n10', context[-1])
        self.assertNotIn('Return ordered grid cells.', context[-1])
