"""Executable finite environments for navigation, inquiry and information goals."""
from collections import deque
from copy import deepcopy
from random import Random


MOVES = {'north': (-1, 0), 'east': (0, 1), 'south': (1, 0), 'west': (0, -1)}
GRID_SIZE = (5, 7)
REGIONS = {
    'A': (0, 0), 'B': (0, 3), 'C': (0, 6),
    'D': (4, 0), 'E': (4, 3), 'F': (4, 6),
}
START = (2, 3)
OBJECT = 'target'
CATEGORIES = ('marker', 'vessel', 'block')
ATTRIBUTES = {'color': ('red', 'blue', 'yellow'), 'shape': ('round', 'square', 'triangle')}


def inside(cell):
    return all(0 <= value < limit for value, limit in zip(cell, GRID_SIZE))


def world(seed):
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError('An episode seed must be an unsigned 32-bit integer')
    random = Random(seed)
    regions = random.sample(list(REGIONS), 4)
    return {
        'objects': {
            identifier: {'region': location, 'category': category,
                         **{key: random.choice(values) for key, values in ATTRIBUTES.items()}}
            for identifier, location, category in zip(
                (OBJECT, 'decoy', 'test_marker', 'spare'), regions,
                (CATEGORIES[0], CATEGORIES[0], *CATEGORIES[1:]))
        },
        'target_region': regions[0],
        'sort_rule': dict(zip(ATTRIBUTES['shape'], random.sample(('bin_1', 'bin_2', 'bin_3'), 3))),
    }


def distance(a, b):
    return sum(abs(x-y) for x, y in zip(a, b))


class GridEpisode:
    def __init__(self, template_id, parameters, seed):
        self.template_id = template_id
        self.parameters = parameters
        self.world = world(seed)
        self.position = START
        self.steps = 0
        self.trace = []
        self.observed = {}
        self.known = set()
        self.proposals = 0
        self.gains = 0
        self.done = False
        self.success = False
        if template_id == 'P005-T01':
            self.budget = 24
            ledger = parameters['ledger']
            self.known = {tuple(fact) for fact in ledger}
            if not self.known <= {(region, aspect) for region in REGIONS for aspect in ('objects', 'exits')}:
                raise ValueError('The public ledger contains an unknown fact')
        else:
            self.budget = parameters['budget']
            if type(self.budget) is not int or not 1 <= self.budget <= 128:
                raise ValueError('Closed-loop tasks require an integer action budget')
        if template_id == 'C77-T01' and parameters['category'] not in CATEGORIES:
            raise ValueError('Use an available public target category')
        if template_id == 'C78-T01' and parameters['history'] != [self.world['target_region']]:
            raise ValueError('The history clue must match the observed target in the seeded prior state')
        if template_id == 'C80-T01' and parameters['question'] != 'Which region contains target?':
            raise ValueError('Use the region query about the persistent target')
        if template_id == 'P006-T01' and (parameters['object'] != OBJECT or parameters['attribute'] not in ATTRIBUTES):
            raise ValueError('Select a supported hidden attribute of target')

    def observe(self):
        # Physical position and locally visible identities are public. Attributes
        # and facts outside the current observation remain private.
        objects = [{'id': identifier, 'category': state['category']}
                   for identifier, state in self.world['objects'].items()
                   if REGIONS[state['region']] == self.position]
        return {'position': list(self.position), 'objects': objects, 'steps': self.steps,
                'budget': self.budget, 'ledger': sorted([list(fact) for fact in self.known])}

    def move(self, direction):
        delta = MOVES[direction]
        cell = tuple(x + dx for x, dx in zip(self.position, delta))
        if not inside(cell):
            return {'feedback': 'blocked_boundary'}
        self.position = cell
        return {'feedback': 'moved'}

    def reveal(self):
        here = [name for name, cell in REGIONS.items() if cell == self.position]
        if not here:
            return {'feedback': 'no_object_observation'}
        region = here[0]
        facts = {identifier: {'region': region, **{key: state[key] for key in ATTRIBUTES}}
                 for identifier, state in self.world['objects'].items() if state['region'] == region}
        index = len(self.trace)
        self.observed[index] = facts
        return {'observation_index': index, 'facts': facts}

    def stop(self, action):
        if self.template_id == 'C77-T01':
            category = self.parameters['category']
            self.success = any(obj['category'] == category and REGIONS[obj['region']] == self.position
                               for obj in self.world['objects'].values())
        elif self.template_id == 'C78-T01':
            self.success = self.position == REGIONS[self.world['target_region']]
        else:
            target = self.world['objects'][OBJECT]
            field = self.parameters.get('attribute', 'region')
            expected = target[field]
            evidence = action.get('evidence')
            self.success = (
                action.get('answer') == expected and isinstance(evidence, list) and bool(evidence)
                and len(set(evidence)) == len(evidence)
                and all(type(i) is int and self.observed.get(i, {}).get(OBJECT, {}).get(field) == expected
                        for i in evidence)
            )
        self.done = True
        return {'feedback': 'stopped'}

    def propose(self, action):
        if set(action) != {'action', 'region', 'observe'}:
            raise ValueError('An information goal specifies region and objects/exits')
        region, aspect = action['region'], action['observe']
        if region not in REGIONS or aspect not in ('objects', 'exits'):
            raise ValueError('Invalid region or information goal')
        self.proposals += 1
        cell = REGIONS[region]
        cost = distance(self.position, cell) + 1
        if self.steps + cost > self.budget:
            self.done = True
            return {'feedback': 'budget_exceeded', 'new_fact': False, 'move_observations': []}
        # The fixed executor follows the row axis then the column axis and
        # produces an updated observation at each move.
        route = []
        for axis, (neg, pos) in enumerate((('north', 'south'), ('west', 'east'))):
            while self.position[axis] != cell[axis]:
                self.move(neg if self.position[axis] > cell[axis] else pos)
                self.steps += 1
                route.append(self.observe())
        self.steps += 1
        fact = (region, aspect)
        new = fact not in self.known
        self.known.add(fact)
        self.gains += int(new)
        self.done = self.proposals == 4 or self.steps == self.budget
        self.success = self.done and self.gains == 4
        return {'feedback': 'observed', 'new_fact': new, 'move_observations': route,
                'facts': (self.reveal()['facts'] if aspect == 'objects' else
                          [direction for direction, delta in MOVES.items()
                           if inside(tuple(x + dx for x, dx in zip(self.position, delta)))])}

    def step(self, action):
        if self.done or self.steps >= self.budget:
            raise ValueError('The episode already reached a terminal state')
        name = action['action']
        before = self.observe()
        if self.template_id == 'P005-T01':
            if name != 'propose':
                raise ValueError('This interface accepts information proposals')
            feedback = self.propose(action)
        else:
            self.steps += 1
            if name in MOVES and set(action) == {'action'}:
                feedback = self.move(name)
            elif name == 'observe' and set(action) == {'action'} and self.template_id in ('C80-T01', 'P006-T01'):
                feedback = self.reveal()
            elif name == 'STOP':
                expected = {'action', 'answer', 'evidence'} if self.template_id in ('C80-T01', 'P006-T01') else {'action'}
                if set(action) != expected:
                    raise ValueError('STOP must follow the declared action interface')
                feedback = self.stop(action)
            else:
                raise ValueError('Action is absent from this episode interface')
            self.done = self.done or self.steps == self.budget
        response = {**self.observe(), **feedback, 'done': self.done, 'success': self.success}
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


