from unittest import TestCase

from capabilities.dataset_authoring.stock_mechanics import PROGRAMS, TRIALS, camera_frustum, gear_speed, grid_trace


GEARS = {'mechanism': {'teeth': {'a': 15, 'b': 45, 'c': 20, 'd': 40}, 'driver_direction': 'clockwise',
                       'meshes': [['a', 'b'], ['c', 'd']], 'shafts': [['b', 'c']]},
         'driver': 'a', 'target': 'd', 'rpm': 60}
GRID = {'rules': {'size': [4, 3], 'blocked': [[0, 1]], 'invalid': 'noop'},
        'state': {'position': [0, 0], 'heading': 'north'}, 'actions': ['forward', 'right', 'forward']}
CAMERA = {'scene': {'center_m': [0, 0, 0], 'yaw_deg': 0, 'points_m': {'point': [4, 0, 0]},
                    'horizontal_fov_deg': 90, 'vertical_fov_deg': 60},
          'target': 'point', 'move': [2, 2, 0], 'turn': 90}
CASES = {
    'C45-T02': (GEARS, {'speed': 10, 'direction': 'clockwise', 'unit': 'rpm'}),
    'C46-T01': (GRID, {'position': [1, 0], 'heading': 'east'}),
    'C46-T03': (GRID, {'first_invalid_step': 1, 'final_state': {'position': [1, 0], 'heading': 'east'}}),
    'C55-T03': (CAMERA, {'direction': 'right', 'in_fov': True}),
}


class MechanicsTests(TestCase):
    def test_replay_and_controls(self):
        for tid, (p, expected) in CASES.items():
            program = PROGRAMS[tid]
            self.assertEqual(program(p), expected)
            outcomes = set()
            for key, value in TRIALS[tid](p):
                if value == p[key]:
                    continue
                try:
                    outcomes.add(program({**p, key: value}) == expected)
                except ValueError:
                    continue
            self.assertEqual(outcomes, {True, False}, tid)

    def test_coupling_and_cycle(self):
        self.assertEqual(gear_speed({**GEARS, 'target': 'c'})['speed'], 20)
        mechanism = {**GEARS['mechanism'], 'shafts': [['a', 'b']]}
        with self.assertRaises(ValueError):
            gear_speed({**GEARS, 'mechanism': mechanism})

    def test_stop_preserves_last_valid_pose(self):
        actions = ['right', 'forward', 'right', 'forward', 'left']
        trace, first = grid_trace({**GRID, 'actions': actions, 'rules': {**GRID['rules'], 'invalid': 'stop'}})
        self.assertEqual((len(trace), first), (4, 4))
        self.assertEqual(trace[-1], {'position': [1, 0], 'heading': 'south'})

    def test_camera_vertical_and_forward_boundaries(self):
        self.assertFalse(camera_frustum({**CAMERA, 'move': [2, 0, 2]})['in_fov'])
        self.assertFalse(camera_frustum({**CAMERA, 'turn': -90})['in_fov'])
        self.assertEqual(camera_frustum({**CAMERA, 'move': [2, 0, 0]}), {'direction': 'center', 'in_fov': True})
