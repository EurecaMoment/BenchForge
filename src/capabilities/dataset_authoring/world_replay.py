"""Replay a registered parameterized world through the formal answer contract."""
import json
from copy import deepcopy
from io import BytesIO

from capabilities.dataset_authoring.answer_contracts import AnswerContractError, validate_answer
from capabilities.dataset_authoring.spatial.answer_scoring import open_environment, score
from capabilities.dataset_authoring.spatial.environments import Inquiry, Manipulation
from capabilities.dataset_authoring.world_program import world_task


def _authority(template, parameters):
    _, authority = world_task(template, parameters)
    interactive = authority['scorer'] == 'environment'
    if interactive != template['protocol']['interaction_required']:
        raise ValueError('World interaction mode differs from its registered protocol')
    return authority


def _reference(authority):
    if authority['scorer'] == 'environment':
        demo = authority['demonstration']
        if not demo['success']:
            raise ValueError('World has no successful reference trajectory')
        return {'answer': [step['action'] for step in demo['trajectory']]}
    return {'answer': authority['answer']}


def world_answer(template, parameters):
    """Preserve the JSON type of the answer, including strings and null."""
    return _reference(_authority(template, parameters))


def _verified(gold, template):
    if (gold.get('oracle_version') != 'world.v1'
            or gold.get('template_id', template['id']) != template['id']
            or gold.get('scorer_id', 'world_replay') != 'world_replay'):
        raise ValueError('World replay requires the registered template, oracle and scorer')
    authority = _authority(template, gold['parameters'])
    expected = _reference(authority)
    # JSON distinguishes booleans from integers even when Python equality does not.
    if json.dumps(gold['answer'], sort_keys=True, allow_nan=False) != json.dumps(
            expected, sort_keys=True, allow_nan=False):
        raise ValueError('Published world answer differs from its replayed reference')
    return authority


class WorldEpisode:
    """One fresh, isolated environment for a public action prefix or a model run."""

    def __init__(self, authority):
        self.env = open_environment(authority, None)
        self.observation = self.env.observation()
        self.done = self.env.success()
        # Movement costs and action counts are distinct in the graph environments.
        self.max_actions = 40
        if isinstance(self.env, Manipulation):
            self.max_actions = self.env.spec['budget']
        elif isinstance(self.env, Inquiry):
            self.max_actions = self.env.budget + 1

    @classmethod
    def from_gold(cls, gold, template):
        return cls(_verified(gold, template))

    @classmethod
    def from_parameters(cls, template, parameters):
        return cls(_authority(template, parameters))

    def state(self):
        return {'state': 'completed' if self.done else 'awaiting_action',
                'observation': deepcopy(self.observation), 'steps': len(self.env.trace),
                'success': self.env.success()}

    def step(self, action):
        if self.done:
            raise AnswerContractError('World action follows a terminal response')
        if not isinstance(action, dict) or not isinstance(action.get('action'), str):
            raise AnswerContractError('A world action must be a JSON object with an action name')
        if action['action'] == 'answer' and isinstance(self.env, Inquiry):
            if self.env.goal_field:
                if 'value' not in action or isinstance(action['value'], list) and any(
                        type(part) is not int for part in action['value']):
                    raise AnswerContractError('Provide the requested value, using integers for coordinates')
            elif type(action.get('hypothesis')) is not int:
                raise AnswerContractError('Provide the hypothesis as an integer ID')
        try:
            response = self.env.step(action)
        except (KeyError, IndexError, TypeError, ValueError, OverflowError, StopIteration) as exc:
            raise AnswerContractError('Invalid world action or missing argument') from exc
        self.observation = response
        self.done = response['done'] or len(self.env.trace) >= self.max_actions
        return self.state()

    def replay(self, actions):
        if not isinstance(actions, list):
            raise AnswerContractError('Provide the world action prefix as a JSON array')
        for action in actions:
            self.step(action)
        return self.state()

    def review(self, actions):
        """A blind reviewer may request observations, never test candidate diagnoses."""
        state = self.replay(actions)
        if isinstance(self.env, Inquiry) and self.done:
            state.pop('success')
            state['observation'].pop('success', None)
            if actions[-1]['action'] == 'answer':
                state['observation']['feedback'] = 'answer_recorded'
        return {**state, 'action_input_mode': 'full_prefix_from_initial_observation',
                'max_actions': self.max_actions}


