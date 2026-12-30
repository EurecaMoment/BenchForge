from unittest import TestCase

from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_action_geometry import PROGRAMS, presentation
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports
from capabilities.dataset_authoring.answer_contracts import production_binding_issue


START = [0, 0, 0]
GOAL = [4, 0, 0]
BLOCK = [[1, -1, -1], [2, 1, 1]]
SCENE = {'centers_m': {'box': START}, 'obstacles_m': [BLOCK]}
CASES = {
    'C31-T01': ({'scene': {'targets_m': {'button': GOAL}, 'obstacles_m': []},
                 'agent_spec': {'origin_m': START, 'tip_size_m': [1, 1, 1], 'reach_m': 5},
                 'action': 'straight_reach', 'object': 'button'}, {'value': True}),
    'C31-T03': ({'scene': {'gravity_m_s2': 10, 'free_top_approach': True}, 'approach': 'top_centered_x_pinch',
                 'object': {'width_m': 0.1, 'mass_kg': 1, 'friction': 0.5, 'centered_com': True},
                 'gripper': {'min_opening_m': 0.01, 'max_opening_m': 0.2, 'normal_per_pad_n': 10}}, {'value': False}),
    'C50-T01': ({'scene': {**SCENE, 'size_m': [1, 1, 1]}, 'object': 'box', 'goal': GOAL,
                 'actions': {'hit': GOAL, 'near': [0.4, 0, 0], 'touch': [0.5, 0, 0]}}, {'choice_id': 'near'}),
    'C51-T02': ({'scene': {**SCENE, 'goal_m': GOAL, 'yaw_deg': 0, 'diameter_m': 1, 'height_m': 1},
                 'object': 'box', 'orientation': 90,
                 'trajectories': {'hit': [[0, 0, 0, 0], [4, 0, 0, 90]],
                                  'over': [[0, 0, 0, 0], [0, 0, 2, 0], [4, 0, 2, 0], [4, 0, 0, 90]]}},
                {'choice_id': 'over'}),
    'C51-T03': ({'trajectories': {'start_m': START, 'size_m': [1, 1, 1], 'obstacle_m': BLOCK,
                                  'candidates': {'hit': [START, GOAL], 'ok': [START, [0, 0, 2], [4, 0, 2], GOAL]}},
                 'goal': GOAL}, {'choice_id': 'ok'}),
    'C54-T03': ({'scene': {'camera_points_m': {'lamp': [0, 1, 1]}, 'pitch_deg': 0, 'vertical_fov_deg': 80,
                           'horizontal_fov_deg': 80, 'unoccluded': True}, 'target': 'lamp', 'epsilon': 1,
                 'actions': {'a': 45, 'b': -45}}, {'choice_id': 'a'}),
    'C59-T02': ({'state': {'initial': [], 'actions': {'open': {'add': ['done']}}}, 'goal': ['done'],
                 'plans': {'a': {'actions': ['open', 'STOP'], 'success': True},
                           'b': {'actions': ['STOP'], 'success': False}}}, {'choice_id': 'a'}),
    'C59-T03': ({'observation': {'position_m': START, 'target_m': GOAL}, 'tolerance': 1,
                 'actions': {'a': [1, 0, 0], 'b': [-1, 0, 0]}}, {'action': 'a', 'completed': False}),
}


class ActionGeometryTests(TestCase):
    def test_programs_and_controls(self):
        catalog = {t['id']: t for t in catalog_definitions()}
        for tid, (p, expected) in CASES.items():
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            program = PROGRAMS[tid]
            self.assertEqual(program(p), expected)
            record = {'parameters': p, 'provenance': {}, 'question_spec': presentation(tid, p)}
            gold = {'answer': expected, 'parameters': p, 'quality_input': {'record': record}}
            roles = set()
            for projection in projected_controls(gold, template):
                variant = apply_public_control(record, template, projection)
                self.assertEqual(program(variant['parameters']) == expected, projection[0] == 'invariant')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'}, tid)

    def test_contact_and_force_boundary(self):
        reach, pinch = PROGRAMS['C31-T01'], PROGRAMS['C31-T03']
        p = CASES['C31-T01'][0]
        self.assertFalse(reach({**p, 'scene': {**p['scene'], 'obstacles_m': [BLOCK]}})['value'])
        p = CASES['C31-T03'][0]
        self.assertTrue(pinch({**p, 'gripper': {**p['gripper'], 'normal_per_pad_n': 10.1}})['value'])
