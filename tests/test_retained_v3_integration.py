"""Regression coverage for the V3 retained public action and scoring path."""
import json
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from capabilities.dataset_authoring import multi_room_control, retained_interaction
from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode, STRUCTURED_SCHEMA
from capabilities.isaac_sim.grpc import transport
from storage.files import write_json


def fixture_contract(high_level):
    prefix = '/World/Scene/'
    rooms = {
        'left': {'camera_path': prefix + 'LeftCam', 'min_world_m': [-1, -1, 0], 'max_world_m': [.1, 1, 2]},
        'right': {'camera_path': prefix + 'RightCam', 'min_world_m': [-.1, -1, 0], 'max_world_m': [1, 1, 2]},
    }
    control = {'kind': multi_room_control.KIND, 'gripper_path': prefix + 'Gripper',
               'objects': {'red': prefix + 'Red', 'blue': prefix + 'Blue'}, 'rooms': rooms,
               'doors': [{'rooms': ['left', 'right'], 'min_world_m': [-.05, -.2, .8],
                          'max_world_m': [.05, .2, 1.2]}], 'initial_room': 'left'}
    goal = {'room': 'right', 'position_min_world_m': [.05, -.1, .8], 'position_max_world_m': [.3, .1, 1.2],
            'max_linear_speed_m_s': .1, 'hold_ticks': 2}
    declaration = {'schema': multi_room_control.SCHEMA,
                   'controller_version': multi_room_control.VERSION,
                   'source': {'task_id': 'sf_fixture.scene1', 'revision': 4}, 'controller': control,
                   'camera_path': rooms['left']['camera_path'], 'budget': 8, 'physics_steps': 80,
                   'goals': {'red': goal, 'blue': goal}}
    actions = [
        {'action': 'grasp', 'object': 'red'},
        {'action': 'move', 'room': 'right', 'target_position_world_m': [.1, 0, 1]},
        {'action': 'release'},
        {'action': 'move', 'room': 'left', 'target_position_world_m': [-.1, 0, 1]},
        {'action': 'grasp', 'object': 'blue'},
        {'action': 'move', 'room': 'right', 'target_position_world_m': [.1, 0, 1]},
        {'action': 'release'},
    ]
    if high_level:
        declaration['long_horizon'] = {
            'schema': STRUCTURED_SCHEMA, 'max_decisions': 4, 'required': ['deliver_blue'],
            'initial_cue': {'text': 'Remember the right room', 'visibility': 'initial_only',
                            'facts': {'chosen_room': 'right'}},
            'skills': {
                'deliver_red': {'label': 'Deliver red', 'requires': [], 'actions': actions[:3]},
                'deliver_blue': {'label': 'Deliver blue', 'requires': ['deliver_red'], 'actions': actions[3:]},
            },
            'public_evidence': ['room', 'held_object', 'motion_blocked', 'state_version', 'physics_tick'],
            'failure_replan': {'skill_unavailable': ['deliver_red']},
            'questions': [
                {'id': 'room', 'prompt': 'Where did blue delivery finish?', 'query': 'room_after',
                 'skill': 'deliver_blue'},
                {'id': 'tick', 'prompt': 'When did blue delivery finish?', 'query': 'physics_tick_after',
                 'skill': 'deliver_blue'},
            ],
        }
    return declaration, actions


