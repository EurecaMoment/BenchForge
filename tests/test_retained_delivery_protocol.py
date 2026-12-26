"""Regressions for retained S3/S5 parity and durable public skill decisions."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode, SCHEMA, public_questions
from capabilities.dataset_authoring.retained_interaction import published_interaction
from capabilities.evaluation.benchmark import delivery_quality, protocol_scores
from storage.files import write_json


def graph():
    return {
        'schema': SCHEMA, 'initial_cue': 'Deliver to room left.', 'max_decisions': 3,
        'required': ['deliver'], 'skills': {
            'inspect': {'label': 'Inspect the package', 'requires': [], 'actions': [{'action': 'wait'}]},
            'deliver': {'label': 'Deliver', 'requires': ['inspect'],
                        'actions': [{'action': 'wait'}, {'action': 'wait'}]},
        },
        'questions': [
            {'id': 'first', 'prompt': 'What preceded delivery?', 'query': 'previous_completed', 'skill': 'deliver'},
            {'id': 'when', 'prompt': 'When did delivery finish?', 'query': 'decision_index', 'skill': 'deliver'},
        ],
    }


class Native:
    def __init__(self, root):
        self.root = root
        self.declaration = {'budget': 4, 'physics_steps': 1, 'long_horizon': graph()}
        write_json(root / 'step-0.json', {'steps': 0, 'done': False, 'success': False,
                                         'physics_tick': 0, 'dt': 1 / 240})
        self.commits = 0

    def _latest(self):
        for index in range(4, -1, -1):
            path = self.root / f'step-{index}.json'
            if path.is_file():
                return json.loads(path.read_text())

    def _terminal(self, state):
        return state

    def initial(self):
        state = self._latest()
        return {'steps': state['steps'], 'success': state['success'],
                'state': 'completed' if state['done'] else 'awaiting_action',
                'observation': {'physics_tick': state['physics_tick'], 'state_version': state['steps'] + 1}}

    def step(self, action, *, step_index, expected_state_version):
        path = self.root / f'step-{step_index}.json'
        if not path.is_file():
            self.commits += 1
            write_json(path, {'steps': step_index, 'done': step_index == 4, 'success': step_index >= 3,
                              'action': action, 'native_action_job_id': f'job-{step_index}',
                              'physics_tick': step_index, 'dt': 1 / 240})
        return self.initial()

    def finish(self, **_args):
        return self._latest()


def test_public_skill_actions_resume_exact_native_commits_and_show_typed_qa(tmp_path, monkeypatch):
    native = Native(tmp_path)
    gold = {'retained_interaction': native.declaration}
    initial = protocol_scores.interaction_step(gold, {}, [], retained=native)
    assert initial['observation']['initial_cue'] == 'Deliver to room left.'
    first = protocol_scores.interaction_step(
        gold, {}, [{'action': 'inspect', 'memory': 'left'}], retained=native,
        step_index=1, expected_state_version=1)
    assert first['decisions'] == 1
    assert 'initial_cue' not in first['observation']

    original = native.step
    disconnected = False

    def interrupted(action, **kwargs):
        nonlocal disconnected
        result = original(action, **kwargs)
        if not disconnected:
            disconnected = True
            raise OSError('link lost after the native commit')
        return result

    monkeypatch.setattr(native, 'step', interrupted)
    with pytest.raises(OSError):
        protocol_scores.interaction_step(
            gold, {}, [{'action': 'deliver'}], retained=native, step_index=2, expected_state_version=2)
    terminal = protocol_scores.interaction_step(
        gold, {}, [{'action': 'deliver'}], retained=native, step_index=2, expected_state_version=2)
    assert terminal['state'] == 'awaiting_action'
    terminal = protocol_scores.interaction_step(
        gold, {}, [{'action': 'finish'}], retained=native, step_index=3, expected_state_version=4)
    assert terminal['state'] == 'awaiting_answers'
    assert native.commits == 3
    assert terminal['questions'][0]['answer_schema']['enum'] == ['inspect', 'deliver', None]
    with pytest.raises(ValueError, match='different high-level'):
        protocol_scores.interaction_step(
            gold, {}, [{'action': 'inspect'}], retained=native, step_index=2, expected_state_version=2)
    terminal = protocol_scores.interaction_step(
        gold, {}, [], retained=native, answers={'first': 'inspect', 'when': 2})
    assert terminal['state'] == 'completed'
    assert LongHorizonEpisode(native).outcome({'first': 'inspect', 'when': 2})['srl'] is True


def test_native_goal_does_not_replace_required_skill_graph(tmp_path):
    native = Native(tmp_path)
    native.step({'action': 'wait'}, step_index=4, expected_state_version=4)
    outcome = LongHorizonEpisode(native).outcome({})
    assert outcome['success'] is False
    assert outcome['srl'] is False


def test_room_answer_contract_declares_exact_public_ids():
    declaration = {'controller': {'rooms': {'left': {}, 'right': {}}, 'objects': {'parcel': '/World/Parcel'}}}
    task = graph()
    task['questions'] = [{'id': 'where', 'prompt': 'Which room?', 'query': 'room_after', 'skill': 'deliver'}]
    assert public_questions(task, declaration)[0]['answer_schema'] == {'enum': ['left', 'right', None]}


@pytest.mark.parametrize('capture_sensors', [False, True])
def test_retained_s5_replay_uses_control_receipts_with_optional_separate_capture(
        monkeypatch, tmp_path, capture_sensors):
    record = {'provenance': {'task_id': 'sf_test.scene0', 'revision': 0},
              'retained_interaction': {'schema': 'retained'},
              'retained_controls': {'success': 'yes', 'budget_failure': 'no'}}
    sample = {'source_provenance': {'path': str(tmp_path / 'source.json')},
              'oracle': {'action': 'wait'}, 'assets': []}
    receipt = {'scene_group_id': 'group'}
    template = {
        'id': 'C81-X-grasp', 'composition_anchor': {'task_id': 'C81'}, 'controller_id': 'C81-T01',
        'protocol': {'interaction_required': True},
        'observation_requirements': {'retained_sensor_channels': ['imu']},
    }
    trajectory_path = tmp_path / 'trajectory.json'
    if capture_sensors:
        template['observation_requirements']['channels'] = ['imu']
        record['provenance']['native_episode_id'] = 'camera'
        receipt['native_episodes'] = [{
            'id': 'camera', 'samples': 3, 'succeeded': True, 'action': 'record_trajectory',
            'path': str(trajectory_path),
        }]
    calls = []
    from capabilities.dataset_authoring import production, retained_interaction
    from capabilities.scene_library import source_policy
    monkeypatch.setattr(production, 'bind_record', lambda *a: sample)
    monkeypatch.setattr(source_policy, 'check_source', lambda *a, **k: None)
    monkeypatch.setattr(delivery_quality, 'prepare_parameters', lambda *a: None)
    monkeypatch.setattr(delivery_quality, 'observation_sources', lambda *a: (set(), set()))
    if not capture_sensors:
        monkeypatch.setattr(delivery_quality, 'validate_native_episode',
                            lambda *a, **k: pytest.fail('retained live sensors do not need a separate trajectory'))
    monkeypatch.setattr(delivery_quality, 'validate_source_binding',
                        lambda *a, **k: pytest.fail('retained tasks must use native control receipts'))
    monkeypatch.setattr(retained_interaction, 'validate_control_evidence', lambda *a: calls.append(a))
    monkeypatch.setattr(retained_interaction, 'execution_dependencies',
                        lambda config, execution: {tmp_path / (execution + '.json')})
    receipts = SimpleNamespace(for_record=lambda r: receipt)
    output = delivery_quality.replay(template, record, tmp_path, receipts, {},
                                     require_registered=True, config={'artifacts': 'fixture'})
    assert len(calls) == 1
    expected = {tmp_path / 'yes.json', tmp_path / 'no.json'}
    if capture_sensors:
        expected.add(trajectory_path)
        del record['provenance']['native_episode_id']
        with pytest.raises(ValueError, match='Set provenance.native_episode_id'):
            delivery_quality.replay(template, record, tmp_path, receipts, {}, config={'artifacts': 'fixture'})
    assert output['quality_dependencies'] == expected


def test_retained_public_projection_and_review_submission_agree():
    declaration = {'schema': 'benchforge.retained-interaction/v1', 'budget': 3,
                   'physics_steps': 8, 'object_id': 'drawer', 'joint_id': 'slide',
                   'unit': 'm', 'limits': [0, .2]}
    public = published_interaction({'id': 'C82-T01'}, declaration)
    delivery_quality.validate_review_answer({'interaction': public}, {
        'status': 'answerable', 'answer': {'execution_id': 'independent'}})
    with pytest.raises(ValueError):
        delivery_quality.validate_review_answer({'interaction': public}, {
            'status': 'answerable', 'answer': {'actions': [{'action': 'wait'}]}})


def test_retained_s5_sampling_reuses_native_controls():
    presentation = {'options': [], 'context': []}
    question = {'item_id': 'one', 'template_id': 'C81-T01', 'split': 'test',
                'question_presentation': presentation}
    gold = {'parameters': {}, 'retained_interaction': {'schema': 'retained'}}
    template = {'id': 'C81-T01'}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(delivery_quality, 'requires_wording_review', lambda *a: False)
        work = delivery_quality.quality_work([question], {'one': gold}, {'C81-T01': template})
    assert work['one']['control'] is False
    assert work['one']['review'] is True


def test_combined_gripper_and_lid_protocol_is_bound_to_place_close():
    from capabilities.dataset_authoring import retained_control, retained_interaction
    from capabilities.task_catalog.benchmark import all_templates
    from capabilities.task_catalog.execution_support import fixed_program

    declaration = {
        'schema': retained_control.SCHEMA,
        'controller_version': retained_control.VERSIONS['gripper_joint'],
        'source': {'task_id': 'sf_compound.scene0', 'revision': 0}, 'object_id': 'parcel',
        'controller': {
            'kind': 'gripper_joint', 'object_path': '/World/Scene/Parcel',
            'gripper_path': '/World/Scene/Gripper',
            'workspace_min_world_m': [-1, -1, 0], 'workspace_max_world_m': [1, 1, 1],
            'joint': {'object_id': 'container', 'joint_id': 'lid', 'unit': 'rad', 'limits': [0, 1.5],
                      'joint_path': '/World/Scene/LidHinge', 'articulation_path': '/World/Scene/Base'},
        },
        'camera_path': '/World/Scene/Camera', 'budget': 8, 'physics_steps': 32,
        'goal': {'position_min_world_m': [.2, -.1, .01], 'position_max_world_m': [.4, .1, .2],
                 'max_linear_speed_m_s': .05, 'hold_ticks': 10,
                 'joint': {'position_interval': [0, .1], 'max_abs_velocity': .05, 'hold_ticks': 10}},
    }
    assert retained_control.validate(declaration) == declaration
    template = next(row for row in all_templates() if row['id'] == 'C83-T01')
    gold = {'item_id': 'compound', 'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_version': fixed_program(template['id']), 'retained_interaction': declaration}
    assert retained_interaction._binding(gold, template)['declaration'] == declaration
    action = {'action': 'joint_target', 'object_id': 'container', 'joint_id': 'lid', 'target': .2}
    assert retained_control.check_action(action, declaration) == {'action': 'joint_target', 'target': .2}
    with pytest.raises(ValueError):
        retained_control.check_action({**action, 'joint_id': 'other'}, declaration)
    contract = retained_control.public_contract(declaration)
    assert contract['controller']['joint']['joint_id'] == 'lid'
    assert '/World/Scene' not in json.dumps(contract)
    assert 'position_interval' not in json.dumps(contract)


def test_one_invalid_execution_cannot_abort_another_score_and_infra_is_separate(tmp_path, monkeypatch):
    from capabilities.dataset_authoring import retained_interaction
    from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
    from capabilities.task_catalog.benchmark import all_templates
    from storage.artifacts import jsonl, rows

    template = next(row for row in all_templates() if row['id'] == 'C82-T01')
    entry = {
        'template_id': template['id'], 'protocol_id': template['protocol_id'],
        'answer': {'action': '{"action":"wait"}'}, 'output_kind': template['output_kind'],
        'output_schema': template['output_schema'], 'scorer_id': validate_contract_declaration(template)['scorer'],
        'retained_interaction': {'schema': 'retained'},
    }
    jsonl(tmp_path / 'authority.jsonl', [{**entry, 'item_id': key} for key in ('wrong', 'right', 'timeout')])
    jsonl(tmp_path / 'predictions.jsonl', [
        {'item_id': 'wrong', 'answer': {'execution_id': 'foreign'}},
        {'item_id': 'right', 'answer': {'execution_id': 'good'}},
    ])
    jsonl(tmp_path / 'failures.jsonl', [{'item_id': 'timeout', 'kind': 'infrastructure',
                                      'error': 'deadline exceeded', 'execution_id': 'resume-me'}])

    def score_native(gold, template, config, execution_id):
        if execution_id == 'foreign':
            raise ValueError('Execution is not bound to this item')
        return {'success': True, 'metric': 'retained_physx_success'}

    monkeypatch.setattr(retained_interaction, 'score_execution', score_native)
    result = protocol_scores.evaluate(
        {'dataset': str(tmp_path), 'predictions': str(tmp_path / 'predictions.jsonl'),
         'failures': str(tmp_path / 'failures.jsonl')}, tmp_path / 'scores')
    assert result['submission']['format_errors'] == 1
    group = result['per_template']['C82-T01']
    assert group['count'] == 3 and group['scored'] == 2
    assert group['success_rate'] == .5 and group['infrastructure_errors'] == 1
    scored = {row['item_id']: row for row in rows(tmp_path / 'scores/scores.jsonl')}
    assert scored['timeout']['execution_id'] == 'resume-me'
    assert scored['timeout']['scored'] is False
