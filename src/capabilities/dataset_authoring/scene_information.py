"""Information-goal proposals over a physically recorded six-region map."""
from collections import deque
from copy import deepcopy

from capabilities.dataset_authoring.grid_episodes import MOVES
from capabilities.dataset_authoring.scene_navigation import validate_native_reference


REGIONS = ('A', 'B', 'C', 'D', 'E', 'F')
ASPECTS = ('objects', 'exits')
BUDGET = 24


def _path(links, start, goal):
    queue = deque([(start, [start])])
    visited = {start}
    while queue:
        cell, path = queue.popleft()
        if cell == goal:
            return path
        for delta in MOVES.values():
            adjacent = tuple(a+b for a,b in zip(cell, delta))
            if adjacent not in visited and frozenset((cell, adjacent)) in links:
                visited.add(adjacent)
                queue.append((adjacent, path+[adjacent]))
    raise ValueError('The selected information region is not reachable in native evidence')


def derive_information(record, base, receipt, reference, *, requirements=None):
    """Bind region observations and costs to the same executed physical trajectory."""
    shadow = {**record, 'template_id': 'C77-T01', 'parameters': reference['parameters']}
    replayed, dependencies = validate_native_reference(
        shadow, base, receipt, reference['derivation'], requirements=requirements)
    grid = reference['derivation']['native_navigation']
    route = [tuple(replayed['trajectory'][0]['observation']['position'])]
    route.extend(tuple(turn['response']['position']) for turn in replayed['trajectory'] if turn['action']['action'] != 'STOP')
    cells = set(route)
    row_min, row_max = min(cell[0] for cell in cells), max(cell[0] for cell in cells)
    col_min, col_max = min(cell[1] for cell in cells), max(cell[1] for cell in cells)
    # A public 7x5 regional map covers the actual travelled footprint. Its
    # movement costs are the certified 0.5 m underlying path costs, not
    # imaginary unit-distance moves in the coarse regional map.
    def coarse(cell):
        return (min(4, int(5*(cell[0]-row_min)/(row_max-row_min+1))),
                min(6, int(7*(cell[1]-col_min)/(col_max-col_min+1))))

    anchors, used = [], set()
    for at, cell in enumerate(route):
        region = coarse(cell)
        if region not in used:
            used.add(region)
            anchors.append((at, cell, region))
    if len(anchors) < 6:
        raise ValueError('The measured route does not visit six independent public regions')
    anchors = [anchors[min(i*(len(anchors)-1)//5, len(anchors)-1)] for i in range(6)]
    if len({coarse_cell for _, _, coarse_cell in anchors}) != 6:
        raise ValueError('The measured regions are not unique')
    links = {frozenset(map(tuple, link)) for link in grid['links'] if all(tuple(cell) in cells for cell in link)}
    regions = {key: list(region) for key, (_, _, region) in zip(REGIONS, anchors)}
    native_cells = {key: list(cell) for key, (_, cell, _) in zip(REGIONS, anchors)}
    costs = {}
    facts = {}
    cards = grid.get('reference_cards', {})
    for key, (_, cell, _) in zip(REGIONS, anchors):
        costs[key] = {other: len(_path(links, cell, tuple(native_cells[other]))) - 1 for other in REGIONS}
        card = cards.get(f'{cell[0]},{cell[1]}')
        if card is None:
            raise ValueError('Every region needs a real registered observation')
        facts[key] = {'objects': [{'id': row['id'], 'category': row['category']} for row in card],
                      'exits': [direction for direction, delta in MOVES.items()
                                if frozenset((cell, tuple(a+b for a,b in zip(cell,delta)))) in links]}
    environment = {'scene_id': reference['parameters']['environment'], 'grid_size': [5,7],
                   'regions': regions, 'start_region': 'A', 'move_costs': costs,
                   'cost_unit': 'one certified native 0.5m body move'}
    if sum(costs[a][b]+1 for a,b in zip(REGIONS[:4],REGIONS[1:5])) > BUDGET:
        raise ValueError('Four ordered independent region observations exceed the frozen information budget')
    # A question may provide additional pre-known facts from the same measured
    # source (for example, a previous observer's public notes). The facts are
    # always retrieved from these independently certified observation cards.
    ledger = record.get('parameters', {}).get('ledger', [['A','objects'],['A','exits']])
    available = {(region, aspect) for region in REGIONS for aspect in ASPECTS}
    if (not isinstance(ledger, list) or
            any(not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(value, str) for value in pair) for pair in ledger)):
        raise ValueError('Every known fact must identify a measured region and aspect')
    known = set(map(tuple, ledger))
    if len(known) != len(ledger) or not known <= available:
        raise ValueError('The public initial ledger must contain unique certified facts')
    result = {'schema': 'benchforge.certified-scene-information/v1', 'environment': environment,
              'facts': facts, 'native_cells': native_cells, 'route_indices': {key: at for key,(at,_,_) in zip(REGIONS,anchors)},
              'initial_ledger': ledger}
    return result, dependencies


class SceneInformationEpisode:
    """Run the original four-new-fact objective on actual observed regions."""

    def __init__(self, parameters, binding):
        if (binding.get('schema') != 'benchforge.certified-scene-information/v1'
                or parameters['environment'] != binding['environment']
                or parameters['ledger'] != binding['initial_ledger']):
            raise ValueError('Use the certified public information map and initial ledger')
        self.environment = binding['environment']
        self.facts = binding['facts']
        self.known = set(map(tuple, parameters['ledger']))
        self.position = self.environment['start_region']
        self.steps = self.gains = self.proposals = 0
        self.done = self.success = False
        self.trace = []

    def observe(self):
        return {'map': self.environment, 'position': self.position, 'steps': self.steps,
                'budget': BUDGET, 'knowledge_ledger': [
                    {'region': region, 'observe': aspect, 'facts': self.facts[region][aspect]}
                    for region, aspect in sorted(self.known)]}

    def step(self, action):
        if self.done or not isinstance(action, dict) or set(action) != {'action','region','observe'} or action['action'] != 'propose':
            raise ValueError('Submit an information goal in the unfinished episode')
        region, aspect = action['region'], action['observe']
        if region not in REGIONS or aspect not in ASPECTS:
            raise ValueError('Select an existing region and one observable aspect')
        before = self.observe()
        movement = self.environment['move_costs'][self.position][region]
        cost = movement + 1
        self.proposals += 1
        if self.steps + cost > BUDGET:
            self.done = True
            response = {**self.observe(),'feedback':'budget_exceeded','new_fact':False,
                        'done':True,'success':False}
        else:
            self.steps += cost
            self.position = region
            pair = (region,aspect)
            new = pair not in self.known
            self.known.add(pair)
            self.gains += int(new)
            self.done = self.proposals == 4 or self.steps == BUDGET
            self.success = self.done and self.gains == 4
            response = {**self.observe(),'feedback':'observed','new_fact':new,
                        'facts':self.facts[region][aspect],'movement_cost':movement,
                        'done':self.done,'success':self.success}
        self.trace.append({'observation':before,'action':deepcopy(action),'response':response})
        return response


def replay_information(parameters,binding,actions):
    episode = SceneInformationEpisode(parameters,binding)
    if not isinstance(actions,list) or not 1 <= len(actions) <= 4:
        raise ValueError('Provide one to four information goals')
    for action in actions:
        episode.step(action)
    return {'success':episode.success,'done':episode.done,'steps':episode.steps,
            'information_gain':episode.gains,'trajectory':episode.trace}


def validate_information_reference(record, base, receipt, derivation, *, requirements=None):
    binding, dependencies = derive_information(
        record,base,receipt,derivation['navigation_reference'],requirements=requirements)
    if binding != derivation.get('native_information'):
        raise ValueError('Information map or facts differ from the registered physical reference')
    result = replay_information(record['parameters'],binding,derivation['actions'])
    anchors = [binding['route_indices'][a['region']] for a in derivation['actions']]
    if not result['success'] or anchors != sorted(anchors) or len(set(anchors)) < 2:
        raise ValueError('The successful reference must follow physically visited information regions')
    return result,dependencies
