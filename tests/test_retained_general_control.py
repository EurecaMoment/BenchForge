"""Service bridge coverage for both general native control contracts."""
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from capabilities.dataset_authoring import retained_control as control
from capabilities.dataset_authoring import retained_interaction as interaction
from capabilities.isaac_sim.grpc import transport
from capabilities.task_catalog import execution_support
from capabilities.task_catalog.benchmark import all_templates
from storage.files import write_json


@pytest.mark.parametrize('kind', ['rigid_body', 'gripper'])
def test_retained_v2_commits_samples_and_filters_observations(tmp_path, monkeypatch, kind):
    source = {'task_id': 'sf_example.scene1', 'revision': 2}
    path, gripper_path, camera = ('/World/Scene/' + name for name in ('Body', 'Gripper', 'Cam'))
    grasp = kind == 'gripper'
    if grasp:
        native = {'kind': kind, 'object_path': path, 'gripper_path': gripper_path,
                  'workspace_min_world_m': [-1, -1, 0], 'workspace_max_world_m': [2, 2, 2]}
        template = next(row for row in all_templates() if row['id'] == 'C81-T01')
    else:
        native = {'kind': kind, 'body_path': path, 'limits': {
            'max_force_n': 5, 'max_linear_velocity_m_s': 2, 'max_angular_velocity_rad_s': 1,
        }}
        template = {'id': 'rigid-fixture', 'protocol_id': 'rigid-test/v1', 'retained_controller': 'rigid_body'}
        monkeypatch.setattr(execution_support, 'fixed_program', lambda _tid: 'rigid-fixture/v1')
    declaration = {'schema': control.SCHEMA, 'controller_version': control.VERSIONS[kind],
                   'object_id': 'crate', 'controller': native, 'camera_path': camera,
                   'source': source, 'budget': 4, 'physics_steps': 2, 'goal': {
                       'position_min_world_m': [.001, -.1, .9], 'position_max_world_m': [.003, .1, 1.1],
                       'max_linear_speed_m_s': .05, 'hold_ticks': 2,
                   }}
    gold = {'item_id': 'example', 'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_version': execution_support.fixed_program(template['id']), 'retained_interaction': declaration}
    config = {'artifacts': str(tmp_path / 'artifacts')}
    monkeypatch.setattr(interaction, 'current_access',
                        lambda: SimpleNamespace(root_path=tmp_path / 'workspace',
                                                scope=SimpleNamespace(workspace_id='workspace', session_id='session')))
    monkeypatch.setattr(transport, 'document', lambda response: response)

    class Client:
        endpoint = 'fixture'

        def __init__(self, _config):
            pass

        def call(self, _name):
            return {'capabilities': [{'name': 'extension.physics.act', 'availability': 'AVAILABLE',
                                      'details': {'controller_versions': [control.VERSIONS[kind]]}}]}

        def close(self):
            pass

    monkeypatch.setattr(transport, 'A100Client', Client)

    def bind_source(episode, *_args):
        write_json(episode.root / 'session.json', {'session_id': 'fixture'})
        return 'fixture'

    monkeypatch.setattr(interaction.RetainedEpisode, '_import', bind_source)
    submitted = []

    class Tasks:
        def __init__(self, root):
            self.root = root

        def extension(self, key, operation, args):
            job = SimpleNamespace(job_id=key)
            session = {'session_id': args['session_id']}
            if operation == 'scene.close':
                return job, session
            if operation == 'scene.capture':
                version = args['expected_state_version']
                return job, {**session, 'state_version': version, 'physics_tick': 2 * (version - 1),
                             'frames': [{'image': 'artifact://rgb'}]}
            index = args['step_index']
            assert args['controller'] == native and args['camera_path'] == camera
            target = args['action']['action']
            submitted.append(target)
            pos = [.002, 0, 1] if (target in ('apply_force', 'move', 'release')) else [0, 0, 1]
            hold = target in ('grasp', 'move')
            body = {'prim_path': path, 'position_world_m': pos, 'orientation_xyzw': [0, 0, 0, 1],
                    'linear_velocity_world_m_s': [0, 0, 0], 'angular_velocity_world_rad_s': [0, 0, 0],
                    'private_tag': 'hidden'}
            count = args['physics_steps']
            result = {**session, 'step_index': index, 'state_version': index + 1, 'physics_tick': index * 2,
                      'dt': 1 / 240, 'native_action_job_id': key, 'controller_version': control.VERSIONS[kind],
                      'bodies': [body], 'contacts': {'private': True}, 'device': 'cpu', 'cpu_fallback': True}
            if grasp:
                result.update(controller=native, camera_path=camera,
                              gripper={'holding': hold, 'constraint': 'private'})
                result['bodies'].append({**body, 'prim_path': gripper_path})
                result['gripper_samples'] = [
                    {'holding': hold, 'physics_tick': index * 2 - count + offset + 1,
                     'object_position_world_m': pos, 'object_linear_velocity_world_m_s': [0, 0, 0]}
                    for offset in range(count)]
            else:
                result.update(controller={**native, 'camera_path': camera}, body_samples=[body] * count)
            return job, result

        def download(self, key, _job):
            png = self.root / f'{key}.png'
            Image.new('RGB', (256, 256)).save(png)
            return [{'artifact_id': 'rgb', 'source_path': str(png)}]

    monkeypatch.setattr(interaction.RetainedEpisode, '_tasks', lambda episode, _client: Tasks(episode.root))
    episode = interaction.RetainedEpisode(gold, template, config, 'native')
    initial = episode.initial()
    assert initial['action_contract']['controller']['object_id'] == 'crate'
    assert initial['observation']['state_version'] == 1
    assert ('body' in initial['observation']) == (not grasp)
    for private in ('/World/Scene', 'private_tag', 'contacts', 'constraint', 'position_min_world_m', 'hold_ticks'):
        assert private not in json.dumps(initial)
    invalid = ({'action': 'move', 'target_position_world_m': [3, 0, 1]} if grasp
               else {'action': 'apply_force', 'force_world_n': [5, 5, 0]})
    with pytest.raises(interaction.IllegalInteractionAction):
        episode.step(invalid, step_index=1, expected_state_version=1)

    if grasp:
        with pytest.raises(interaction.IllegalInteractionAction, match='active grasp'):
            episode.step({'action': 'release'}, step_index=1, expected_state_version=1)
        with pytest.raises(interaction.IllegalInteractionAction, match='movement distance'):
            episode.step({'action': 'move', 'target_position_world_m': [.5, 0, 1]},
                         step_index=1, expected_state_version=1)
        assert episode.step({'action': 'grasp'}, step_index=1, expected_state_version=1)['success'] is False
        assert episode.step({'action': 'move', 'target_position_world_m': [.002, 0, 1]},
                            step_index=2, expected_state_version=2)['success'] is False
        assert episode.model_history(3)[-1]['observation']['gripper']['holding'] is True
        index, action = 3, {'action': 'release'}
    else:
        index, action = 1, {'action': 'apply_force', 'force_world_n': [3, 0, 0]}
    write_json(episode.root / f'intent-{index}.json', action)
    resumed = interaction.RetainedEpisode(gold, template, config, 'native')
    assert resumed.initial()['success'] is True
    assert resumed.step(action, step_index=index, expected_state_version=index)['success'] is True
    assert submitted.count(action['action']) == 1
    assert resumed.finish()['steps'] == index
    assert interaction.score_execution(gold, template, config, 'native')['success'] is True
    incompatible = {**template, 'id': 'C83-T01', 'retained_controller': None}
    with pytest.raises(ValueError):
        interaction.RetainedEpisode({**gold, 'template_id': incompatible['id']}, incompatible, config, 'wrong')


