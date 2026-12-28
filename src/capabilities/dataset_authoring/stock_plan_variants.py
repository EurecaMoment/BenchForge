"""Replay and independently verify path and symbolic planning variants."""
from fractions import Fraction
from heapq import heappop, heappush
from itertools import count
import math


def _cost(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError('Costs and budgets must be finite nonnegative numbers')
    return Fraction(str(value))


def _minimum(start, complete, expand):
    # Strict improvement makes zero-cost cycles terminate on these finite states.
    serial = count()
    queue = [(0, next(serial), start)]
    best = {start: 0}
    previous = {start: None}
    while queue:
        total, _, state = heappop(queue)
        if total != best[state]:
            continue
        if complete(state):
            steps = []
            while previous[state] is not None:
                state, step = previous[state]
                steps.append(step)
            return total, steps[::-1]
        for action, successor, cost in expand(state):
            candidate = total + cost
            if candidate < best.get(successor, math.inf):
                best[successor] = candidate
                previous[successor] = state, action
                heappush(queue, (candidate, next(serial), successor))
    return None, None


def _layout(p):
    from capabilities.dataset_authoring.route_graph import legal_path

    grid = p['grid']
    if (not isinstance(grid, list) or not grid or not isinstance(grid[0], list) or not grid[0]
            or any(not isinstance(row, list) or len(row) != len(grid[0])
                   or any(type(cell) is not int or cell not in (0, 1) for cell in row) for row in grid)):
        raise ValueError('Use a rectangular binary grid')

    def cell(point):
        if not isinstance(point, list) or not legal_path(grid, [point], point, point):
            raise ValueError('Start, goal and waypoints must be traversable [row, column] cells')
        return tuple(point)

    return grid, cell(p['start']), cell(p['goal']), cell


GRID_ROUTE_CONTEXT = 'Bound route data.'


def grid_route_context(template_id, parameters):
    """Render the map and query used by the stock route oracle for the reader."""
    import json

    grid, start, goal, _ = _layout(parameters)
    rows = '\n'.join(''.join(map(str, row)) for row in grid)
    line = (f'{GRID_ROUTE_CONTEXT} Coordinates are zero-based [row, column]. '
            f'Start {list(start)}. Goal {list(goal)}. '
            f'0 is open and 1 is blocked. Grid rows in index order:\n{rows}')
    if template_id == 'C71-T02':
        waypoints = json.dumps(parameters['waypoints'], allow_nan=False)
        shortest = 'Return a shortest valid route.' if parameters['rules']['shortest'] else 'Any valid route is accepted.'
        line += f'\nVisit waypoints in order {waypoints}. Repeated cells are allowed. {shortest}'
    elif template_id == 'C71-T03':
        costs = json.dumps(parameters['costs']['nodes'], separators=(',', ':'), allow_nan=False)
        start_cost = 'Include' if parameters['costs']['include_start'] else 'Exclude'
        budget = json.dumps(parameters['budget'], allow_nan=False)
        line += f'\nBudget {budget}. {start_cost} the start cost. Per-cell costs {costs}.'
    return line


def waypoint_path(p):
    from capabilities.dataset_authoring.route_graph import shortest_grid

    grid, start, goal, cell = _layout(p)
    rules = p['rules']
    if (not isinstance(rules, dict) or set(rules) != {'ordered', 'allow_repeats', 'shortest'}
            or rules['ordered'] is not True or rules['allow_repeats'] is not True
            or type(rules['shortest']) is not bool):
        raise ValueError('Use ordered=true, allow_repeats=true and a boolean shortest rule')
    if not isinstance(p['waypoints'], list) or not p['waypoints']:
        raise ValueError('Declare at least one ordered waypoint')
    waypoints = [cell(point) for point in p['waypoints']]
    path = [list(start)]
    for finish in [*waypoints, goal]:
        segment = shortest_grid({'grid': grid, 'start': path[-1], 'goal': finish})['path']
        if segment is None:
            return {'path': None}
        path.extend(segment[1:])
    return {'path': path, 'cost': len(path) - 1}


def _weights(p):
    grid, start, goal, _ = _layout(p)
    costs = p['costs']
    if (not isinstance(costs, dict) or set(costs) != {'nodes', 'include_start'}
            or type(costs['include_start']) is not bool or not isinstance(costs['nodes'], list)
            or len(costs['nodes']) != len(grid)
            or any(not isinstance(row, list) or len(row) != len(grid[0]) for row in costs['nodes'])):
        raise ValueError('Use costs.nodes matching the grid and an explicit boolean costs.include_start')
    weights = {(r, c): _cost(value) for r, row in enumerate(costs['nodes']) for c, value in enumerate(row)
               if grid[r][c] == 0}
    return start, goal, weights, _cost(p['budget'])


def budget_path(p):
    start, goal, weights, budget = _weights(p)

    def expand(point):
        r, c = point
        for step in ((r - 1, c), (r, c - 1), (r, c + 1), (r + 1, c)):
            if step in weights:
                yield list(step), step, weights[step]

    cost, steps = _minimum(start, lambda point: point == goal, expand)
    if steps is None:
        return {'path': None}
    if p['costs']['include_start']:
        cost += weights[start]
    if cost > budget:
        return {'path': None}
    return {'path': [list(start), *steps], 'cost': float(cost)}


def valid_route(tid, p, prediction):
    from capabilities.dataset_authoring.route_graph import legal_path

    path = prediction['path']
    waypoint = tid == 'C71-T02'
    if path is None:
        expected = waypoint_path(p) if waypoint else budget_path(p)
        return expected['path'] is None and 'cost' not in prediction
    if not legal_path(p['grid'], path, p['start'], p['goal']):
        return False
    if waypoint:
        position = 0
        for required in p['waypoints']:
            try:
                position = path.index(required, position)
            except ValueError:
                return False
        cost = len(path) - 1
        if p['rules']['shortest'] and cost != waypoint_path(p).get('cost'):
            return False
    else:
        _, _, weights, budget = _weights(p)
        charged = path if p['costs']['include_start'] else path[1:]
        cost = sum(weights[tuple(cell)] for cell in charged)
        if cost > budget:
            return False
    return 'cost' not in prediction or prediction['cost'] == float(cost)


def _plan_inputs(p, weighted):
    def predicates(values):
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError('Supply lists of predicate IDs')
        return frozenset(values)

    start, goal = predicates(p['state']), predicates(p['goal'])
    forbidden = frozenset() if weighted else predicates(p['forbidden'])
    rules = p['rules']
    if not isinstance(rules, dict) or not rules or not goal or forbidden & (start | goal):
        raise ValueError('Require a valid initial state, attainable goal and nonempty action vocabulary')
    for name, rule in rules.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(rule, dict)
                or set(rule) - {'require', 'add', 'remove'}):
            raise ValueError('Use named actions with require/add/remove lists')
        for values in rule.values():
            predicates(values)
    costs = p['costs'] if weighted else dict.fromkeys(rules, 1)
    if not isinstance(costs, dict) or costs.keys() != rules.keys():
        raise ValueError('Supply a cost for each declared action')
    return start, goal, forbidden, {name: _cost(costs[name]) for name in sorted(costs)}


