"""Executable finite environments for navigation, inquiry and information goals."""
from collections import deque
from copy import deepcopy
from random import Random

from capabilities.task_catalog.interactive_programs import INFORMATION_IDS
from capabilities.dataset_authoring.grid_views import encoded, landmark, projection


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


INQUIRY_IDS = {'P006-T02', 'P006-T03', 'C80-T02'}
EVIDENCE_IDS = {'C80-T03', 'C80-T01', 'P006-T01', *INQUIRY_IDS}
COSTS = {'north': 2, 'south': 2, 'east': 1, 'west': 1, 'observe': 3, 'STOP': 1}
HISTORY_IDS = {'C78-T02', 'C78-T03'}
TRANSFER_IDS = {'C79-T01', 'C79-T02', 'C79-T03'}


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
        if template_id in INFORMATION_IDS:
            self.budget = 24
            self.closed = set()
            self.updates = set()
            if template_id == 'P005-T02':
                regions = parameters.get('closure_rule')
                if not isinstance(regions, list) or not regions or any(r not in REGIONS for r in regions):
                    raise ValueError('closure_rule must list the regions closed after the first proposal')
            if template_id == 'P005-T03':
                updates = parameters.get('update_rule')
                if (not isinstance(updates, list) or not updates
                        or any(not isinstance(f, list) or len(f) != 2 or f[0] not in REGIONS
                               or f[1] not in ('objects', 'exits') for f in updates)):
                    raise ValueError('update_rule must list free [region, aspect] updates')
                self.updates = {tuple(fact) for fact in updates}
            ledger = parameters['ledger'] if template_id == 'P005-T01' else parameters.get('ledger', [])
            self.known = {tuple(fact) for fact in ledger}
            if not self.known <= {(region, aspect) for region in REGIONS for aspect in ('objects', 'exits')}:
                raise ValueError('The public ledger contains an unknown fact')
        else:
            self.budget = parameters['budget']
            if type(self.budget) is not int or not 1 <= self.budget <= 128:
                raise ValueError('Closed-loop tasks require an integer action budget')
        self.field = parameters.get('attribute', 'region')
        self.cost = 0
        self.evidence_sufficient = False
        self.opened = set()
        if template_id in INQUIRY_IDS:
            target = REGIONS[self.world['target_region']]
            self.minimum_evidence_cost = distance(START, target) + 1
            if template_id == 'C80-T02':
                if parameters['question'] != 'Which container contains target?':
                    raise ValueError('Use the target containment question')
                self.field = 'region'
            else:
                fields = {f'What {field} is target?': field for field in ATTRIBUTES}
                if parameters['question'] not in fields:
                    raise ValueError('Use a supported target color or shape query')
                self.field = fields[parameters['question']]
            if template_id == 'P006-T02':
                if parameters['costs'] != COSTS or any(type(cost) != int for cost in parameters['costs'].values()):
                    raise ValueError('Use the frozen answer-independent cost schedule')
                self.minimum_evidence_cost = (abs(START[0] - target[0]) * COSTS['north']
                                              + abs(START[1] - target[1]) * COSTS['east'] + COSTS['observe'])
            if self.minimum_evidence_cost + 1 > self.budget:
                raise ValueError('Evidence and STOP must be reachable within budget')
        if template_id == 'C77-T02':
            self.goal = REGIONS[self.world['target_region']]
            if parameters['goal_image'] != 'target_reference.png' or self.budget < distance(START, self.goal) + 1:
                raise ValueError('Use the seeded, reachable target reference')
        if template_id == 'C80-T03':
            if (parameters['question'] != 'Which cube is nearer the front camera, orange or blue?'
                    or parameters['initial_view'] != 'front orthographic along +Y'
                    or parameters['api'] != 'side (+Y rightward), STOP with color and evidence indices'
                    or self.budget < 2):
                raise ValueError('Use the calibrated front and side view protocol')
            self.near = bool(seed % 2)
            self.side = False
        if template_id == 'C77-T03':
            cue = parameters['history_cue']
            if (not isinstance(cue, list) or len(cue) < 2 or any(region not in REGIONS for region in cue)
                    or cue[-1] != self.world['target_region'] or cue[-2] == cue[-1]):
                raise ValueError('Historical visits must end at the seeded target')
            self.recalled = None
            self.goal = REGIONS[cue[-1]]
            if distance(START, self.goal) + 2 > self.budget:
                raise ValueError('Recall, navigation and STOP exceed budget')
        if template_id == 'C77-T01' and parameters['category'] not in CATEGORIES:
            raise ValueError('Use an available public target category')
        if template_id == 'C78-T01' and parameters['history'] != [self.world['target_region']]:
            raise ValueError('The history clue must match the observed target in the seeded prior state')
        if template_id in HISTORY_IDS:
            self.repeated_failures = 0
            history = parameters['history']
            markers = [obj['region'] for obj in self.world['objects'].values() if obj['category'] == 'marker']
            if template_id == 'C78-T02':
                if (parameters['goal'] != 'Reach the last confirmed target region and STOP.'
                        or not isinstance(history, list) or len(history) != 2
                        or any(region not in REGIONS for region in history) or history[0] == history[1]):
                    raise ValueError('Require two distinct successive confirmed target locations')
                self.goal = REGIONS[history[-1]]
            else:
                if (parameters['goal'] != 'Reach an available marker and STOP.'
                        or not isinstance(history, list) or len(history) != 1 or history[0] not in markers):
                    raise ValueError('Require exactly one unavailable marker')
                self.blocked = REGIONS[history[0]]
                self.goal = REGIONS[next(region for region in markers if region != history[0])]
            if distance(START, self.goal) + 1 > self.budget:
                raise ValueError('Budget cannot reach the history-dependent goal')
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
        if self.template_id in ('C77-T02', 'C80-T03'):
            image = landmark(self.position) if self.template_id == 'C77-T02' else projection(self.near, self.side)
            return {'image_png_base64': encoded(image), 'steps': self.steps, 'budget': self.budget}
        if self.template_id in INQUIRY_IDS or self.template_id == 'C77-T03':
            state = {'position': list(self.position), 'steps': self.steps, 'budget': self.budget, 'cost': self.cost}
            if self.template_id == 'C80-T02':
                state['opened'] = sorted(self.opened)
            return state
        if self.template_id in HISTORY_IDS:
            return {'position': list(self.position), 'steps': self.steps, 'budget': self.budget,
                    'markers': sorted(obj['region'] for obj in self.world['objects'].values()
                                      if obj['category'] == 'marker') if self.template_id == 'C78-T03' else []}
        if self.template_id in ('P005-T02', 'P005-T03'):
            return {'position': list(self.position), 'steps': self.steps, 'budget': self.budget,
                    'ledger': sorted([list(fact) for fact in self.known]),
                    'closed_regions': sorted(self.closed), 'proposals': self.proposals,
                    'available_requests': [[region, aspect] for region in REGIONS if region not in self.closed
                                           for aspect in ('objects', 'exits') if (region, aspect) not in self.known]}
        return {'position': list(self.position), 'objects': objects, 'steps': self.steps,
                'budget': self.budget, 'ledger': sorted([list(fact) for fact in self.known])}

    def move(self, direction):
        delta = MOVES[direction]
        cell = tuple(x + dx for x, dx in zip(self.position, delta))
        if not inside(cell):
            return {'feedback': 'blocked_boundary'}
        if self.template_id == 'C78-T03' and cell == self.blocked:
            self.repeated_failures += 1
            return {'feedback': 'marker_unavailable'}
        self.position = cell
        return {'feedback': 'moved'}

    def reveal(self):
        here = [name for name, cell in REGIONS.items() if cell == self.position]
        if not here:
            return {'feedback': 'no_object_observation'}
        region = here[0]
        facts = {identifier: {'region': region, **{key: state[key] for key in ATTRIBUTES}}
                 for identifier, state in self.world['objects'].items() if state['region'] == region}
        if self.template_id == 'C80-T02':
            self.opened.add(region)
        index = len(self.trace)
        self.observed[index] = facts
        return {'observation_index': index, 'facts': facts}

    def stop(self, action):
        if self.template_id == 'C77-T01':
            category = self.parameters['category']
            self.success = any(obj['category'] == category and REGIONS[obj['region']] == self.position
                               for obj in self.world['objects'].values())
        elif self.template_id == 'C77-T02':
            self.success = self.position == self.goal
        elif self.template_id == 'C80-T03':
            evidence = action['evidence']
            self.success = (action['answer'] == ('orange' if self.near else 'blue')
                            and isinstance(evidence, list) and bool(evidence)
                            and all(type(index) is int and index in self.observed for index in evidence)
                            and len(set(evidence)) == len(evidence))
        elif self.template_id == 'C77-T03':
            self.success = self.position == self.goal and self.recalled == self.world['target_region']
        elif self.template_id in HISTORY_IDS:
            self.success = self.position == self.goal
        elif self.template_id == 'C78-T01':
            self.success = self.position == REGIONS[self.world['target_region']]
        else:
            target = self.world['objects'][OBJECT]
            field = self.field
            expected = target[field]
            evidence = action.get('evidence')
            self.evidence_sufficient = (
                isinstance(evidence, list) and bool(evidence)
                and all(type(i) is int and self.observed.get(i, {}).get(OBJECT, {}).get(field) == expected
                        for i in evidence)
                and len(set(evidence)) == len(evidence)
            )
            self.success = action.get('answer') == expected and self.evidence_sufficient
        self.done = True
        return {'feedback': 'stopped'}

    def propose(self, action):
        if set(action) != {'action', 'region', 'observe'}:
            raise ValueError('An information goal specifies region and objects/exits')
        region, aspect = action['region'], action['observe']
        if region not in REGIONS or aspect not in ('objects', 'exits'):
            raise ValueError('Invalid region or information goal')
        self.proposals += 1
        if region in self.closed:
            self.steps += 1
            self.done = self.proposals == 4 or self.steps == self.budget
            return {'feedback': 'closed_region', 'new_fact': False, 'move_observations': []}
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
        if self.template_id in INFORMATION_IDS:
            if name != 'propose':
                raise ValueError('This interface accepts information proposals')
            feedback = self.propose(action)
            if self.proposals == 1:
                if self.template_id == 'P005-T02':
                    self.closed.update(self.parameters['closure_rule'])
                elif self.template_id == 'P005-T03':
                    self.known.update(self.updates)
        else:
            self.steps += 1
            charge = COSTS.get(name, 1) if self.template_id == 'P006-T02' else 1
            self.cost += charge
            if self.cost > self.budget:
                raise ValueError('Action exceeds the remaining observation budget')
            if self.template_id == 'C77-T03' and self.steps == 1:
                if name != 'recall' or set(action) != {'action', 'region'} or action['region'] not in REGIONS:
                    raise ValueError('First recall the final historical region')
                self.recalled = action['region']
                feedback = {'feedback': 'recorded'}
            elif self.template_id == 'C80-T03' and name != 'STOP':
                if action != {'action': 'side'}:
                    raise ValueError('Only side observation and STOP are available')
                self.side = True
                index = len(self.trace)
                self.observed[index] = self.observe()
                feedback = {'observation_index': index}
            elif name in MOVES and set(action) == {'action'}:
                feedback = self.move(name)
            elif (self.template_id in EVIDENCE_IDS and set(action) == {'action'}
                  and name == ('open' if self.template_id == 'C80-T02' else 'observe')):
                feedback = self.reveal()
            elif name == 'STOP':
                expected = {'action', 'answer', 'evidence'} if self.template_id in EVIDENCE_IDS else {'action'}
                if set(action) != expected:
                    raise ValueError('STOP must follow the declared action interface')
                feedback = self.stop(action)
            else:
                raise ValueError('Action is absent from this episode interface')
            self.done = self.done or self.cost == self.budget
        response = {**self.observe(), **feedback, 'done': self.done, 'success': self.success}
        self.trace.append({'observation': before, 'action': deepcopy(action), 'response': response})
        return response


