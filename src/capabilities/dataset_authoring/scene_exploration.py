"""Active spatial and attribute inquiry over a physically recorded scene route."""
from copy import deepcopy
import re

from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.grid_episodes import MOVES
from capabilities.dataset_authoring.scene_navigation import validate_native_reference
from capabilities.dataset_authoring.regions import region_for
from storage.artifacts import read


TEMPLATES = frozenset(('C80-T01', 'P006-T01'))


def target_binding(template_id, parameters):
    if template_id == 'C80-T01':
        match = re.fullmatch(r'Which region contains ([A-Za-z0-9_.-]+)\?', parameters['question'])
        if not match:
            raise ValueError('Select a persistent native object ID in the spatial question')
        return match[1], 'region'
    if template_id == 'P006-T01' and parameters['attribute'] == 'category':
        return parameters['object'], 'category'
    raise ValueError('Select the observable native object category')


def derive_exploration(template_id, parameters, record, base, receipt, reference, *, requirements=None):
    """Validate every actual drive command, then expose only observed facts."""
    shadow = {**record, 'template_id': 'C77-T01', 'parameters': reference['parameters']}
    navigation, dependencies = validate_native_reference(
        shadow, base, receipt, reference['derivation'], requirements=requirements)
    grid = reference['derivation']['native_navigation']
    capture = Capture(record, base, receipt)
    entities = capture.entities()
    program = read(capture.file('program.json'))
    if parameters['environment'] != program['scene_id']:
        raise ValueError('The exploration environment differs from the accepted scene')
    target, field = target_binding(template_id, parameters)
    if target not in entities or entities[target].get('dynamic'):
        raise ValueError('The queried object must be a persistent accepted scene object')
    zones = program.get('zones', [])
    if field == 'region' and len(zones) < 2:
        raise ValueError('Spatial inquiry requires multiple certified regions')
    positions = {tuple(turn['observation']['position']) for turn in navigation['trajectory']}
    positions.update(tuple(turn['response']['position']) for turn in navigation['trajectory'])
    cards = {}
    for cell in sorted(positions):
        key = f'{cell[0]},{cell[1]}'
        raw = grid.get('reference_cards', {}).get(key)
        if raw is None:
            raise ValueError('Every permitted exploration view must have a registered observation')
        observed = []
        for obj in raw:
            identifier = obj['id']
            entity = entities[identifier]
            entry = {'id': identifier}
            for name in ('direction', 'distance_band_m'):
                if name in obj:
                    entry[name] = obj[name]
            # Region/category facts are derived from accepted native entities
            # and supplied only after an explicit observation action.
            if not entity.get('dynamic'):
                if field == 'region':
                    value = region_for(entity, zones)
                    if value is not None:
                        entry[field] = value
                else:
                    entry[field] = entity['label']
            observed.append(entry)
        cards[key] = observed
    initial = cards['0,0']
    if any(row['id'] == target for row in initial):
        raise ValueError('The initial native observation must not reveal the target')
    if not any(row['id'] == target and field in row for cell, card in cards.items()
               if cell != '0,0' for row in card):
        raise ValueError('The hidden target must be observable at a reachable native viewpoint')
    links = [link for link in grid['links'] if all(tuple(cell) in positions for cell in link)]
    expected = region_for(entities[target], zones) if field == 'region' else entities[target]['label']
    if not expected:
        raise ValueError('The accepted scene contains no unambiguous target answer')
    return {'schema': 'benchforge.certified-scene-exploration/v1',
            'environment': parameters['environment'], 'target': target, 'field': field,
            'expected': expected, 'cards': cards, 'links': links}, dependencies | capture.dependencies


