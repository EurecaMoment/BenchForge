from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import json
import math

import numpy as np

from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.fixed_temporal import Trajectory, PROGRAMS
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


def records(i, yaw, point, other=(0, 0, 0)):
    angle = math.radians(yaw)
    c, s = math.cos(angle), math.sin(angle)
    orientation = [0, 0, math.sin(angle/2), math.cos(angle/2)]
    return {'step': i, 'jobs': {'sensor_capture': f'job{i}'},
            'frame': {'K': np.eye(3).tolist(), 'camera_world': [[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]},
            'bodies': [{'prim_path': key, 'orientation_xyzw': orientation, 'position_world_m': position}
                       for key, position in [('A', point), ('B', other)]]}


def actions(*names):
    return [{'action': name} for name in names]


class TemporalTests(TestCase):
    def setUp(self):
        self.catalog = {t['id']: t for t in catalog_definitions()}

    def episode(self, rows):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'samples.json'
        path.write_text(json.dumps({'schema': 'benchforge.registered-native-trajectory/v2', 'trajectory': rows}))
        stat = path.stat()
        receipt = {'native_episodes': [{'id': 'ep', 'path': str(path), 'succeeded': True, 'dt': 1,
                                        'version': [stat.st_size, stat.st_mtime_ns]}]}
        refs = [{'batch_id': 'ep', 'job_id': row['jobs']['sensor_capture'], 'view_id': str(i)}
                for i, row in enumerate(rows)]
        return Trajectory({'provenance': {'native_episode_id': 'ep', 'retained_frames': refs}}, receipt)

    def replay(self, tid, episode, parameters, expected):
        template = self.catalog[tid]
        self.assertIsNone(production_binding_issue(template, supports(tid)))
        result = PROGRAMS[tid](episode, parameters)
        self.assertEqual(result, expected)
        gold = {'answer': result, 'parameters': parameters}
        self.assertTrue(score(gold, result, template)['success'])
        return lambda answer: score(gold, answer, template)['success']

    def test_event_and_two_track_order(self):
        labels = {'a': 1, 'b': 3, 'c': 0, 'd': 2}
        rows = [records(i, 0, [0, 0, 4-i]) for i in [2, 0, 3, 1]]
        self.replay('C48-T02', self.episode(rows), {'frames': labels, 'event': {'kind': 'falling_world_z', 'object': 'A'}},
                    {'sequence': list(labels)})
        points = [(0, 1), (1, 0), (1, 1), (2, 2)]
        rows = [records(i, 0, [points[i][0], 0, 0], [0, points[i][1], 0]) for i in (2, 0, 3, 1)]
        rule = {'start_frame': 'a', 'objects': ['A', 'B'], 'max_step_m': [1, 1]}
        episode = self.episode(rows)
        self.replay('C48-T03', episode, {'frames': labels, 'motion_rule': rule}, {'sequence': list(labels)})
        rule['max_step_m'] = [3, 3]
        with self.assertRaises(ValueError):
            PROGRAMS['C48-T03'](episode, {'frames': labels, 'motion_rule': rule})

    def test_observed_stage_boundaries(self):
        rows = [records(i, 0, xyz) for i, xyz in enumerate(([0, 0, 0], [1, 0, 0], [2, 0, 0], [2, 0, 1], [1, 0, 1]))]
        self.replay('C49-T01', self.episode(rows[:3]), {'clip': {'object': 'A', 'frames': [0, 1, 2]},
                                                        'stages': {'a': 'right', 'b': 'left'}}, {'choice_id': 'a'})
        self.replay('C49-T02', self.episode(rows), {'video': {'object': 'A', 'frames': list(range(5))}, 'event': 'up'},
                    {'label': 'right'})

    def test_equivalence_requires_registered_actions_within_budget(self):
        episode = self.episode([records(i, angle, [0, 0, 0]) for i, angle in enumerate([0, 90])])
        p = {'images': [0, 1], 'action_spec': {'mode': 'world_yaw', 'end_effector_prim': 'A',
                                              'turns_deg': {'a': 45, 'b': 90}, 'max_actions': 2}}
        accepted = self.replay('C56-T02', episode, p, {'actions': actions('b')})
        self.assertTrue(accepted({'actions': actions('a', 'a')}))
        for seq in (actions('a', 'b'), actions('bad'), actions('a', 'a', 'b'), [{'action': 'b', 'amount': 3}]):
            self.assertFalse(accepted({'actions': seq}))
        plans = {'a': actions('a'), 'b': actions('a', 'a'), 'c': actions('b')}
        self.replay('C56-T03', episode, {**p, 'plans': plans}, {'choice_id': ['b', 'c']})

    def test_camera_motion_checks_every_interval(self):
        episode = self.episode([records(i, angle, [0, 0, 0]) for i, angle in enumerate([0, 90, 45])])
        p = {'frames': [0, 1, 2], 'action_spec': {'world_yaw_deg': {'L': 90, 'R': -45}}}
        accepted = self.replay('C57-T02', episode, p, {'actions': actions('L', 'R')})
        self.assertFalse(accepted({'actions': actions('R', 'L')}))
        self.assertFalse(accepted({'actions': actions('L', 'R', 'R')}))
        steps = [{'world_m': [0, 0, 0], 'yaw_deg': angle} for angle in (90, -45)]
        self.replay('C57-T03', episode, {'frames': [0, 1, 2], 'sequences': {'a': steps, 'b': steps[::-1]}},
                    {'choice_id': 'a'})


    def test_destination_frames_resolve_persistent_public_body_id(self):
        rows = [records(i, 0, [i, 0, 0]) for i in range(3)]
        for row in rows:
            row['bodies'][0]['prim_path'] = '/World/Scene/Objects/A'
        frames = {f'F{i}': i for i in range(3)}
        goal = {'object': 'A', 'position_world_m': [0, 0, 0], 'radius_m': .25}
        episode = self.episode(rows)
        self.assertEqual(PROGRAMS['C76-T01'](episode, {'frames': frames, 'goal': goal}), {'ids': ['F0']})
        second = {**goal, 'object': '/World/Scene/Objects/A', 'position_world_m': [2, 0, 0]}
        self.assertEqual(PROGRAMS['C76-T03'](episode, {'frames': frames, 'goals': [goal, second]}),
                         {'stages': [['F0'], ['F2']]})
        rows[1]['bodies'][0]['prim_path'] = '/Other/Objects/A'
        with self.assertRaisesRegex(ValueError, 'same native identity'):
            PROGRAMS['C76-T01'](self.episode(rows), {'frames': frames, 'goal': goal})
        rows[1]['bodies'].append({**rows[1]['bodies'][0], 'prim_path': '/Another/Objects/A'})
        with self.assertRaisesRegex(ValueError, 'exactly one native body'):
            PROGRAMS['C76-T01'](self.episode(rows), {'frames': frames, 'goal': goal})
