"""The review entry point preserves native execution identity and typed answers."""
from contextlib import nullcontext
from io import StringIO
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from capabilities.dataset_authoring import retained_interaction
from pipelines.benchmark.execution import template_review
from tests.test_retained_delivery_protocol import Native


def packet():
    return {'template': {'id': 'C82-T01'}, 'retained_interaction': {'schema': 'retained'},
            'execution_id': 'quality-review-frozen'}


def test_play_uses_frozen_execution_and_rejects_other_identity_before_open(monkeypatch):
    episode = SimpleNamespace(
        declaration={}, initial=lambda: {'state': 'awaiting_action'}, finish=Mock())
    constructor = Mock(return_value=episode)
    monkeypatch.setattr(retained_interaction, 'RetainedEpisode', constructor)
    config = {'artifacts': 'test-only'}
    value = packet()

    result = template_review.play(value, [], config=config)
    constructor.assert_called_once_with(value, value['template'], config, value['execution_id'])
    assert result == {'state': 'awaiting_action', 'execution_id': 'quality-review-frozen'}
    episode.finish.assert_not_called()

    constructor.reset_mock()
    with pytest.raises(ValueError, match='different native execution'):
        template_review.play(value, [], config=config, execution_id='foreign')
    constructor.assert_not_called()


def test_play_preserves_action_indices_and_can_resume_after_transient_failure(monkeypatch):
    native_step = Mock(side_effect=[TimeoutError('retry the same action'), {
        'state': 'awaiting_action', 'steps': 1, 'success': False}])
    episode = SimpleNamespace(declaration={}, step=native_step, finish=Mock())
    monkeypatch.setattr(retained_interaction, 'RetainedEpisode', Mock(return_value=episode))
    value = packet()
    actions = [{'action': 'wait'}]

    with pytest.raises(TimeoutError):
        template_review.play(value, actions, step_index=1, expected_state_version=1)
    result = template_review.play(value, actions, step_index=1, expected_state_version=1)
    assert result['execution_id'] == value['execution_id']
    assert native_step.call_count == 2
    assert native_step.call_args_list[0] == native_step.call_args_list[1]
    native_step.assert_called_with(actions[0], step_index=1, expected_state_version=1)
    episode.finish.assert_not_called()


def test_review_entry_runs_native_skill_graph_then_accepts_terminal_answers(tmp_path, monkeypatch):
    native = Native(tmp_path)
    monkeypatch.setattr(retained_interaction, 'RetainedEpisode', Mock(return_value=native))
    value = packet()
    assert template_review.play(value, [])['state'] == 'awaiting_action'
    template_review.play(value, [{'action': 'inspect', 'memory': 'left'}],
                         step_index=1, expected_state_version=1)
    template_review.play(value, [{'action': 'deliver'}],
                         step_index=2, expected_state_version=2)
    pending = template_review.play(value, [{'action': 'finish'}],
                                   step_index=3, expected_state_version=4)
    assert pending['state'] == 'awaiting_answers'
    result = template_review.play(value, [], answers={'first': 'inspect', 'when': 2})
    assert result['state'] == 'completed'
    assert result['execution_id'] == value['execution_id']
    assert result['success'] is True
    assert native.commits == 3
    resumed = template_review.play(value, [])
    assert resumed['state'] == 'completed'
    assert native.commits == 3


def test_symbolic_initial_review_still_uses_its_frozen_public_observation():
    value = {'template': {'id': 'C82-T01'}, 'observation': {'public_fact': 'closed'}}
    assert template_review.play(value, []) == {
        'state': 'awaiting_action', 'observation': value['observation']}
    with pytest.raises(ValueError, match='structured actions'):
        template_review.play(value, 'wait')


def test_cli_replays_symbolic_and_retained_review_sessions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr('database.engine.engine_for', lambda: None)
    monkeypatch.setattr('service_access.access_scope.cli_access', lambda *args: nullcontext())
    monkeypatch.setattr(template_review, 'current_access', object)
    monkeypatch.setattr('service_access.scene_service.environment_value', lambda name: 'review-config')
    config = {'artifacts': 'test-only'}
    loader = Mock(return_value=config)
    monkeypatch.setattr(template_review, 'load_service_client_config', loader)
    monkeypatch.setattr(sys, 'argv', ['template_review', 'play', '--workspace', str(tmp_path), '--input', '-'])

    def invoke(value, actions, **options):
        request = {'packet': value, 'actions': actions, **options}
        monkeypatch.setattr(sys, 'stdin', StringIO(json.dumps(request)))
        template_review.main()
        return json.loads(capsys.readouterr().out)

    symbolic = {'template': {'id': 'C70-T01'}, 'episode': {}, 'observation': {'steps': 0},
                'parameters': {'environment': [[[0], [3]], [[], []]], 'budget': 2}}
    assert invoke(symbolic, []) == {'state': 'awaiting_action', 'observation': {'steps': 0}}
    rotation = [{'row': 0, 'col': 0, 'k': 1}]
    symbolic_result = invoke(symbolic, rotation)
    assert symbolic_result['state'] == 'completed'
    assert symbolic_result['observation']['success'] is True
    assert invoke(symbolic, rotation) == symbolic_result
    loader.assert_not_called()

    native = Native(tmp_path)
    create_episode = Mock(return_value=native)
    monkeypatch.setattr(retained_interaction, 'RetainedEpisode', create_episode)
    retained = packet()
    assert invoke(retained, [])['state'] == 'awaiting_action'
    loader.assert_called_once_with('review-config')
    create_episode.assert_called_once_with(retained, retained['template'], config, retained['execution_id'])
    invoke(retained, [{'action': 'inspect', 'memory': 'left'}], step_index=1, expected_state_version=1)
    invoke(retained, [{'action': 'deliver'}], step_index=2, expected_state_version=2)
    invoke(retained, [{'action': 'finish'}], step_index=3, expected_state_version=4)
    result = invoke(retained, [], answers={'first': 'inspect', 'when': 2})
    assert result['state'] == 'completed'
    assert result['success'] is True
    assert invoke(retained, []) == result
    assert native.commits == 3
