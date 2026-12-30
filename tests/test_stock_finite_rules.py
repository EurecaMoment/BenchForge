from unittest import TestCase

from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_finite_rules import PROGRAMS, placement_witness, pose_checks
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


CASES = {
    'C41-T02': ({'geometry': {'include': ['a', 'b'], 'subtract': ['hole']},
                 'dimensions': {'a': [0, 0, 3, 2], 'b': [1, 0, 4, 2], 'hole': [2, 1, 3, 4]},
                 'unit': 'm2'}, {'value': 7, 'unit': 'm2'}),
    'C41-T03': ({'solid': {'kind': 'closed_hollow_box', 'wall': 1}, 'unknown': 'z',
                 'dimensions': {'x': 4, 'y': 5}, 'constraint': {'volume': 24, 'unit': 'cm3'}},
                {'value': 6, 'unit': 'cm'}),
    'C52-T02': ({'state': {'initial': [], 'actions': {'unsafe': {'add': ['bad']},
                                                       'finish': {'remove': ['bad'], 'add': ['done']}},
                            'budget': 2}, 'goal': ['done'], 'forbidden': ['bad'],
                 'plans': {'x': ['unsafe', 'finish'], 'y': ['finish']}}, {'choice_id': 'y'}),
    'C58-T02': ({'observation': {'position_m': [3, 4, 0], 'yaw_deg': 359, 'held_s': 2},
                 'position_goal': {'center_m': [0, 0, 0], 'tolerance_m': 5, 'hold_s': 2},
                 'orientation_goal': {'yaw_deg': 1, 'tolerance_deg': 2}}, {'value': True}),
    'C60-T02': ({'scene': {'points_m': {'a': [1, 1, 1], 'b': [4, 5, 1]}}, 'A': 'a', 'B': 'b',
                 'frame': {'name': 'local', 'axes_world': [[0, 1, 0], [-1, 0, 0], [0, 0, 1]]}},
                {'vector': [4, -3, 0], 'frame': 'local', 'unit': 'm'}),
    'C61-T03': ({'object': [2, 1, 1], 'container': [3, 3, 1], 'count': 4,
                 'packing_rules': {'orientations': [[0, 1, 2], [1, 0, 2]], 'gap': 0}}, {'value': True}),
}


class FiniteRulesTests(TestCase):
    def test_exact_answers_and_projected_controls(self):
        catalog = {t['id']: t for t in catalog_definitions()}
        for tid, (p, expected) in CASES.items():
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            program = PROGRAMS[tid]
            self.assertEqual(program(p), expected)
            record = {'parameters': p, 'provenance': {}, 'question_spec': {}}
            gold = {'answer': expected, 'parameters': p, 'quality_input': {'record': record},
                    'tolerance': {'absolute': 0.001, 'relative': 0}}
            roles = set()
            for projection in projected_controls(gold, template):
                variant = apply_public_control(record, template, projection)
                self.assertEqual(program(variant['parameters']) == expected, projection[0] == 'invariant')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'}, tid)

    def test_packing_witness_and_gap(self):
        p = CASES['C61-T03'][0]
        self.assertEqual(len(placement_witness(p)), 4)
        self.assertIsNone(placement_witness({**p, 'packing_rules': {**p['packing_rules'], 'gap': 1}}))

    def test_pose_diagnostics(self):
        p = CASES['C58-T02'][0]
        obs = {**p['observation'], 'held_s': 1.99, 'yaw_deg': 358}
        self.assertEqual(pose_checks({**p, 'observation': obs}), {'position': True, 'orientation': False, 'hold': False})