class TransferEpisode:
    """Learn a placement rule from verified examples and place an unseen object."""

    def __init__(self, parameters, seed, template_id='C79-T01'):
        self.rule = world(seed)['sort_rule']
        self.repeated_failures = 0
        self.failures = {}
        if template_id == 'C79-T03':
            examples = parameters['source_history']
            target = parameters['goal']
            if (set(target) != {'id', 'shape', 'material'} or not target['material']
                    or any(not entry['material'] or entry['material'] == target['material'] for entry in examples)):
                raise ValueError('Transfer requires a new material and a complete source history')
        elif template_id == 'C79-T02':
            examples = []
            target = parameters['goal']
            if set(target) != {'id', 'shape'} or len(parameters['examples']) != 2 * len(self.rule):
                raise ValueError('Use one controlled success/failure pair per shape')
            for shape, destination in self.rule.items():
                pair = [entry for entry in parameters['examples'] if entry['shape'] == shape]
                if len(pair) != 2 or pair[0]['id'] != pair[1]['id'] or any(
                        set(entry) != {'id', 'shape', 'destination', 'success'} for entry in pair):
                    raise ValueError('Only placement may vary within a demonstration pair')
                good, bad = sorted(pair, key=lambda entry: entry['destination'] != destination)
                if (good['success'] is not True or bad['success'] is not False
                        or bad['destination'] == destination or bad['destination'] not in self.rule.values()):
                    raise ValueError('Demonstrations disagree with the hidden placement rule')
                examples.append(good)
                self.failures[shape] = bad['destination']
        else:
            examples = parameters['examples']
            target = parameters['object']
        if (len(examples) != len(self.rule) or {entry['shape']: entry['destination'] for entry in examples} != self.rule
                or len({entry['id'] for entry in examples}) != len(self.rule)):
            raise ValueError('History must contain verified demonstrations distinguishing every rule case')
        self.object = target
        if self.object['id'] in {entry['id'] for entry in examples} or self.object['shape'] not in self.rule:
            raise ValueError('Use a new persistent object whose rule class is distinguishable')
        self.budget = 8 if template_id == 'C79-T03' else parameters['budget']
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
            if self.destination == self.failures.get(self.object['shape']):
                self.repeated_failures += 1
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