def configure_native(monkeypatch, declaration):
    calls = []
    native = declaration['controller']
    sensors = declaration.get('sensor_observation')
    bodies = dict.fromkeys(native['objects'].values(), [-.1, 0, 1])
    position, room, held = [-.1, 0, 1], 'left', None
    physics_jobs = {}
    disconnected = False
    monkeypatch.setattr(transport, 'document', lambda result: result)

    class Client:
        endpoint = 'fixture'

        def __init__(self, config):
            pass

        def call(self, name):
            return {'capabilities': [{'name': 'extension.physics.act', 'availability': 'AVAILABLE',
                                      'details': {'controller_versions': [multi_room_control.VERSION], 'retained_imu': True}}]}

        def close(self):
            pass

    class Tasks:
        def __init__(self, root):
            self.root = root

        def extension(self, key, operation, args):
            nonlocal position, room, held, disconnected
            job = SimpleNamespace(job_id=key)
            if operation == 'scene.close':
                return job, {}
            version = args['expected_state_version']
            ticks_per_action = declaration['physics_steps']
            if operation == 'scene.capture':
                if version == 3 and not disconnected:
                    disconnected = True
                    raise OSError('capture connection interrupted after physics commit')
                assert args['cameras'] == [native['rooms'][room]['camera_path']]
                frame = {'image': 'artifact://rgb'}
                assert args['annotations'] is (sensors is not None)
                if sensors:
                    camera_matrix = np.eye(4)
                    camera_matrix[0, 3] = position[0]
                    camera_mount = np.eye(4)
                    camera_mount[1, 3] = .03 if room == 'left' else -.03
                    frame.update(camera=args['cameras'][0], resolution=[256, 256], fov_degrees=60.,
                                 camera_world=camera_matrix.tolist(), annotations={'arrays': 'artifact://native-depth'},
                                 sensor_mount={'carrier_path': sensors['carrier_path'],
                                               'carrier_motion': 'kinematic_controlled',
                                               'T_body_camera_usd': camera_mount.tolist()})
                return job, {'session_id': 'fixture', 'state_version': version,
                             'physics_tick': (version - 1) * ticks_per_action,
                             'frames': [frame]}
            if key in physics_jobs:
                return job, physics_jobs[key]
            action = args['action']
            name = action['action']
            calls.append(name)
            if name == 'grasp':
                held = native['objects'][action['object']]
            elif name == 'release':
                held = None
            elif name == 'move':
                position, room = action['target_position_world_m'], action['room']
                if held is not None:
                    bodies[held] = position
            tick = args['step_index'] * ticks_per_action
            state = {'session_id': 'fixture', 'controller_version': multi_room_control.VERSION,
                     'native_action_job_id': key, 'state_version': version + 1, 'step_index': args['step_index'],
                     'physics_tick': tick, 'dt': 1 / 240, 'controller': native, 'room': room,
                     'camera_path': native['rooms'][room]['camera_path'], 'motion_blocked': False,
                     'gripper': {'holding': held is not None, 'held_object_path': held}}
            measured = {path: {'position_world_m': value, 'linear_velocity_world_m_s': [0, 0, 0]}
                        for path, value in bodies.items()}
            state['bodies'] = [
                {'prim_path': path, 'position_world_m': value, 'linear_velocity_world_m_s': [0, 0, 0],
                 'orientation_xyzw': [0, 0, 0, 1], 'angular_velocity_world_rad_s': [0, 0, 0]}
                for path, value in {**bodies, native['gripper_path']: position}.items()]
            state['object_samples'] = [
                {'physics_tick': value, 'held_object_path': held, 'objects': measured}
                for value in range(tick - args['physics_steps'] + 1, tick + 1)]
            if sensors:
                carrier = sensors['carrier_path']
                assert args['imu_body'] == carrier
                state.update(imu_body=carrier, contacts={carrier: []})
                if tick:
                    state.update(imu_model='ideal_body_frame_specific_force',
                                 imu={'specific_force_body_m_s2': [0., 0., 9.81],
                                      'angular_velocity_body_rad_s': [0., 0., 0.],
                                      'orientation_world_xyzw': [0., 0., 0., 1.]})
                    state['contacts'][carrier].append({
                        'other_prim_path': native['objects']['red'], 'normal_force_n': -2.,
                        'position_world_m': [0., 0., 1.], 'normal_world': [0., 0., 1.],
                        'separation_m': 0.,
                    })
            physics_jobs[key] = state
            return job, state

        def download(self, key, job):
            path = self.root / f'{key}.png'
            Image.new('RGB', (256, 256)).save(path)
            files = [{'artifact_id': 'rgb', 'source_path': str(path)}]
            if sensors:
                depth = self.root / f'{key}.npz'
                np.savez(depth, depth_m=np.full((256, 256), 2., dtype=np.float32),
                         valid=np.ones((256, 256), dtype=bool))
                files.append({'artifact_id': 'native-depth', 'source_path': str(depth)})
            return files

    def accepted(episode, *_args):
        write_json(episode.root / 'session.json', {'session_id': 'fixture'})
        return 'fixture'

    monkeypatch.setattr(transport, 'A100Client', Client)
    monkeypatch.setattr(retained_interaction.RetainedEpisode, '_import', accepted)
    monkeypatch.setattr(retained_interaction.RetainedEpisode, '_tasks', lambda episode, client: Tasks(episode.root))
    return calls


