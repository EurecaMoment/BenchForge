from unittest import TestCase

from capabilities.dataset_authoring.stock_linkage import direction, joint_velocity
from tests.stock_controls import check_programs


PARAMETERS = {
    'diagram': {'joints': {'A': [0, 0], 'B': [0, 1], 'C': [3, 1], 'D': [3, 0]},
                'bars': [['A', 'B'], ['B', 'C'], ['C', 'D']],
                'options': {'a': 'up', 'b': 'right', 'c': 'down', 'd': 'left'}},
    'pivots': ['A', 'D'], 'target': 'C', 'input_motion': {'pivot': 'A', 'joint': 'B', 'omega_rad_s': 2},
}


class LinkageTests(TestCase):
    def test_velocity_and_controls(self):
        x, y = joint_velocity(PARAMETERS)
        self.assertAlmostEqual(x, -2.)
        self.assertAlmostEqual(y, 0.)
        cases = {'C45-T03': (PARAMETERS, {'choice_id': 'd'})}
        check_programs(self, cases, {'C45-T03': direction})

    def test_missing_link_and_dead_center(self):
        diagram = PARAMETERS['diagram']
        for edited in ({'bars': diagram['bars'][:-1]},
                       {'joints': {'A': [0, 0], 'B': [1, 0], 'C': [2, 0], 'D': [3, 0]}}):
            with self.assertRaisesRegex(ValueError, 'Singular'):
                direction({**PARAMETERS, 'diagram': {**diagram, **edited}})
