"""C53 candidate-only weighted routes and egocentric unit-grid instructions."""

from fractions import Fraction
from math import isfinite


def _options(values, field):
    from capabilities.dataset_authoring.route_graph import labeled_values

    choices = dict(labeled_values(values, field))
    if len(choices) < 2 or any(not isinstance(key, str) or not key.strip() for key in choices):
        raise ValueError(f'{field} needs at least two distinct public option IDs')
    return choices


def _edge_costs(graph, costs):
    directed = {tuple(pair) for pair in graph.get('edges_directed', [])}
    symmetric = {tuple(pair) for pair in graph.get('edges_undirected', [])}
    symmetric.update((b, a) for a, b in list(symmetric))
    declared = directed | symmetric
    if not isinstance(costs, list) or not costs:
        raise ValueError('costs must list [from, to, nonnegative cost] entries')
    weights = {}
    for row in costs:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError('Each edge cost must be [from, to, nonnegative cost]')
        a, b, cost = row
        if not isinstance(a, str) or not isinstance(b, str) or (a, b) not in declared:
            raise ValueError('Cost supplied for an undeclared edge')
        if (a, b) in weights:
            raise ValueError('Declare each edge cost once, including undirected edges')
        if type(cost) not in (int, float) or cost < 0 or (type(cost) is float and not isfinite(cost)):
            raise ValueError('Expected a finite nonnegative edge cost')
        weights[a, b] = Fraction(str(cost))
        if (a, b) in symmetric:
            weights[b, a] = weights[a, b]
    if weights.keys() != declared:
        raise ValueError('Every declared edge needs a cost')
    return weights


def _weighted_paths(parameters):
    """Bind candidate paths to the exact edges used by the scorer."""
    from capabilities.dataset_authoring.route_graph import _graph_route_data, _graph_routes

    graph = parameters['map']
    if not isinstance(graph, dict):
        raise ValueError('Expected a public traversability graph')
    nodes, edges, start, goal = _graph_route_data(graph, parameters['start'], parameters['goal'])
    if len(set(graph['nodes'])) != len(graph['nodes']):
        raise ValueError('Graph node IDs must be distinct')
    weights = _edge_costs(graph, parameters['costs'])
    candidates = _options(_graph_routes(parameters['routes']), 'routes')
    paths = {}
    for key, route in candidates.items():
        if isinstance(route, dict) and set(route) == {'waypoint_nodes'}:
            route = route['waypoint_nodes']
        if not isinstance(route, list) or not route or any(
                not isinstance(node, str) or node not in graph['nodes'] for node in route):
            raise ValueError('Each candidate must list declared waypoint nodes')
        if start not in nodes or goal not in nodes or route[0] != start or route[-1] != goal:
            continue
        steps = list(zip(route, route[1:]))
        if all(edge in edges for edge in steps):
            paths[key] = steps
    return weights, paths


def minimum_cost_route(parameters):
    """Compare traversable candidates only. A single-choice tie has no unique key."""
    weights, paths = _weighted_paths(parameters)
    totals = {key: sum(weights[edge] for edge in steps) for key, steps in paths.items()}
    if not totals:
        raise ValueError('No traversable start-to-goal candidate')
    minimum = min(totals.values())
    winners = [key for key, total in totals.items() if total == minimum]
    if len(winners) != 1:
        raise ValueError('Minimum-cost candidates tie; supply a unique minimum for single choice')
    return {'choice_id': winners[0]}


def weighted_trials(parameters):
    """Perturb one public toll at a time. Replay decides whether the winner changed."""
    costs = parameters['costs']
    # Some alternatives share every expensive edge with the baseline except
    # for several distinct edges. Favor their whole path in one cost-table
    # intervention; the solver still has to prove that the winner changes.
    _, paths = _weighted_paths(parameters)
    undirected = {frozenset(edge) for edge in parameters['map'].get('edges_undirected', ())}
    penalty = 1 + max(map(len, paths.values()), default=0)
    for steps in paths.values():
        traversed = set(steps)
        replacement = [[a, b, 1 if ((a, b) in traversed or
                        (frozenset((a, b)) in undirected and (b, a) in traversed)) else penalty]
                       for a, b, _ in costs]
        if replacement != costs:
            yield 'costs', replacement
    penalty = 1 + sum(int(row[2]) + 1 for row in costs)
    for index, (a, b, cost) in enumerate(costs):
        for value in (penalty, 0):
            if value != cost:
                yield 'costs', [*costs[:index], [a, b, value], *costs[index + 1:]]


def require_weighted_route_comparison(parameters):
    """Require a real weighted choice and a replayable cost intervention."""
    _, paths = _weighted_paths(parameters)
    if len(paths) < 2:
        raise ValueError('Provide at least two traversable candidate routes between the same start and goal. '
                         'Check every directed edge and publish the complete edge-cost table.')
    baseline = minimum_cost_route(parameters)
    for field, value in weighted_trials(parameters):
        try:
            alternative = minimum_cost_route({**parameters, field: value})
        except ValueError:
            continue
        if alternative != baseline:
            return
    raise ValueError('Supply competing routes whose winner can change under a cost change. '
                     'A candidate that merely adds a detour to another route does not compare meaningful alternatives.')


_HEADINGS = {'north': (0, 1), 'east': (1, 0), 'south': (0, -1), 'west': (-1, 0)}
_ACTIONS = ('forward', 'right', 'turn around', 'left')


def _cell(value):
    return isinstance(value, list) and len(value) == 2 and all(type(x) is int for x in value)