@pytest.mark.parametrize('high_level', [False, True])
@pytest.mark.parametrize('passes_predicate', [False, True])
@pytest.mark.parametrize('sensing', [False, True])
def test_multi_room_v3_exactly_once_and_role_predicate(tmp_path, monkeypatch, high_level, passes_predicate, sensing):
    declaration, actions = fixture_contract(high_level)
    if sensing:
        controller = declaration['controller']
        carrier = controller['gripper_path']
        for room, payload in controller['rooms'].items():
            payload['camera_path'] = carrier + '/' + room.capitalize() + 'Camera'
        declaration['camera_path'] = controller['rooms']['left']['camera_path']
        channels = ['imu', 'contact', 'rgbd_point_cloud']
        declaration['sensor_observation'] = {
            'carrier_path': carrier, 'channels': channels,
            'contact_labels': {carrier: 'gripper', controller['objects']['red']: 'red'},
        }
    calls = configure_native(monkeypatch, declaration)
    template = {
        'id': 'v3-fixture', 'protocol_id': 'fixture/v3', 'controller_id': 'C81-T01',
        'evidence_roles': {'run': {'kind': 'episode'}},
        'operator_program': {
            'schema': 'benchforge.template-program/v2',
            'steps': [
                {'id': 'red', 'op': 'terminal_boolean', 'args': [{'role': 'run'}, {'value': 'placed:red'}]},
                {'id': 'blue', 'op': 'terminal_boolean', 'args': [{'role': 'run'}, {'value': 'placed:blue'}]},
                {'id': 'done', 'op': 'and', 'args': [{'step': 'red'}, {'step': 'blue'}]},
                {'id': 'order', 'op': 'executed_action_before',
                 'args': [{'role': 'run'}, {'parameter': 'first'}, {'parameter': 'last'}]},
                {'id': 'success', 'op': 'and', 'args': [{'step': 'done'}, {'step': 'order'}]},
            ], 'result': {'success': 'success'},
        },
    }
    if sensing:
        template['observation_requirements'] = {'retained_sensor_channels': channels}
        template['evidence_roles'].update(imu={'kind': 'imu'}, contacts={'kind': 'contacts'}, cloud={'kind': 'rgbd'})
        program = template['operator_program']
        program['steps'].extend([
            {'id': 'tick', 'op': 'executed_action_tick',
             'args': [{'role': 'run'}, {'value': 'deliver_red' if high_level else 'grasp'}, {'value': 1}]},
            {'id': 'force', 'op': 'imu_specific_force_m_s2', 'args': [{'role': 'imu'}, {'step': 'tick'}]},
            {'id': 'vertical', 'op': 'vector_component', 'args': [{'step': 'force'}, {'value': 'z'}]},
            {'id': 'gravity', 'op': 'lt', 'args': [{'value': 9.}, {'step': 'vertical'}]},
            {'id': 'pair', 'op': 'contact_pair_count',
             'args': [{'role': 'contacts'}, {'step': 'tick'}, {'value': 'gripper'}, {'value': 'red'}]},
            {'id': 'contact', 'op': 'lt', 'args': [{'value': 0}, {'step': 'pair'}]},
            {'id': 'cloud_at_tick', 'op': 'episode_rgbd_at', 'args': [{'role': 'cloud'}, {'step': 'tick'}]},
            {'id': 'centroid', 'op': 'rgbd_centroid_m',
             'args': [{'step': 'cloud_at_tick'}, {'value': 'camera_optical'}]},
            {'id': 'depth', 'op': 'vector_component', 'args': [{'step': 'centroid'}, {'value': 'z'}]},
            {'id': 'depth_ok', 'op': 'lt', 'args': [{'value': 1.5}, {'step': 'depth'}]},
            {'id': 'rig_feedback', 'op': 'and', 'args': [{'step': 'contact'}, {'step': 'gravity'}]},
            {'id': 'all_feedback', 'op': 'and', 'args': [{'step': 'rig_feedback'}, {'step': 'depth_ok'}]},
            {'id': 'sensor_success', 'op': 'and', 'args': [{'step': 'success'}, {'step': 'all_feedback'}]},
        ])
        program['result']['success'] = 'sensor_success'
    name = 'v3-fixture/program-v1'
    monkeypatch.setattr(retained_interaction, 'current_access',
                        lambda: SimpleNamespace(root_path=tmp_path / 'workspace',
                                                scope=SimpleNamespace(workspace_id='w', session_id='s')))
    gold = {'item_id': 'episode', 'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_version': name, 'retained_interaction': declaration, 'parameters': {
                'first': 'deliver_red' if high_level else 'grasp',
                'last': 'deliver_blue' if high_level else 'release',
            }}
    if not passes_predicate:
        parameters = gold['parameters']
        parameters['first'], parameters['last'] = parameters['last'], parameters['first']
    config = {'artifacts': str(tmp_path / 'artifacts')}
    native = retained_interaction.RetainedEpisode(gold, template, config, 'episode')
    if high_level:
        episode = LongHorizonEpisode(native)
        initial = episode.public_state()
        assert initial['observation']['initial_cue']['facts']['chosen_room'] == 'right'
        assert initial['action_contract']['max_native_actions'] == 8
        assert initial['action_contract']['evidence_schema']['room']['enum'] == ['left', 'right', None]
        blocked = episode.step({'action': 'deliver_blue'}, step_index=1, expected_state_version=1)
        assert 'initial_cue' not in blocked['observation']
        assert blocked['observation']['replan_options'] == ['deliver_red']
        with pytest.raises(OSError, match='capture connection'):
            episode.step({'action': 'deliver_red'}, step_index=2, expected_state_version=1)
        native = retained_interaction.RetainedEpisode(gold, template, config, 'episode')
        episode = LongHorizonEpisode(native)
        red = episode.public_state()
        assert red['observation']['last_decision']['public_evidence']['room'] == 'right'
        assert episode.step({'action': 'deliver_red'}, step_index=2, expected_state_version=1) == red
        delivered = episode.step({'action': 'deliver_blue'}, step_index=3, expected_state_version=4)
        assert delivered['success'] is passes_predicate
        assert delivered['observation']['remaining_native_actions'] == 1
        assert episode.step({'action': 'deliver_red'}, step_index=2, expected_state_version=1) == red
        terminal = episode.step({'action': 'finish'}, step_index=4, expected_state_version=8)
        assert terminal['state'] == 'awaiting_answers'
        score = episode.seal({'room': 'right', 'tick': 560})
        assert (score['success'], score['eqa_correct'], score['srl']) == (passes_predicate, 2, passes_predicate)
        assert score['terminal_facts']['physics_tick'] == 560
        with pytest.raises(ValueError, match='already sealed'):
            episode.seal({'room': 'right', 'tick': 560.0})
    else:
        initial = native.initial()
        assert initial['action_contract']['controller']['objects'] == ['blue', 'red']
        assert initial['action_contract']['controller']['doorways'] == [['left', 'right']]
        native.step(actions[0], step_index=1, expected_state_version=1)
        with pytest.raises(OSError, match='capture connection'):
            native.step(actions[1], step_index=2, expected_state_version=2)
        native = retained_interaction.RetainedEpisode(gold, template, config, 'episode')
        recovered = native.initial()
        assert recovered['observation']['gripper']['held_object'] == 'red'
        assert native.step(actions[1], step_index=2, expected_state_version=2) == recovered
        for index, action in enumerate(actions[2:], 3):
            terminal = native.step(action, step_index=index, expected_state_version=index)
        if not passes_predicate:
            assert terminal['state'] == 'awaiting_action'
            terminal = native.step({'action': 'wait'}, step_index=8, expected_state_version=8)
        assert terminal['state'] == 'completed'
        score = retained_interaction.score_execution(gold, template, config, 'episode')
        assert score['success'] is passes_predicate
    for public in (initial, terminal):
        text = json.dumps(public)
        assert all(secret not in text for secret in ('/World/Scene', 'placed:red', 'hold_ticks',
                                                     'native_action_jobs', 'required'))
    trace = retained_interaction.execution_trace(gold, template, config, 'episode')
    assert trace['success']
    assert trace['terminal_facts']['placed:red'] and trace['terminal_facts']['placed:blue']
    if sensing:
        checkpoints = trace['checkpoints']
        assert checkpoints[0]['physics_tick'] == 0
        assert 'imu' not in initial['observation']['sensors']
        assert initial['observation']['sensors']['contacts']['status'] == 'unavailable'
        assert initial['action_contract']['sensor_channels'] == channels
        endpoint = checkpoints[-1]
        assert terminal['observation']['sensors'] == endpoint['sensors']
        assert endpoint['timestamp_s'] == pytest.approx(endpoint['physics_tick'] / 240)
        assert len(endpoint['sensors']['rgbd']['points_camera_optical_m']) == 256
        assert endpoint['sensors']['contacts']['points'][0]['normal_force_n'] == 2.
        assert endpoint['sensor_evidence']['depth_artifact'].endswith('.npz')
        assert trace['trajectory'][0]['physics_tick'] == (240 if high_level else 80)
        for public in (initial, terminal):
            assert 'sensor_evidence' not in json.dumps(public)
    expected_calls = ['initialize', *(action['action'] for action in actions)]
    if not passes_predicate and not high_level:
        expected_calls.append('wait')
    assert calls == expected_calls