def _solution(p, weighted):
    from capabilities.dataset_authoring.discrete_rules import apply_rules

    start, goal, forbidden, costs = _plan_inputs(p, weighted)

    def expand(state):
        for name, cost in costs.items():
            successor = apply_rules(state, [name], p['rules'])
            if successor is not None and not forbidden & successor:
                yield {'action': name}, frozenset(successor), cost

    cost, actions = _minimum(start, lambda state: goal <= state, expand)
    if actions is None:
        raise ValueError('The declared goal is unreachable under the published rules')
    return cost, actions


def safe_plan(p):
    return {'actions': _solution(p, False)[1]}


def minimum_plan(p):
    return {'actions': _solution(p, True)[1]}


def valid_plan(tid, p, prediction):
    from capabilities.dataset_authoring.discrete_rules import apply_rules

    weighted = tid == 'P004-T03'
    state, goal, forbidden, costs = _plan_inputs(p, weighted)
    if not isinstance(prediction['actions'], list):
        return False
    total = 0
    for action in prediction['actions']:
        if (not isinstance(action, dict) or set(action) != {'action'}
                or not isinstance(action['action'], str) or action['action'] not in costs):
            return False
        name = action['action']
        state = apply_rules(state, [name], p['rules'])
        if state is None or state & forbidden:
            return False
        total += costs[name]
    return goal <= state and (not weighted or total == _solution(p, True)[0])


def shortest_route_trials(p):
    """Offer a destination change and an obstacle outside an optimal route."""
    from capabilities.dataset_authoring.route_graph import shortest_grid

    grid, start, goal, _ = _layout(p)
    path = shortest_grid(p)['path']
    free = ((r, c) for r, row in enumerate(grid) for c, value in enumerate(row) if value == 0)
    if path and len(path) > 1:
        yield 'goal', path[-2]
    else:
        alternative = next((point for point in free if point != goal), None)
        if alternative is not None:
            yield 'goal', list(start if path is None else alternative)
        elif path is None:
            yield 'goal', list(start)
    retained = {start, goal, *(tuple(point) for point in path or ())}
    # Closing a cell outside a known optimum keeps that route feasible and
    # cannot create a shorter route or connect an unreachable destination.
    for r, row in enumerate(grid):
        for c, value in enumerate(row):
            if value == 0 and (r, c) not in retained:
                updated = [cells[:] for cells in grid]
                updated[r][c] = 1
                yield 'grid', updated
                return


def route_trials(p):
    yield 'goal', p['start']
    if 'budget' in p:
        yield 'budget', 0
        yield 'budget', p['budget'] + 1
    else:
        yield 'rules', {**p['rules'], 'shortest': not p['rules']['shortest']}


def plan_trials(p):
    if p['state']:
        yield 'goal', [p['state'][0]]
    yield 'state', list(reversed(p['state']))
    if 'costs' in p:
        yield 'costs', {name: cost * 2 for name, cost in p['costs'].items()}


def history_trials(p):
    for target in sorted(set(p['history'][0]) - {'time', p['object']}):
        yield 'object', target