def world_interaction(template, parameters):
    """Only publish the initial observation and the public execution budget."""
    if not template['protocol']['interaction_required']:
        return None
    episode = WorldEpisode.from_parameters(template, parameters)
    return {'protocol': template['id'], 'initial_observation': episode.observation,
            'max_actions': episode.max_actions}


def _measure(authority, prediction):
    if authority['scorer'] == 'environment':
        result = WorldEpisode(authority).replay(prediction)
        return {'success': result['success'], 'steps': result['steps'],
                'done': result['state'] == 'completed', 'score': float(result['success']),
                'parse_ok': True, 'error': None if result['success'] else 'environment_goal_incomplete'}
    # The spatial scorer's wire format is text. A JSON string must stay a string.
    return score(authority, json.dumps(prediction, allow_nan=False))


def score_world(gold, prediction, template):
    authority = _verified(gold, template)
    validate_answer(template, prediction)
    return {'metric': 'world_replay', **_measure(authority, prediction['answer'])}


def _observation_changed(original, variant):
    """Only visible data or different rendered pixels count as an intervention."""
    public, source = original
    updated, target = variant
    if public['inputs'] != updated['inputs']:
        return True
    if public['input_mode'] not in ('image', 'image_sequence'):
        return False
    from capabilities.dataset_authoring.spatial.scenes import render
    from capabilities.dataset_authoring.spatial.task_generators.motion import observed_scenes

    def frames(authority):
        scene = authority['scene']
        if public['input_mode'] == 'image_sequence':
            return observed_scenes(scene, public['capabilities'][0])[0]
        return [scene]

    def pixels(frame):
        stream = BytesIO()
        stream.name = 'frame.png'
        return render(frame, stream).tobytes()

    before, after = frames(source), frames(target)
    return len(before) != len(after) or any(pixels(a) != pixels(b) for a, b in zip(before, after))


def _preserves(original, variant):
    """Require a solvable variant and replay the original solution against its objective."""
    authority = variant[1]
    if (authority['scorer'] != original[1]['scorer']
            or not _measure(authority, _reference(authority)['answer'])['success']):
        raise ValueError('World control must solve the same registered objective')
    try:
        return _measure(authority, _reference(original[1])['answer'])['success']
    except AnswerContractError:
        # A valid baseline action sequence can run past the control's terminal step.
        return False


def world_preserves(gold, template, intervention):
    """Rebuild both sides from the registered recipe, independent of proposed labels."""
    parameters = gold['parameters']
    original = world_task(template, parameters)
    if not score_world(gold, gold['answer'], template)['success']:
        raise ValueError('World control requires a verified baseline solution')
    variant = world_task(template, parameters, intervention=intervention)
    if not _observation_changed(original, variant):
        raise ValueError('World control did not alter the public observation')
    return _preserves(original, variant)


def world_control_trials(gold, template):
    from capabilities.dataset_authoring.world_controls import registered_interventions

    parameters = gold['parameters']
    original = world_task(template, parameters)
    public, authority = original
    found = set()
    for candidate in registered_interventions(authority['scene'], public['capabilities'][0]):
        try:
            variant = world_task(template, parameters, intervention=candidate)
            role = 'invariant' if _preserves(original, variant) else 'changed'
        except (ValueError, IndexError):
            # An altered world can lose feasibility. Never use a failed oracle as a contrast.
            continue
        if role not in found and _observation_changed(original, variant):
            yield role, 'world_intervention', candidate
            found.add(role)
            if len(found) == 2:
                return
