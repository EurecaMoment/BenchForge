from unittest import TestCase

from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_discrete_shapes import PROGRAMS, presentation, missing_projection, matrix_shape
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


PLANE = {'normal': [0, 0, 2], 'offset': 2}
DOT = [[0, 0]]
PAIR = [[0, 0], [1, 0]]
FOLDS = {'size': [4, 2], 'folds': [{'axis': 'x', 'crease': 2, 'side': 1}, {'axis': 'y', 'crease': 1, 'side': -1}]}
HOLES = [[0, 0], [3, 0], [0, 1], [3, 1]]
E, N, W, S = [[1, 0]], [[0, 1]], [[-1, 0]], [[0, -1]]
CASES = {
    'C34-T01': ({'solid': {'sphere_center': [0, 0, 0], 'radius': 3}, 'plane': PLANE,
                 'options': {'a': {'radius_squared': 8}, 'b': {'radius_squared': 9}}}, 'a'),
    'C34-T03': ({'views': {'shell_center': [0, 0, 0], 'inner_radius': 2, 'outer_radius': 3}, 'plane': PLANE,
                 'options': {'a': {'inner_squared': 0, 'outer_squared': 8},
                             'b': {'inner_squared': 3, 'outer_squared': 8}}}, 'b'),
    'C36-T03': ({'gap': 'G', 'views': {'G': {'xy': PAIR, 'xz': PAIR, 'yz': DOT}},
                 'pieces': {'a': [[0, 0, 0]], 'b': [[0, 0, 0], [1, 0, 0]]}}, 'b'),
    'C38-T02': ({'folds': FOLDS, 'cut': N, 'options': {'a': HOLES, 'b': DOT}}, 'a'),
    'C38-T03': ({'folded_state': FOLDS, 'target': HOLES, 'cuts': {'a': [[1, 1]], 'b': N}}, 'b'),
    'C39-T03': ({'object': {'marker': 'P', 'offset_xyz': [1, 0, 0]}, 'axis': [0, 0, 1],
                 'angle': 90, 'options': {'a': [0, 1], 'b': [0, -1]}}, 'a'),
    'C40-T03': ({'observed_views': {'xy': PAIR, 'xz': PAIR}, 'target_view': 'yz',
                 'options': {'a': PAIR, 'b': DOT}}, 'b'),
    'C42-T02': ({'matrix': [[E, N, W], [W, S, None]], 'options': {'a': E, 'b': S}}, 'a'),
    'C42-T03': ({'group': {key: {'before': a, 'after': b} for key, a, b in
                           [('a', E, N), ('b', N, W), ('c', W, S), ('d', S, W)]}}, 'd'),
}


class DiscreteShapesTests(TestCase):
    def test_replay_and_projections(self):
        catalog = {t['id']: t for t in catalog_definitions()}
        for tid, (p, key) in CASES.items():
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            program = PROGRAMS[tid]
            self.assertEqual(program(p), {'choice_id': key})
            record = {'parameters': p, 'provenance': {}, 'question_spec': presentation(tid, p)}
            gold = {'answer': program(p), 'parameters': p, 'quality_input': {'record': record}}
            roles = set()
            for projection in projected_controls(gold, template):
                variant = apply_public_control(record, template, projection)
                self.assertEqual(program(variant['parameters']) == gold['answer'], projection[0] == 'invariant')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'}, tid)

    def test_projection_must_be_forced(self):
        p = CASES['C40-T03'][0]
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            missing_projection({**p, 'observed_views': {'xy': PAIR, 'yz': [[0, 0], [0, 1]]}, 'target_view': 'xz'})

    def test_inconsistent_row_column_rules(self):
        with self.assertRaises(ValueError):
            matrix_shape({'matrix': [[E, N, W], [W, E, None]], 'options': {'a': E, 'b': S}})
