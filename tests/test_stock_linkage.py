from unittest import TestCase

from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_linkage import direction, joint_velocity
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports
from capabilities.dataset_authoring.answer_contracts import production_binding_issue


PARAMETERS = {
    'diagram': {'joints': {'A': [0, 0], 'B': [0, 1], 'C': [3, 1], 'D': [3, 0]},
                'bars': [['A', 'B'], ['B', 'C'], ['C', 'D']],
                'options': {'a': 'up', 'b': 'right', 'c': 'down', 'd': 'left'}},
    'pivots': ['A', 'D'], 'target': 'C', 'input_motion': {'pivot': 'A', 'joint': 'B', 'omega_rad_s': 2},
}


class LinkageTests(TestCase):
    def test_velocity_and_controls(self):
        tid = 'C45-T03'
        template = next(t for t in catalog_definitions() if t['id'] == tid)
        self.assertIsNone(production_binding_issue(template, supports(tid)))
        x, y = joint_velocity(PARAMETERS)
        self.assertAlmostEqual(x, -2.)
        self.assertAlmostEqual(y, 0.)
        record = {'parameters': PARAMETERS, 'provenance': {}, 'question_spec': {}}
        gold = {'answer': {'choice_id': 'd'}, 'parameters': PARAMETERS, 'quality_input': {'record': record}}
        self.assertEqual(direction(PARAMETERS), gold['answer'])
        roles = set()
        for projection in projected_controls(gold, template):
            variant = apply_public_control(record, template, projection)
            self.assertEqual(direction(variant['parameters']) == gold['answer'], projection[0] == 'invariant')
            roles.add(projection[0])
        self.assertEqual(roles, {'changed', 'invariant'})

    def test_missing_link_and_dead_center(self):
        diagram = PARAMETERS['diagram']
        for edited in ({'bars': diagram['bars'][:-1]},
                       {'joints': {'A': [0, 0], 'B': [1, 0], 'C': [2, 0], 'D': [3, 0]}}):
            with self.assertRaisesRegex(ValueError, 'Singular'):
                direction({**PARAMETERS, 'diagram': {**diagram, **edited}})