def test_public_action_list_preserves_frozen_spelling_and_rejects_changes():
    from capabilities import legacy_input as historic
    from capabilities.dataset_authoring.collection_recovery import prepare_parameters

    template = {'id': 'C81-T01', 'parameters': [{'name': 'action_spec'}, {'name': 'budget'}]}
    declaration = {
        'schema': control.SCHEMA, 'controller_version': control.VERSIONS['gripper'],
        'object_id': 'crate', 'camera_path': '/World/Scene/Cam',
        'controller': {'kind': 'gripper', 'object_path': '/World/Scene/Body',
                       'gripper_path': '/World/Scene/Gripper',
                       'workspace_min_world_m': [-1, -1, 0], 'workspace_max_world_m': [2, 2, 2]},
        'source': {'task_id': 'sf_example.scene1', 'revision': 2}, 'budget': 4, 'physics_steps': 2,
        'goal': {'position_min_world_m': [.001, -.1, .9], 'position_max_world_m': [.003, .1, 1.1],
                 'max_linear_speed_m_s': .05, 'hold_ticks': 2},
    }

    def prepare(parameters):
        row = {'retained_interaction': declaration, 'parameters': parameters, 'question_spec': {}}
        prepare_parameters(template, row)
        assert row['question_spec']['parameter_bindings'] == row['parameters']
        return row['parameters']['action_spec']

    assert prepare({}) == 'grasp, release, move, wait'
    original = historic.list_separator.join(('grasp', 'release', 'move', 'wait'))
    assert prepare({'action_spec': original}) == original
    with pytest.raises(ValueError, match='Public action specification'):
        prepare({'action_spec': 'release, grasp, move, wait'})
    with pytest.raises(ValueError, match='Public action specification'):
        prepare({'budget': 3})
