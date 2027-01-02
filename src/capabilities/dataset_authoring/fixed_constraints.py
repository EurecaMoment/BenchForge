"""Deterministic solvers for the catalog's explicit discrete and analytic rules."""
from collections import deque
from fractions import Fraction
from itertools import product
import math

from capabilities.dataset_authoring.fixed_programs import positive
from capabilities.dataset_authoring.discrete_rules import apply_rules
from capabilities.dataset_authoring.history_sequence import container_history, history_location
from capabilities.dataset_authoring.stock_scene_variants import target_history
from capabilities.dataset_authoring.stock_plan_variants import budget_path, minimum_plan, safe_plan, waypoint_path
from capabilities.dataset_authoring.legacy_answers import canonical_parameter
from capabilities.dataset_authoring.route_graph import (
    _graph_route_data, _graph_routes, _grid_cell, labeled_values, legal_path, segment_intersects, shortest_grid,
    unique_choice,
)


def strict_order(p):
    # The public list is expressed as pairs [smaller, greater] in one axis system.
    facts, query = p['facts'], p['query']
    if (not isinstance(facts, (list, tuple)) or not facts
            or any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in facts)):
        raise ValueError('parameters.facts must be pairs [lower_id, upper_id] in one fixed axis')
    if not isinstance(query, (list, tuple)) or len(query) != 2:
        raise ValueError('parameters.query must be [first_id, second_id]')
    edges = {}
    for lower, upper in facts:
        edges.setdefault(lower, set()).add(upper)
        edges.setdefault(upper, set())

    def reachable(start):
        seen, todo = set(), [start]
        while todo:
            node = todo.pop()
            for other in edges[node] - seen:
                seen.add(other)
                todo.append(other)
        return seen

    if any(node in reachable(node) for node in edges):
        raise ValueError('Order facts contain a cycle')
    first, second = query
    if first not in edges or second not in edges:
        raise ValueError('Both parameters.query IDs must appear in parameters.facts')
    if second in reachable(first):
        return {'label': 'less than'}
    if first in reachable(second):
        return {'label': 'greater than'}
    raise ValueError('The public constraints do not entail the requested order')


def _orthographic_occupancy(p):
    size = p['grid']
    if not isinstance(size, (list, tuple)) or len(size) != 3 or any(type(n) is not int or not 1 <= n <= 4 for n in size):
        raise ValueError('The bounded voxel grid must have one to four cells along each axis')
    axes = ((0, 1), (0, 2), (1, 2))
    projections = [set(map(tuple, p['views'][name])) for name in ('xy', 'xz', 'yz')]
    if any(len(cell) != 2 or any(type(value) is not int for value in cell)
           for mask in projections for cell in mask):
        raise ValueError('Each silhouette uses integer pairs in its declared projection plane')
    footprints = []
    universe = {(side, *cell) for side, mask in enumerate(projections) for cell in mask}
    for voxel in product(*(range(n) for n in size)):
        exposed = {(side, voxel[a], voxel[b]) for side, (a, b) in enumerate(axes)}
        if exposed <= universe:
            footprints.append(exposed)
    available = {pixel: [i for i, mask in enumerate(footprints) if pixel in mask] for pixel in universe}
    if any(not indices for indices in available.values()):
        raise ValueError('The silhouettes have no common voxel reconstruction')
    return universe, footprints, available


def orthographic_maximum(p):
    _, footprints, _ = _orthographic_occupancy(p)
    return {'value': len(footprints)}


def maximum_occupancy_trials(p):
    universe, footprints, _ = _orthographic_occupancy(p)
    yield 'views', {plane: list(reversed(p['views'][plane])) for plane in ('xy', 'xz', 'yz')}
    if footprints:
        # Reproject a smaller feasible solid, rather than independently editing silhouettes.
        reduced = set().union(*footprints[:-1])
        if reduced != universe:
            yield 'views', {plane: [[a, b] for side, a, b in sorted(reduced) if side == index]
                            for index, plane in enumerate(('xy', 'xz', 'yz'))}
        yield 'views', dict.fromkeys(('xy', 'xz', 'yz'), [])