GRID_IDS = frozenset({'C77-T01', 'C78-T01', *HISTORY_IDS, *TRANSFER_IDS, *INQUIRY_IDS, 'C77-T02', 'C80-T03', 'C77-T03', 'C80-T01', *INFORMATION_IDS, 'P006-T01'})


def create_episode(template_id, parameters, seed):
    if template_id in TRANSFER_IDS:
        return TransferEpisode(parameters, seed, template_id)
    return GridEpisode(template_id, parameters, seed)


def run_episode(template_id, parameters, seed, actions):
    episode = create_episode(template_id, parameters, seed)
    if not isinstance(actions, list) or not 1 <= len(actions) <= episode.budget:
        raise ValueError('Provide a nonempty action list within the episode budget')
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get('action'), str):
            raise ValueError('Each step must be a structured control action')
        episode.step(action)
    result = {'success': episode.success, 'done': episode.done, 'steps': episode.steps, 'trajectory': episode.trace}
    if template_id in INFORMATION_IDS:
        result['information_gain'] = episode.gains
    if template_id in INQUIRY_IDS:
        result.update(cost=episode.cost, minimum_evidence_cost=episode.minimum_evidence_cost,
                      evidence_sufficient=episode.evidence_sufficient)
        if template_id == 'P006-T03':
            first = next((index for index, facts in episode.observed.items() if OBJECT in facts), None)
            result['stop_efficiency'] = (1 / (episode.steps - first - 1)
                                         if episode.evidence_sufficient else 0)
    if template_id == 'C77-T02':
        shortest = distance(START, episode.goal)
        result['spl'] = int(episode.success) * shortest / max(shortest, episode.steps - 1)
    if template_id == 'C77-T03':
        shortest = distance(START, episode.goal)
        reached = episode.position == episode.goal and actions[-1]['action'] == 'STOP'
        result.update(memory_retrieved=episode.recalled == episode.world['target_region'],
                      navigation_success=reached, spl=int(reached) * shortest / max(shortest, episode.steps - 2))
    if template_id in ('C78-T03', 'C79-T02'):
        result['repeated_failures'] = episode.repeated_failures
    return result