class SceneExplorationEpisode:
    """Explore the finite graph of actually captured viewpoints.

    A move outside the recorded observations cannot supply imagined evidence.
    The physical reference route is checked independently before admission.
    """

    def __init__(self, template_id, parameters, binding):
        target, field = target_binding(template_id, parameters)
        if (binding.get('schema') != 'benchforge.certified-scene-exploration/v1'
                or binding.get('environment') != parameters['environment']
                or binding.get('target') != target or binding.get('field') != field):
            raise ValueError('Use the certified native exploration binding')
        self.position = (0, 0)
        self.budget = parameters['budget']
        if type(self.budget) is not int or not 3 <= self.budget <= 128:
            raise ValueError('Exploration requires a bounded action budget')
        self.target, self.field, self.expected = target, field, binding['expected']
        self.cards = binding['cards']
        self.links = {frozenset(map(tuple, link)) for link in binding['links']}
        self.steps = 0
        self.trace = []
        self.observed = {}
        self.done = self.success = False

    def _card(self):
        return self.cards[f'{self.position[0]},{self.position[1]}']

    def observe(self):
        objects = [{key: value for key, value in obj.items() if key != self.field}
                   for obj in self._card()]
        available = [direction for direction, delta in MOVES.items()
                     if frozenset((self.position, tuple(a+b for a,b in zip(self.position, delta)))) in self.links]
        return {'position': list(self.position), 'objects': objects, 'legal_moves': available,
                'steps': self.steps, 'budget': self.budget}

    def step(self, action):
        if self.done or not isinstance(action, dict) or not isinstance(action.get('action'), str):
            raise ValueError('Provide one legal control action before the episode ends')
        before = self.observe()
        name = action['action']
        feedback = {}
        if name in MOVES and set(action) == {'action'}:
            neighbor = tuple(a+b for a,b in zip(self.position, MOVES[name]))
            if frozenset((self.position, neighbor)) in self.links:
                self.position = neighbor
                feedback['feedback'] = 'moved'
            else:
                feedback['feedback'] = 'unavailable_or_blocked'
        elif name == 'observe' and set(action) == {'action'}:
            facts = {row['id']: {self.field: row[self.field]} for row in self._card() if self.field in row}
            index = len(self.trace)
            self.observed[index] = facts
            feedback = {'feedback': 'observed', 'observation_index': index, 'facts': facts}
        elif name == 'STOP' and set(action) == {'action', 'answer', 'evidence'}:
            evidence = action['evidence']
            self.success = (action['answer'] == self.expected and isinstance(evidence, list)
                            and bool(evidence) and all(type(i) is int for i in evidence)
                            and len(evidence) == len(set(evidence))
                            and all(self.observed.get(i, {}).get(self.target, {}).get(self.field) == self.expected
                                    for i in evidence))
            self.done = True
            feedback['feedback'] = 'stopped'
        else:
            raise ValueError('Use a cardinal move, observe, or STOP with answer and observed indices')
        self.steps += 1
        self.done = self.done or self.steps == self.budget
        response = {**self.observe(), **feedback, 'done': self.done, 'success': self.success}
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


def replay_exploration(template_id, parameters, binding, actions):
    episode = SceneExplorationEpisode(template_id, parameters, binding)
    if not isinstance(actions, list) or not 1 <= len(actions) <= episode.budget:
        raise ValueError('Provide a nonempty bounded exploration action prefix')
    for action in actions:
        episode.step(action)
    return {'success': episode.success, 'done': episode.done, 'steps': episode.steps, 'trajectory': episode.trace}


def validate_exploration_reference(template_id, record, base, receipt, derivation, *, requirements=None):
    reference = derivation['navigation_reference']
    binding, dependencies = derive_exploration(
        template_id, record['parameters'], record, base, receipt, reference, requirements=requirements)
    if binding != derivation.get('native_exploration'):
        raise ValueError('The exploration facts differ from certified native observations')
    moves = [action for action in reference['derivation']['actions'] if action['action'] != 'STOP']
    actions = derivation.get('actions')
    if (not isinstance(actions, list) or not 3 <= len(actions) <= len(moves) + 2
            or actions[:-2] != moves[:len(actions)-2] or actions[-2] != {'action': 'observe'}):
        raise ValueError('Reference exploration must follow the executed body route to a real observed target before answering')
    result = replay_exploration(template_id, record['parameters'], binding, actions)
    if not result['done'] or not result['success']:
        raise ValueError('The actual observations must support a successful referenced answer')
    return result, dependencies
