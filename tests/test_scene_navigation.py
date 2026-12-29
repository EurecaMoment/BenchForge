"""Check the scene-bound C77 reference and its native command evidence."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.dataset_authoring.scene_navigation import certified_grid, validate_native_reference


class NavigationProjectionTests(unittest.TestCase):
    def test_new_public_navigation_uses_english_and_preserves_unmeasured_cells(self):
        from capabilities.dataset_authoring.navigation_public import (
            FRAME, MOVE, OBSERVATION, PROJECTION, LEGACY_PROJECTION,
            project_spec, project_interaction, project_metadata,
        )
        grid = {'schema': 'benchforge.certified-scene-navigation/v1',
                'reference_cards': {'0,0': [{'id': 'hidden', 'category': 'cup'}]}}
        derivation = {'native_navigation': grid}
        source = {'parameter_bindings': {'category': 'cup'}, 'conditions': ['Budget: 6 actions.']}
        projection = project_spec(source)
        self.assertIn('0.65 m', projection['stem'])
        self.assertIn('"cup"', projection['stem'])
        self.assertEqual(projection['conditions'], ['Budget: 6 actions.', FRAME, MOVE, OBSERVATION])
        self.assertEqual(source['conditions'], ['Budget: 6 actions.'])
        self.assertEqual(project_spec(projection), projection)
        historical = project_spec(source, version=LEGACY_PROJECTION)
        self.assertEqual(project_spec(historical), projection)
        self.assertTrue((projection['stem'] + ' '.join(projection['conditions'])).isascii())
        metadata = project_metadata({'provided_information': []})
        self.assertEqual(metadata, {'reference_frame': FRAME, 'provided_information': [OBSERVATION]})
        previous = project_metadata({'provided_information': []}, version=LEGACY_PROJECTION)
        self.assertEqual(project_metadata(previous), metadata)
        original = {'initial_observation': {'position': [1, 1], 'objects': [{'id': 'hidden'}]}}
        current = project_interaction(derivation, original)
        self.assertEqual(current['observation_format'], PROJECTION)
        self.assertEqual(current['initial_observation']['observation_status'], 'unmeasured_cell')
        self.assertFalse(current['initial_observation']['objects'])
        legacy = project_interaction(derivation, original, version=LEGACY_PROJECTION)
        self.assertEqual(legacy['observation_format'], LEGACY_PROJECTION)
        self.assertEqual(current['initial_observation'], legacy['initial_observation'])
        with self.assertRaises(ValueError):
            project_interaction(derivation, original, version='unknown')


class SceneNavigationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.actor = '/World/Scene/Scene/Objects/cart'
        self.params = {'environment': 'test_hall', 'category': 'marker',
                       'api': 'north/east/south/west/STOP', 'budget': 6}
        self.capture = type('Accepted', (), {})()
        self.capture.dependencies = set()
        program = {'scene_id': 'test_hall', 'rooms': [
            {'id': 'hall', 'bounds': {'center': [2, 0, 1.5], 'size': [8, 4, 3]}}]}
        (self.root / 'program.json').write_text(json.dumps(program))
        self.capture.file = lambda name: self.root / name
        entities = {
            'cart': {'id': 'cart', 'dynamic': True, 'size': [.2, .2, .5],
                     'label': 'cart', 'current_center': [0, 0, .25],
                     'world_aabb': {'min': [-.1, -.1, 0], 'max': [.1, .1, .5]}},
            'post': {'id': 'post', 'dynamic': False, 'label': 'marker',
                     'current_center': [2.3, 0, .25],
                     'world_aabb': {'min': [2.25, -.05, 0], 'max': [2.35, .05, .5]}},
        }
        self.capture.entities = lambda: entities
        self.grid = certified_grid(self.capture, self.params, self.actor, [0, 0, .25])
        rows, commands = [], []
        for index in range(6):
            position = [min(index, 4) * .5, 0, .25]
            rows.append({'step': index+1, 'bodies': [{'prim_path': self.actor,
                         'position_world_m': position, 'linear_velocity_world_m_s': [0, 0, 0]}],
                         'jobs': {'state_observation': f'obs{index}', 'physics_step': f'step{index}'}})
            if index:
                commands.append({'step': index+1, 'body_path': self.actor,
                                 'physics_step_job_id': f'step{index}',
                                 'before_state_observation_job_id': f'obs{index-1}',
                                 'state_observation_job_id': f'obs{index}',
                                 'before_position_world_m': rows[-2]['bodies'][0]['position_world_m'],
                                 'after_position_world_m': position,
                                 'command_linear_velocity_world_m_s': [1, 0, 0] if index < 5 else [0, 0, 0],
                                 'command_angular_velocity_world_rad_s': [0, 0, 0]})
        self.doc = {'action': 'physx_interaction', 'motion_subject': self.actor,
                    'trajectory': rows, 'executed_body_motion': commands[:-1],
                    'executed_body_commands': commands}
        self.trajectory = type('TrajectoryFixture', (), {})()
        self.trajectory.path = self.root / 'episode.json'
        self.trajectory.public = lambda: rows
        self.record = {'parameters': self.params}
        self.derivation = {'native_navigation': self.grid,
                           'actions': [{'action': 'east'}]*4 + [{'action': 'STOP'}]}

    def validate(self, **kwargs):
        self.trajectory.path.write_text(json.dumps(self.doc))
        with patch('capabilities.dataset_authoring.scene_navigation.Capture', return_value=self.capture), \
                patch('capabilities.dataset_authoring.scene_navigation.Trajectory', return_value=self.trajectory):
            return validate_native_reference(self.record, self.root, {}, self.derivation, **kwargs)

    def test_certified_navigation_replays_actual_commands(self):
        result, dependencies = self.validate()
        self.assertTrue(result['success'])
        self.assertEqual(result['shortest_path'], 4)
        self.assertIn(self.trajectory.path, dependencies)

    def test_derive_answer_requires_frozen_successful_episode_and_replays_actions(self):
        from capabilities.dataset_authoring.source_binding import derive_source_answer, prepare_certified_answer
        from pipelines.benchmark.execution.source_collection import _bind_observation_row

        self.validate()
        template = {'id': 'C77-T01', 'protocol': {'interaction_required': True}}
        recipe = {**self.derivation, 'schema': 'benchforge.native-derivation/v1',
                  'oracle': 'c77-t01/v1', 'turn': 0}
        frozen = {'row_id': 'source', 'template_id': template['id'], 'parameters': self.params,
                  'split': 'dev', 'media': [], 'provenance': {'task_id': 't', 'revision': 1,
                  'native_episode_id': 'episode', 'derivation': recipe}}
        query = {'evidence_row_id': 'source', 'derive_answer': True}
        episode = {'id': 'episode', 'path': str(self.trajectory.path), 'succeeded': True}
        receipt = {'task_id': 't', 'revision': 1, 'native_episodes': [episode]}
        for override in ({'parameters': {}}, {'provenance': {'derivation': {**recipe, 'turn': 1}}}):
            with self.assertRaisesRegex(ValueError, 'frozen native replay'):
                _bind_observation_row({**query, **override}, frozen, self.root)
        record = _bind_observation_row(query, frozen, self.root)
        for bad in ({'revision': 2}, {'native_episodes': [{**episode, 'succeeded': False}]},
                    {'native_episodes': [episode, episode]}):
            with self.assertRaises(ValueError):
                prepare_certified_answer(record, template, self.root, {**receipt, **bad})
        self.assertTrue(prepare_certified_answer(record, template, self.root, receipt))
        self.assertNotIn('path', frozen['provenance'])
        with patch('capabilities.dataset_authoring.scene_navigation.Capture', return_value=self.capture), \
                patch('capabilities.dataset_authoring.scene_navigation.Trajectory', return_value=self.trajectory):
            answer, dependencies = derive_source_answer(template, record, self.root, receipt)
            self.assertEqual(answer, {'action': 'east'})
            self.assertIn(self.trajectory.path, dependencies)
            record['provenance']['derivation'] = {**recipe, 'turn': 100}
            with self.assertRaisesRegex(ValueError, 'executed turn'):
                derive_source_answer(template, record, self.root, receipt)
        self.assertFalse(prepare_certified_answer({**record, 'answer_selector': '/answer'},
                                                   template, self.root, receipt))

    def test_directional_correction_keeps_all_native_actions(self):
        rows = self.doc['trajectory']
        rows.insert(1, {'step': 2, 'bodies': [{'prim_path': self.actor,
                    'position_world_m': [.31, 0, .25], 'linear_velocity_world_m_s': [0, 0, 0]}],
                    'jobs': {'state_observation': 'correction-before', 'physics_step': 'initial-move'}})
        for index, row in enumerate(rows):
            row['step'] = index + 1
        commands = []
        for index, (before,current) in enumerate(zip(rows,rows[1:]),1):
            commands.append({'step': current['step'], 'body_path': self.actor,
                             'physics_step_job_id': current['jobs']['physics_step'],
                             'before_state_observation_job_id': before['jobs']['state_observation'],
                             'state_observation_job_id': current['jobs']['state_observation'],
                             'before_position_world_m': before['bodies'][0]['position_world_m'],
                             'after_position_world_m': current['bodies'][0]['position_world_m'],
                             'command_linear_velocity_world_m_s': [1,0,0] if index < len(rows)-1 else [0,0,0],
                             'command_angular_velocity_world_rad_s': [0,0,0]})
        self.doc['executed_body_commands'] = commands
        self.doc['executed_body_motion'] = commands[:-1]
        self.derivation['action_sample_ends'] = [2,3,4,5,6]
        result, _ = self.validate()
        self.assertTrue(result['success'])
        self.assertEqual(result['steps'], 5)

    def test_requires_explicit_native_stop(self):
        del self.doc['executed_body_commands'][-1]
        with self.assertRaisesRegex(ValueError, 'STOP'):
            self.validate()

    def test_micrometre_settling_noise_is_not_a_direction_violation(self):
        self.doc['executed_body_motion'][0]['command_linear_velocity_world_m_s'] = [1, .00001, 0]
        self.assertTrue(self.validate()[0]['success'])

    def test_wrong_command_is_rejected(self):
        self.doc['executed_body_motion'][1]['command_linear_velocity_world_m_s'] = [-1, 0, 0]
        with self.assertRaisesRegex(ValueError, 'direction'):
            self.validate()

    def test_frozen_observation_count_is_independent(self):
        with self.assertRaisesRegex(ValueError, 'at least 10'):
            self.validate(requirements={'required_timestamp_count': 10})

    def test_replay_map_cannot_be_forged(self):
        self.grid['goals'] = {'0,1': ['post']}
        with self.assertRaisesRegex(ValueError, 'differs from certified scene'):
            self.validate()


class NativeNavigationControllerTests(unittest.TestCase):
    def setUp(self):
        self.actor = '/World/Scene/Scene/Objects/cart'
        self.camera = '/World/Scene/Scene/Cameras/View0'
        self.plan = {'navigation': {'category': 'marker', 'actions': ['east']*8+['STOP'], 'budget': 10},
                     'tracks': [{'body_path': self.actor, 'camera_path': self.camera}],
                     'samples': [[{'path': self.camera, 'translation': [index*.5,0,1]}] for index in range(10)],
                     'capture': {}, 'physics': {'dt': .02, 'steps': 40, 'contacts': True}}
        self.clearance = {'actor_path': self.actor, 'expected_positions': [[0,0,.25],[.5,0,.25],[1,0,.25]],
                          'supports': ['floor'], 'target_centers': [[1.2,0]]}

    def state(self, position, contacts=()):
        return {'bodies':[{'prim_path':self.actor, 'position_world_m':position,
                           'linear_velocity_world_m_s':[0,0,0], 'angular_velocity_world_rad_s':[0,0,0]}],
                'contacts':{self.actor:list(contacts)}}

    def test_native_mode_rejects_actor_transform(self):
        from capabilities.scene_library.navigation_collection import validate_plan_shape

        validate_plan_shape(self.plan)
        self.plan['samples'][1][0]['path'] = self.actor
        with self.assertRaisesRegex(ValueError, 'camera sample'):
            validate_plan_shape(self.plan)

    def test_bounded_controller_corrects_lateral_drift(self):
        from capabilities.scene_library.navigation_collection import command

        control = command(self.plan,self.clearance,2,self.state([.5,-.10,.25]))
        vx,vy,vz = control['linear_velocity_world_m_s']
        self.assertGreater(vx,0)
        self.assertGreater(vy,0)
        self.assertLessEqual(vy,.3*vx)
        self.assertEqual(vz,0)

    def test_out_of_cell_and_collision_are_different_failures(self):
        from capabilities.scene_library.navigation_collection import NavigationPoseMismatch, command, validate_measurement

        imperfect = self.state([.35,-.10,.25])
        with self.assertRaises(NavigationPoseMismatch):
            validate_measurement(self.plan,self.clearance,1,imperfect,imperfect)
        correction = command(self.plan,self.clearance,1,imperfect,correction=True)
        self.assertGreater(correction['linear_velocity_world_m_s'][0],0)
        self.assertEqual(correction['linear_velocity_world_m_s'][1],0)
        collision = self.state([.35,-.10,.25], [{'other_prim_path':'/World/Scene/Objects/wall',
                                                'normal_force_n': 2,'separation_m':-.01}])
        with self.assertRaisesRegex(ValueError,'non-support'):
            validate_measurement(self.plan,self.clearance,1,collision,collision)


if __name__ == '__main__':
    unittest.main()