def orthographic_minimum(p):
    universe, footprints, available = _orthographic_occupancy(p)
    visited = {}
    best = len(footprints)

    def search(remaining, used):
        nonlocal best
        if not remaining:
            best = min(best, used)
            return
        if used + (len(remaining) + 2) // 3 >= best or visited.get(remaining, best) <= used:
            return
        visited[remaining] = used
        first = min(remaining, key=lambda pixel: (len(available[pixel]), pixel))
        for i in available[first]:
            search(remaining - footprints[i], used + 1)

    search(frozenset(universe), 0)
    return {'value': best}


def orthographic_range(p):
    minimum = orthographic_minimum(p)['value']
    maximum = orthographic_maximum(p)['value']
    return {'unique': minimum == maximum, 'minimum': minimum, 'maximum': maximum}


def silhouette(p):
    voxel_views = p['views']
    def cells_of_dimension(cells, dimension):
        return (isinstance(cells, (list, tuple)) and bool(cells)
                and all(isinstance(cell, (list, tuple)) and len(cell) == dimension
                        and all(type(value) is int for value in cell) for cell in cells))

    if p['direction'] not in ('x', 'y', 'z') or not cells_of_dimension(voxel_views, 3):
        raise ValueError('Use occupied integer [x,y,z] cells in views and the collapsed axis x, y or z in direction')
    if not all(cells_of_dimension(option, 2) for _, option in labeled_values(p['options'], 'Options')):
        raise ValueError('Map each option ID to a list of projected integer [u,v] cells in remaining axis order')
    axis = ('x', 'y', 'z').index(p['direction'])
    plane = tuple(i for i in range(3) if i != axis)
    # Each public view provides occupied unit cells on a labelled depth slice.
    cells = {(cell[plane[0]], cell[plane[1]]) for cell in voxel_views}
    return unique_choice(p['options'], lambda option: set(map(tuple, option)) == cells)


def same_polygon(a, b, tolerance=1e-8):
    if len(a) != len(b):
        return False
    for ordered in (list(b), list(reversed(b))):
        for index in range(len(ordered)):
            cycle = ordered[index:] + ordered[:index]
            if all(math.dist(point, other) <= tolerance for point, other in zip(a, cycle)):
                return True
    return False


def rotate_polygon(p):
    from capabilities.dataset_authoring.measurement_inputs import check_operands

    check_operands('C39-T01', p, complete=True)
    angle = math.radians(p['angle'])
    c, s = math.cos(angle), math.sin(angle)
    cx, cy = p['center']
    rotated = [(cx + c * (x - cx) - s * (y - cy),
                cy + s * (x - cx) + c * (y - cy)) for x, y in p['shape']]
    return unique_choice(p['options'], lambda option: same_polygon(rotated, option))


def folded_net(cells):
    cells = set(map(tuple, cells))
    if len(cells) != 6:
        return False
    base = min(cells)
    orientations = {base: ((1, 0, 0), (0, 1, 0), (0, 0, 1))}
    todo = deque([base])

    def negative(direction):
        return tuple(-value for value in direction)

    while todo:
        x, y = todo.popleft()
        right, up, normal = orientations[x, y]
        neighbors = {
            (x + 1, y): (negative(normal), up, right),
            (x - 1, y): (normal, up, negative(right)),
            (x, y + 1): (right, negative(normal), up),
            (x, y - 1): (right, normal, negative(up)),
        }
        for point, orientation in neighbors.items():
            if point not in cells:
                continue
            if point not in orientations:
                orientations[point] = orientation
                todo.append(point)
            elif orientations[point] != orientation:
                return False
    return len({orientation[2] for orientation in orientations.values()}) == 6


def cube_net(p):
    return unique_choice(p['nets'], folded_net)


def holes_after_folding(p):
    # Each fold defines an axis, a crease coordinate and the folded side (+1/-1).
    # Work backwards and reconstruct both preimages of the punched layers.
    points = {tuple(map(lambda value: Fraction(str(value)), p['hole']))}
    for fold in reversed(p['folds']):
        index = {'x': 0, 'y': 1}[fold['axis']]
        crease = Fraction(str(fold['crease']))
        side = fold['side']
        if side not in (-1, 1):
            raise ValueError('A fold must specify which side moves')
        if any(side * (point[index] - crease) > 0 for point in points):
            raise ValueError('Punch is on the folded-away side')
        reflected = {point[:index] + (2 * crease - point[index],) + point[index+1:] for point in points}
        points |= reflected
    return unique_choice(p['options'], lambda option: {
        tuple(Fraction(str(value)) for value in point) for point in option
    } == points)


