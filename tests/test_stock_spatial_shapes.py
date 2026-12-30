from unittest import TestCase

from capabilities.dataset_authoring.question_controls import projected_controls, apply_public_control
from capabilities.dataset_authoring.stock_spatial_shapes import PROGRAMS, edge_endpoints, opposite, presentation, rigid_rotation
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


NET = {'A': [0, 0], 'B': [1, 0], 'C': [2, 0], 'D': [3, 0], 'E': [1, 1], 'F': [1, -1]}
DOT = [[0, 0]]
BAR = [[0, 0], [1, 0]]
BASIS = {'x': [1, 0, 0], 'y': [0, 1, 0], 'z': [0, 0, 1]}
CASES = {
    'C36-T02': ({'pairs': {'a': [BAR, BAR], 'b': [DOT, BAR], 'c': [DOT, DOT]},
                 'target': {'cells': [[0, 0], [0, 1], [1, 0]], 'rotations': [0, 90]}}, 'b'),
    'C37-T02': ({'net': NET, 'solid': 'cube', 'face': 'A'}, 'C'),
    'C37-T03': ({'net': NET, 'edge': 'A.W'}, 'D.E'),
    'C39-T02': ({'reference': BASIS, 'options': {'a': {**BASIS, 'x': [-1, 0, 0]},
                                                'b': {**BASIS, 'x': [0, 1, 0], 'y': [-1, 0, 0]},
                                                'c': {**BASIS, 'x': [2, 0, 0]}}}, 'b'),
    'C40-T02': ({'object': [[0, 0, 0], [0, 0, 1], [1, 0, 1]],
                 'camera_spec': {'right': 'x', 'up': 'y', 'depth': 'z', 'projection': 'orthographic'},
                 'options': {'a': DOT, 'b': BAR, 'c': [[0, 0], [-1, 0]]}}, 'b'),
    'C50-T02': ({'object': {'yaw_deg': 170, 'symmetry_period_deg': 180}, 'orientation': 10,
                 'rotations': {'a': -10, 'b': -160, 'c': 80}}, 'b'),
}


class ShapeTests(TestCase):
    def test_replay_and_projections(self):
        catalog = {row['id']: row for row in catalog_definitions()}
        for tid, (p, key) in CASES.items():
            template = catalog[tid]
            self.assertIsNone(production_binding_issue(template, supports(tid)))
            program = PROGRAMS[tid]
            self.assertEqual(program(p), {'choice_id': key})
            record = {'parameters': p, 'provenance': {}, 'question_spec': presentation(tid, p)}
            gold = {'parameters': p, 'answer': program(p), 'quality_input': {'record': record}}
            roles = set()
            for projection in projected_controls(gold, template):
                variant = apply_public_control(record, template, projection)
                self.assertEqual(program(variant['parameters']) == gold['answer'], projection[0] == 'invariant')
                roles.add(projection[0])
            self.assertEqual(roles, {'changed', 'invariant'}, tid)

    def test_cube_seams_and_invalid_net(self):
        edges = edge_endpoints(NET)
        self.assertEqual(len(edges), 14)
        self.assertEqual(len(set(edges.values())), 7)
        with self.assertRaises(ValueError):
            opposite({'solid': 'cube', 'net': {**NET, 'D': [6, 2]}, 'face': 'A'})

    def test_ambiguous_coplanar_markers(self):
        with self.assertRaises(ValueError):
            rigid_rotation({'reference': {**BASIS, 'z': [2, 2, 0]}, 'options': {}})