class TransferEpisode:
    """Learn a placement rule from verified examples and place an unseen object."""

    def __init__(self, parameters, seed):
        self.rule = world(seed)['sort_rule']
        examples = parameters['examples']
        if (len(examples) != len(self.rule) or {entry['shape']: entry['destination'] for entry in examples} != self.rule
                or len({entry['id'] for entry in examples}) != len(self.rule)):
            raise ValueError('History must contain verified demonstrations distinguishing every rule case')
        self.object = parameters['object']
        if self.object['id'] in {entry['id'] for entry in examples} or self.object['shape'] not in self.rule:
            raise ValueError('Use a new persistent object whose rule class is distinguishable')
        self.budget = parameters['budget']
        if type(self.budget) is not int or not 4 <= self.budget <= 64:
            raise ValueError('The transfer budget must allow grasp, move, release and stop')
        self.trace = []
        self.steps = 0
        self.holding = False
        self.released = False
        self.location = 'start'
        self.destination = None
        self.done = False
        self.success = False

    def observe(self):
        return {'object': self.object, 'location': self.location, 'holding': self.holding,
                'object_location': self.destination or 'start', 'steps': self.steps}

    def step(self, action):
        if self.done:
            raise ValueError('The transfer episode already ended')
        name = action['action']
        before = self.observe()
        valid = True
        if name == 'grasp' and self.location == 'start' and not self.released and not self.holding:
            self.holding = True
        elif name == 'move' and action.get('destination') in {'bin_1', 'bin_2', 'bin_3', 'start'}:
            self.location = action['destination']
            if self.holding:
                self.destination = self.location
        elif name == 'release' and self.holding and self.location != 'start':
            self.released = True
            self.holding = False
        elif name == 'STOP':
            self.done = True
            self.success = self.released and self.destination == self.rule[self.object['shape']]
        else:
            valid = False
        self.steps += 1
        self.done = self.done or self.steps == self.budget
        response = {**self.observe(), 'feedback': 'ok' if valid else 'invalid_precondition',
                    'done': self.done, 'success': self.success}
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


GRID_IDS = frozenset({'C77-T01', 'C78-T01', 'C79-T01', 'C80-T01', 'P005-T01', 'P006-T01'})


def run_episode(template_id, parameters, seed, actions):
    episode = TransferEpisode(parameters, seed) if template_id == 'C79-T01' else GridEpisode(template_id, parameters, seed)
    if not isinstance(actions, list) or not 1 <= len(actions) <= episode.budget:
        raise ValueError('Provide a nonempty action list within the episode budget')
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get('action'), str):
            raise ValueError('Each step must be a structured control action')
        episode.step(action)
    result = {'success': episode.success, 'done': episode.done, 'steps': episode.steps, 'trajectory': episode.trace}
    if template_id == 'P005-T01':
        result['information_gain'] = episode.gains
    return result


def turn_answer(template_id, parameters, seed, actions, turn):
    result = run_episode(template_id, parameters, seed, actions)
    if not result['success'] or type(turn) is not int or not 0 <= turn < len(result['trajectory']):
        raise ValueError('Bind the answer to an executed decision in a successful episode')
    return action_answer(template_id, result['trajectory'][turn]['action'])


def action_answer(template_id, action):
    if template_id == 'P005-T01':
        return {name: action[name] for name in ('region', 'observe')}
    if template_id in ('C80-T01', 'P006-T01'):
        return {'action_or_stop': action['action'],
                **({'answer_at_stop': action['answer'], 'evidence': action['evidence']}
                   if action['action'] == 'STOP' else {})}
    if 'destination' in action:
        return {'action': f"{action['action']}({action['destination']})"}
    return {'action': action['action']}