def right_triangle(p):
    facts = p['facts']
    if canonical_parameter(p['unknown']) != 'hypotenuse' or canonical_parameter(facts['shape']) != 'right triangle':
        raise ValueError('Use the two-leg right-triangle measurement conditions')
    a, b = [float(positive(length)) for length in facts['legs']]
    return {'value': math.hypot(a, b), 'unit': facts['unit']}


def gear_direction(p):
    graph = {}
    for first, second in p['mechanism']['meshes']:
        graph.setdefault(first, set()).add(second)
        graph.setdefault(second, set()).add(first)
    direction = {'clockwise': 1, 'counterclockwise': -1}[canonical_parameter(p['direction'])]
    directions = {p['driver']: direction}
    queue = deque(directions)
    while queue:
        gear = queue.popleft()
        for neighbor in sorted(graph.get(gear, ())):
            if neighbor not in directions:
                directions[neighbor] = -directions[gear]
                queue.append(neighbor)
            elif directions[gear] == directions[neighbor]:
                raise ValueError('Meshing constraints prohibit the specified rotation')
    return {'label': 'clockwise' if directions[p['target']] == 1 else 'counterclockwise'}


def _graph_route(graph, routes, start, goal):
    nodes, edges, start, goal = _graph_route_data(graph, start, goal)

    def traversable(route):
        if isinstance(route, dict):
            route = route.get('waypoint_nodes')
        if not isinstance(route, (list, tuple)) or not route or not all(isinstance(node, str) for node in route):
            raise ValueError('Graph routes must be an ordered node list, optionally wrapped in waypoint_nodes')
        return (start in nodes and goal in nodes and route[0] == start and route[-1] == goal
                and all(edge in edges for edge in zip(route, route[1:])))

    return unique_choice(_graph_routes(routes), traversable)


def grid_route(p):
    grid, start, goal = p['map'], p['start'], p['goal']
    if isinstance(grid, dict):
        return _graph_route(grid, p['routes'], start, goal)
    if (not isinstance(grid, (list, tuple)) or not grid
            or any(not isinstance(row, (list, tuple)) or not row for row in grid)):
        raise ValueError('parameters.map must be a grid of rows or an explicit traversability graph')
    if not _grid_cell(start) or not _grid_cell(goal):
        raise ValueError('Grid start and goal must be integer [row, column] pairs')

    def traversable(route):
        if not isinstance(route, (list, tuple)) or not all(_grid_cell(point) for point in route):
            raise ValueError('Grid routes must list integer [row, column] pairs')
        return legal_path(grid, route, start, goal)

    return unique_choice(p['routes'], traversable)


def route_candidate_trials(parameters):
    """Change candidate paths using only already traversable edges or cells."""
    grid = parameters['map']
    start, goal = parameters['start'], parameters['goal']
    routes = _graph_routes(parameters['routes'])
    if isinstance(grid, dict):
        nodes, edges, start, goal = _graph_route_data(grid, start, goal)
        if start not in nodes or goal not in nodes:
            return
        adjacent = {node: [] for node in nodes}
        for a, b in sorted(edges):
            adjacent[a].append(b)
        neighbors = adjacent.get
        def nodes_in(route):
            return tuple(route['waypoint_nodes'] if isinstance(route, dict) else route)
    else:
        start, goal = tuple(start), tuple(goal)
        def neighbors(point):
            row, col = point
            candidates = ((row-1, col), (row+1, col), (row, col-1), (row, col+1))
            return (cell for cell in candidates if legal_path(grid, [cell], cell, cell))
        def nodes_in(route):
            return tuple(map(tuple, route))

    baseline = grid_route(parameters)['choice_id']
    options = dict(labeled_values(routes, 'Routes'))
    original_paths = {nodes_in(route) for route in options.values()}
    path = nodes_in(options[baseline])
    def trial_routes(alternate):
        alternate = list(alternate) if isinstance(grid, dict) else [list(point) for point in alternate]
        for distractor in options:
            if distractor == baseline:
                continue
            modified = {**options, baseline: options[distractor], distractor: alternate}
            if grid_route({**parameters, 'routes': modified})['choice_id'] == distractor:
                yield modified

    for excluded in dict.fromkeys(zip(path, path[1:])):
        todo, previous = deque([start]), {start: None}
        while todo and goal not in previous:
            node = todo.popleft()
            for other in neighbors(node):
                if (node, other) != excluded and other not in previous:
                    previous[other] = node
                    todo.append(other)
        if goal not in previous:
            continue
        alternate = [goal]
        while alternate[-1] != start:
            alternate.append(previous[alternate[-1]])
        alternate.reverse()
        if tuple(alternate) not in original_paths:
            yield from trial_routes(alternate)
            return

    # A corridor may have one simple path and still admit distinct walks.
    # Insert one legal return excursion before the goal.
    for index, node in enumerate(path[:-1]):
        for other in neighbors(node):
            if other != goal and node in neighbors(other):
                alternate = (*path[:index + 1], other, node, *path[index + 1:])
                if alternate not in original_paths:
                    yield from trial_routes(alternate)
                    return


