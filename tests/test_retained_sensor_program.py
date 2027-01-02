"""Retained operators use the public samples on their executed action's exact tick."""
from copy import deepcopy

import pytest

from capabilities.dataset_authoring import retained_interaction, retained_reasoning
from capabilities.dataset_authoring.episode_predicate import execute_episode_program
from capabilities.task_catalog.template_program import EpisodeFactUnavailable, ROLE_PROGRAM_SCHEMA, compile_program


def program_fixture():
    def step(key, op, *args):
        return {'id': key, 'op': op, 'args': list(args)}

    run, contacts, imu, camera = ({'role': name} for name in ('run', 'contacts', 'imu', 'camera'))
    tick = {'step': 'tick'}
    roles = {name: {'kind': kind} for name, kind in
             [('run', 'episode'), ('contacts', 'contacts'), ('imu', 'imu'), ('camera', 'rgbd')]}
    steps = [
        step('tick', 'executed_action_tick', run, {'value': 'move'}, {'value': 2}),
        step('force', 'contact_pair_max_force_n', contacts, tick, {'value': 'red'}, {'value': 'gripper'}),
        step('contact', 'lt', {'value': 3}, {'step': 'force'}),
        step('specific_force', 'imu_specific_force_m_s2', imu, tick),
        step('force_z', 'vector_component', {'step': 'specific_force'}, {'value': 'z'}),
        step('accelerated', 'lt', {'value': 9}, {'step': 'force_z'}),
        step('physical', 'and', {'step': 'contact'}, {'step': 'accelerated'}),
        step('cloud', 'episode_rgbd_at', camera, tick),
        step('depth', 'view_pixel_depth_m', {'step': 'cloud'}, {'parameter': 'pixel'}),
        step('near', 'lt', {'step': 'depth'}, {'value': 2}),
        step('success', 'and', {'step': 'physical'}, {'step': 'near'}),
    ]
    program = {'schema': ROLE_PROGRAM_SCHEMA, 'steps': steps, 'result': {'success': 'success'}}
    return {'operator_program': program, 'evidence_roles': roles}


def trace_fixture():
    camera_calibration = {'image_size_px': [4, 4], 'K': [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
                          'pixel_center_offset_px': [0, 0], 'depth_kind': 'axial_depth',
                          'T_reference_camera_optical': [[1, 0, 0, 0], [0, 1, 0, 0],
                                                         [0, 0, 1, 0], [0, 0, 0, 1]]}
    sensors = {
        'contacts': {'status': 'reported', 'object_labels': ['red', 'gripper'],
                     'points': [{'body': 'red', 'other_body': 'gripper', 'normal_force_n': 4}]},
        'imu': {'specific_force_body_m_s2': [0, 0, 10]},
        'rgbd': {'calibration': camera_calibration, 'points_camera_optical_m': [[1, 1, 1]]},
    }
    return {'done': True, 'success': True, 'steps': 2,
            'trajectory': [{'action': {'action': 'move'}, 'physics_tick': tick} for tick in (20, 40)],
            'checkpoints': [{'physics_tick': tick, 'sensors': deepcopy(sensors)} for tick in (20, 40)]}


def test_retained_predicate_selects_only_the_committed_tick():
    template = program_fixture()
    program = template['operator_program']
    parameters = {'pixel': {'row': 1, 'column': 1}}
    compile_program(program, {'pixel': 'object'}, {'success': 'boolean'}, interactive=True,
                    evidence_roles=template['evidence_roles'])
    episode = trace_fixture()
    assert execute_episode_program(template, parameters, episode) == {'success': True}

    # Only the second action's pixel should contribute even though the first action meets the predicate.
    episode['checkpoints'][1]['sensors']['rgbd']['points_camera_optical_m'] = [[3, 3, 3]]
    assert execute_episode_program(template, parameters, episode) == {'success': False}

    episode['checkpoints'][1]['physics_tick'] = 41
    with pytest.raises(EpisodeFactUnavailable, match='retained contacts sample at physics tick 40'):
        execute_episode_program(template, parameters, episode)

    episode['trajectory'].pop()
    with pytest.raises(EpisodeFactUnavailable, match='No committed physics tick'):
        execute_episode_program(template, parameters, episode)


def test_retained_predicate_rejects_a_partial_contact_report():
    template = program_fixture()
    episode = trace_fixture()
    episode['checkpoints'][1]['sensors']['contacts']['status'] = 'truncated'
    with pytest.raises(EpisodeFactUnavailable, match='complete retained contact report'):
        execute_episode_program(template, {'pixel': {'row': 1, 'column': 1}}, episode)


def test_retained_rgbd_role_needs_exact_selector():
    template = program_fixture()
    program = template['operator_program']
    program['steps'] = [step for step in program['steps'] if step['id'] != 'cloud']
    next(step for step in program['steps'] if step['id'] == 'depth')['args'][0] = {'role': 'camera'}
    with pytest.raises(ValueError, match='requires role:rgbd'):
        compile_program(program, {'pixel': 'object'}, {'success': 'boolean'}, interactive=True,
                        evidence_roles=template['evidence_roles'])


def test_retained_omission_requires_a_true_reduced_predicate(monkeypatch):
    template = program_fixture()
    template['protocol_id'] = 'fixture/protocol'
    reduced = deepcopy(template['operator_program'])
    reduced['steps'] = [step for step in reduced['steps'] if step['id'] in ('tick', 'cloud', 'depth', 'near')]
    reduced['result']['success'] = 'near'
    compile_program(reduced, {'pixel': 'object'}, {'success': 'boolean'}, interactive=True,
                    evidence_roles=template['evidence_roles'])
    template['reasoning_contract'] = {'shortcuts': [{'id': 'omit', 'omits': ['physical'], 'program': reduced}]}
    episode = trace_fixture()
    episode['checkpoints'][1]['sensors']['rgbd']['points_camera_optical_m'] = [[3, 3, 3]]
    def control_trace(*_, authored_control):
        assert authored_control is True
        return episode

    monkeypatch.setattr(retained_interaction, 'execution_trace', control_trace)
    record = dict.fromkeys(('item_id', 'template_id', 'oracle_version', 'retained_interaction'))
    record.update(parameters={'pixel': {'row': 1, 'column': 1}},
                  provenance={'derivation': {'shortcut_executions': {'omit': 'receipt'}}})
    with pytest.raises(ValueError, match='requires native success, composed failure and reduced success'):
        retained_reasoning.retained_shortcuts(template, record, {})

    episode['checkpoints'][1]['sensors']['rgbd']['points_camera_optical_m'] = [[1, 1, 1]]
    episode['checkpoints'][1]['sensors']['contacts']['points'][0]['normal_force_n'] = 2
    result, = retained_reasoning.retained_shortcuts(template, record, {})
    assert result['answer'] == {'success': True}