def turn_answer(template_id, parameters, seed, actions, turn):
    result = run_episode(template_id, parameters, seed, actions)
    if not result['success'] or type(turn) is not int or not 0 <= turn < len(result['trajectory']):
        raise ValueError('Bind the answer to an executed decision in a successful episode')
    return action_answer(template_id, result['trajectory'][turn]['action'])


def action_answer(template_id, action):
    if template_id in INFORMATION_IDS:
        return {name: action[name] for name in ('region', 'observe')}
    if template_id == 'C77-T03' and action['action'] == 'recall':
        return {'action': f"recall({action['region']})"}
    if template_id in EVIDENCE_IDS:
        return {'action_or_stop': action['action'],
                **({'answer_at_stop': action['answer'], 'evidence': action['evidence']}
                   if action['action'] == 'STOP' else {})}
    if 'destination' in action:
        return {'action': f"{action['action']}({action['destination']})"}
    return {'action': action['action']}


def matches_grid_projection(public, expected):
    return public.mode == 'RGB' and public.size == expected.size and public.tobytes() == expected.tobytes()


def validate_grid_views(template_id, record, base, receipt, seed):
    from pathlib import Path
    from PIL import Image

    expected = [projection(bool(seed % 2))]
    if template_id == 'C77-T02':
        expected = [landmark(START), landmark(REGIONS[world(seed)['target_region']])]
    names = list(record.get('media', ()))
    if len(names) != 1:
        raise ValueError('Provide one initial observation')
    if template_id == 'C77-T02':
        names.extend(record.get('assets', ()))
    paths = [(Path(base) / name).resolve() for name in names]
    if len(paths) != len(expected) or (len(paths) == 2 and paths[1].name != 'target_reference.png'):
        raise ValueError('Supply the initial image and, for navigation, the separate target reference')
    for path, image in zip(paths, expected):
        if str(path) not in receipt['artifacts']:
            raise ValueError('Grid views require accepted capture files')
        with Image.open(path) as public:
            if not matches_grid_projection(public, image):
                raise ValueError('Public observation differs from the executed grid projection')
    return set(paths)