def choose_plan(p):
    target = set(p['goal'])

    def reaches(plan):
        state = apply_rules(p['state'], plan, p['rules'])
        return state is not None and target <= state

    return unique_choice(p['plans'], reaches)


def author_plan(p):
    rules, goal = p['rules'], set(p['goal'])
    start = frozenset(p['state'])
    seen, queue = {start}, deque([(start, [])])
    while queue:
        state, plan = queue.popleft()
        if goal <= state:
            return {'actions': [{'action': name} for name in plan]}
        for name in sorted(rules):
            transition = apply_rules(state, [name], rules)
            if transition is not None and frozenset(transition) not in seen:
                next_state = frozenset(transition)
                seen.add(next_state)
                queue.append((next_state, [*plan, name]))
    raise ValueError('The declared goal is unreachable')


def goal_complete(p):
    return {'value': set(p['goal']) <= set(p['observation'])}


def goal_policy(p):
    if set(p['goal']) <= set(p['state']):
        return {'action': 'STOP', 'completed': True}
    plan = author_plan({**p, 'rules': p['actions']})
    return {'action': plan['actions'][0]['action'], 'completed': False}


def camera_turn(p):
    error = ((p['target'] - p['bearing'] + 180) % 360) - 180
    if error in (0, -180):
        raise ValueError('There is no unique left/right turn')
    return {'label': 'right' if error > 0 else 'left'}


def grid_piece(p):
    target, partial = (set(map(tuple, p[key])) for key in ('target', 'partial'))
    gap = target - partial
    if not gap or not partial < target:
        raise ValueError('Existing cells must form a proper subset of the target')
    transforms = p['transforms']
    if not isinstance(transforms, list) or not transforms or set(transforms) - {0, 90, 180, 270}:
        raise ValueError('Use specified square-grid rotations')
    origin = min(gap)

    def fits(piece):
        rotated = set(map(tuple, piece))
        for turn in range(4):
            if 90 * turn in transforms:
                for x, y in rotated:
                    if {(a + origin[0] - x, b + origin[1] - y) for a, b in rotated} == gap:
                        return True
            rotated = {(-y, x) for x, y in rotated}
        return False

    return unique_choice(p['pieces'], fits)


def rotation_sequence(p):
    sequence = p['sequence']
    if len(sequence) < 3:
        raise ValueError('Need at least three observed grid silhouettes')

    def normalized(shape):
        x0, y0 = min(x for x, _ in shape), min(y for _, y in shape)
        return frozenset((x - x0, y - y0) for x, y in shape)

    def rotated(shape, turns):
        result = shape
        for _ in range(turns):
            result = normalized([(-y, x) for x, y in result])
        return result

    samples = [normalized(shape) for shape in sequence]
    continuations = {rotated(samples[-1], turns) for turns in range(1, 4)
                     if all(rotated(a, turns) == b for a, b in zip(samples, samples[1:]))}
    if len(continuations) != 1:
        raise ValueError('Constant quarter-turn rule must imply one next silhouette')
    expected = continuations.pop()
    return unique_choice(p['options'], lambda shape: normalized(shape) == expected)


def final_state_choice(p):
    state = apply_rules(p['state'], p['actions'], p['rules'])
    if state is None:
        raise ValueError('A proposed move violated a state precondition')
    return unique_choice(p['options'], lambda value: set(value) == state)


