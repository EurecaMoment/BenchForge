"""The review entry point preserves native execution identity and typed answers."""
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