def local_action_options(values):
    """Resolve the two equivalent encodings of a single unit-grid action."""
    options = _options(values, 'actions')
    commands = {}
    for key, action in options.items():
        if isinstance(action, dict):
            if set(action) == {'turn'} and action['turn'] in ('left', 'right', 'around'):
                action = 'turn around' if action['turn'] == 'around' else action['turn']
            elif len(action) == 1:
                field, value = next(iter(action.items()))
                if field in ('forward', 'forward_cells') and type(value) is int and value == 1:
                    action = 'forward'
                elif field == 'turn_deg' and type(value) is int:
                    action = {90: 'left', -90: 'right', 180: 'turn around', -180: 'turn around'}.get(value)
        if action not in _ACTIONS:
            raise ValueError('Use one unit step forward, turn right, turn around or turn left per option. '
                             'For structured actions use {forward: 1}, {turn: left/right/around}, '
                             'or {turn_deg: 90/-90/180} with positive turn counterclockwise.')
        commands[key] = action
    if len(set(commands.values())) != len(commands):
        raise ValueError('Each public option must represent a distinct unit-grid action')
    return commands


def local_instruction(parameters):
    """Translate the first step of an explicit path into a relative turn."""
    position = parameters['position']
    route = parameters['route']
    heading = parameters['heading']
    if type(heading) is int and heading % 90 == 0:
        heading = ('east', 'north', 'west', 'south')[(heading % 360) // 90]
    if not isinstance(heading, str) or heading not in _HEADINGS:
        raise ValueError('Heading must be cardinal or a multiple of 90 degrees counterclockwise from east')
    if (not _cell(position) or not isinstance(route, list) or len(route) < 2
            or not all(_cell(point) for point in route) or route[0] != position):
        raise ValueError('The route must begin at the current [x, y] cell and include a successor')
    directions = tuple(_HEADINGS.values())
    for (x, y), (u, v) in zip(route, route[1:]):
        if (u - x, v - y) not in directions:
            raise ValueError('The route must consist of cardinal unit steps')
    step = (route[1][0] - position[0], route[1][1] - position[1])
    instruction = _ACTIONS[(directions.index(step) - directions.index(_HEADINGS[heading])) % 4]
    options = local_action_options(parameters['actions'])
    if instruction not in options.values():
        raise ValueError('The required movement instruction is missing')
    return {'choice_id': next(key for key, value in options.items() if value == instruction)}


def heading_trials(parameters):
    for heading in _HEADINGS:
        if heading != parameters['heading']:
            yield 'heading', heading
    # Retrace the final edge while preserving the first step.
    route = parameters['route']
    yield 'route', [*route, route[-2]]


def weighted_route_context(parameters):
    """Publish the same traversability and costs consumed by the solver."""
    import json

    from capabilities.dataset_authoring.route_graph import _graph_route_data

    graph = parameters['map']
    nodes, edges, start, goal = _graph_route_data(graph, parameters['start'], parameters['goal'])
    _edge_costs(graph, parameters['costs'])
    costs = {(a, b): cost for a, b, cost in parameters['costs']}
    facts = {'start': start, 'goal': goal, 'nodes': sorted(nodes),
             'moves': [[a, b, costs.get((a, b), costs.get((b, a)))] for a, b in sorted(edges)]}
    return ('Public route data (each move is [from, to, cost]; only listed directions are traversable): '
            + json.dumps(facts, ensure_ascii=False))


def route_presentation(template_id, parameters):
    """Keep path boundaries explicit in projected questions."""
    from capabilities.dataset_authoring.route_graph import _graph_routes

    if template_id == 'C53-T01':
        from capabilities.dataset_authoring.route_graph import _graph_route_data, _graph_routes, labeled_values

        graph, start, goal = parameters['map'], parameters['start'], parameters['goal']
        stem = f'Which listed route can be followed from {start} to {goal}?'
        routes = dict(labeled_values(_graph_routes(parameters['routes']), 'Routes'))
        paths = {key: route['waypoint_nodes'] if isinstance(route, dict) else route for key, route in routes.items()}
        labels = [f"{key}: {' → '.join(map(str, path))}" for key, path in paths.items()]
        if isinstance(graph, dict):
            _, edges, start, goal = _graph_route_data(graph, start, goal)
            stem = f'Which listed route can be followed from {start} to {goal}?'
            context = ['Allowed steps (from → to): ' + '; '.join(f'{a} → {b}' for a, b in sorted(edges)) + '.']
            conditions = ['Start and end at the stated nodes. Every consecutive step must appear in the allowed steps.']
        else:
            context = ['The grid, row by row:\n' + '\n'.join(' '.join(map(str, row)) for row in graph)]
            conditions = ['Use zero-based [row, column] coordinates. Move one cell up, down, left or right. '
                          'Use only cells marked 0, starting and ending at the stated coordinates.']
    elif template_id == 'C53-T02':
        options = _options(_graph_routes(parameters['routes']), 'routes')
        paths = {key: value['waypoint_nodes'] if isinstance(value, dict) else value
                 for key, value in options.items()}
        stem = (f"From {parameters['start']} to {parameters['goal']}, which listed traversable route "
                "has the smallest total edge cost?")
        context = [weighted_route_context(parameters)]
        conditions = ['Sum costs for every traversal. Undirected edges cost the same in both directions.']
        labels = [f"{key}: {' → '.join(path)}" for key, path in paths.items()]
    else:
        options = local_action_options(parameters['actions'])
        stem = (f"At {parameters['position']} facing {parameters['heading']}, which relative movement "
                f"begins the route {parameters['route']}?")
        context = ['Coordinates are [x, y], with east along +X and north along +Y. '
                   'Numeric headings use degrees counterclockwise from east.']
        conditions = ['Use the first unit step from the current cell. Left and right are relative to heading.']
        labels = [f'{key}: {value}' for key, value in options.items()]
    return {'stem': stem, 'context': context, 'conditions': conditions,
            'response': 'Return one option ID.', 'options': labels}