def next_stage(p):
    workflow = p['workflow']
    if len(workflow) != len(set(workflow)) or p['stage'] == workflow[-1]:
        raise ValueError('Supply one named stage before the workflow finishes')
    return {'label': workflow[workflow.index(p['stage']) + 1]}


def goal_progress(p):
    state, goal = set(p['state']), set(p['goal'])
    def improves(name):
        observed = apply_rules(state, [name], p['rules'])
        return observed is not None and state & goal < observed & goal
    return unique_choice(p['actions'], improves)


def history_delta(p):
    history = p['history']
    if len(history) < 2:
        raise ValueError('History requires initial and final complete observations')
    first, last = set(history[0]), set(history[-1])
    return {'add': sorted(last - first), 'remove': sorted(first - last)}


def analytic_section(p):
    solid = canonical_parameter(p['solid'])
    shape = canonical_parameter(p['shape'])
    if solid not in ('sphere', 'cube') or shape not in ('circle', 'triangle', 'square', 'rectangle', 'pentagon', 'hexagon'):
        raise ValueError('Use an analytic sphere or cube and a declared section shape')
    # This measure uses the existence of a non-degenerate plane section, not a specified plane.
    return {'value': shape == 'circle' if solid == 'sphere' else shape != 'circle'}


def choose_tool(p):
    goal, constraints = p['goal'], p['constraints']
    if canonical_parameter(goal) != 'pass through an opening':
        raise ValueError('Use a declared rigid tool clearance task')
    opening, reach = constraints['opening_m'], constraints['min_reach_m']
    if opening <= 0 or reach <= 0:
        raise ValueError('Opening and reach limits must be positive')
    return unique_choice(p['objects'], lambda tool: 0 < tool['width_m'] < opening
                         and tool['reach_m'] >= reach)


def swept_route(p):
    constraints = p['constraints']
    size = [float(positive(value)) for value in constraints['object_size_m']]
    clearance = constraints['clearance_m']
    if len(size) != 3 or not math.isfinite(clearance) or clearance < 0:
        raise ValueError('Supply positive cuboid dimensions and a nonnegative clearance')
    expanded = []
    for lower, upper in constraints['obstacles']:
        if len(lower) != 3 or len(upper) != 3 or any(a >= b for a, b in zip(lower, upper)):
            raise ValueError('Obstacles must be positive axis-aligned boxes in the declared frame')
        expanded.append(([value - width / 2 - clearance for value, width in zip(lower, size)],
                         [value + width / 2 + clearance for value, width in zip(upper, size)]))

    def accepts(path):
        return (len(path) >= 2 and path[0] == p['start'] and path[-1] == p['goal']
                and all(len(point) == 3 and all(type(a) in (int, float) and math.isfinite(a) for a in point)
                        for point in path)
                and all(not segment_intersects(first, second, obstacle)
                        for first, second in zip(path, path[1:]) for obstacle in expanded))
    return unique_choice(p['paths'], accepts)


PROGRAMS = {
    'C26-T01': strict_order,
    'C31-T02': choose_tool,
    'C51-T01': swept_route,
    'C34-T02': analytic_section,
    'C36-T01': grid_piece,
    'C42-T01': rotation_sequence,
    'C46-T02': final_state_choice,
    'C49-T03': next_stage,
    'C50-T03': goal_progress,
    'C75-T03': history_delta,
    'C35-T01': orthographic_minimum,
    'C35-T02': orthographic_maximum,
    'C35-T03': orthographic_range,
    'C37-T01': cube_net,
    'C38-T01': holes_after_folding,
    'C39-T01': rotate_polygon,
    'C40-T01': silhouette,
    'C41-T01': right_triangle,
    'C45-T01': gear_direction,
    'C52-T01': choose_plan,
    'C53-T01': grid_route,
    'C54-T01': camera_turn,
    'C58-T01': goal_complete,
    'C59-T01': goal_policy,
    'C71-T01': shortest_grid,
    'C71-T02': waypoint_path,
    'C71-T03': budget_path,
    'P004-T02': safe_plan,
    'P004-T03': minimum_plan,
    'C72-T01': history_location,
    'C74-T01': container_history,
    'C74-T03': target_history,
    'P004-T01': author_plan,
}
