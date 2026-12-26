"""Deterministic solvers for the catalog's explicit discrete and analytic rules."""
from collections import deque
from fractions import Fraction
from itertools import groupby, product
import math

from capabilities.dataset_authoring.fixed_programs import positive
from capabilities.dataset_authoring.legacy_answers import canonical_parameter


def unique_choice(options, accepts):
    matching = [identifier for identifier, value in options.items() if accepts(value)]
    if len(matching) != 1:
        raise ValueError('The frozen conditions must determine exactly one option')
    return {'choice_id': matching[0]}


def strict_order(p):
    # The public list is expressed as pairs [smaller, greater] in one axis system.
    edges = {}
    for lower, upper in p['facts']:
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
    first, second = p['query']
    if second in reachable(first):
        return {'label': 'less than'}
    if first in reachable(second):
        return {'label': 'greater than'}
    raise ValueError('The public constraints do not entail the requested order')


def orthographic_minimum(p):
    size = p['grid']
    if len(size) != 3 or any(type(n) is not int or not 1 <= n <= 4 for n in size):
        raise ValueError('The bounded voxel grid must have one to four cells along each axis')
    axes = ((0, 1), (0, 2), (1, 2))
    projections = [set(map(tuple, p['views'][name])) for name in ('xy', 'xz', 'yz')]
    voxels, footprints = [], []
    universe = {(side, *cell) for side, mask in enumerate(projections) for cell in mask}
    for voxel in product(*(range(n) for n in size)):
        exposed = {(side, voxel[a], voxel[b]) for side, (a, b) in enumerate(axes)}
        if exposed <= universe:
            voxels.append(voxel)
            footprints.append(exposed)
    available = {pixel: [i for i, mask in enumerate(footprints) if pixel in mask] for pixel in universe}
    if any(not indices for indices in available.values()):
        raise ValueError('The silhouettes have no common voxel reconstruction')
    visited = {}
    best = len(voxels)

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


def silhouette(p):
    voxel_views = p['views']
    axis = {'x': 0, 'y': 1, 'z': 2}[p['direction']]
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


def legal_path(grid, path, start, goal):
    if not path or tuple(path[0]) != tuple(start) or tuple(path[-1]) != tuple(goal):
        return False
    return (all(len(point) == 2 and all(type(value) is int for value in point)
                and 0 <= point[0] < len(grid) and 0 <= point[1] < len(grid[point[0]])
                and grid[point[0]][point[1]] == 0 for point in path)
            and all(sum(abs(x - y) for x, y in zip(a, b)) == 1 for a, b in zip(path, path[1:])))


def grid_route(p):
    return unique_choice(p['routes'], lambda route: legal_path(p['map'], route, p['start'], p['goal']))


def shortest_grid(p):
    grid, start, goal = p['grid'], tuple(p['start']), tuple(p['goal'])
    if not legal_path(grid, [start], start, start) or not legal_path(grid, [goal], goal, goal):
        raise ValueError('Grid start and end must be traversable')
    queue, parents = deque([start]), {start: None}
    while queue:
        row, col = point = queue.popleft()
        if point == goal:
            path = []
            while point is not None:
                path.append(list(point))
                point = parents[point]
            return {'path': path[::-1], 'cost': len(path) - 1}
        for adjacent in ((row - 1, col), (row, col - 1), (row, col + 1), (row + 1, col)):
            if adjacent not in parents and legal_path(grid, [point, adjacent], point, adjacent):
                parents[adjacent] = point
                queue.append(adjacent)
    return {'path': None}


def apply_rules(state, actions, rules):
    state = set(state)
    for name in actions:
        rule = rules[name]
        if not set(rule.get('require', ())) <= state:
            return None
        state.difference_update(rule.get('remove', ()))
        state.update(rule.get('add', ()))
    return state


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


def history_location(p):
    matches = [frame[p['object']] for frame in p['history'] if frame['time'] == p['time']]
    if len(matches) != 1:
        raise ValueError('History must contain exactly one matching timestamp and object')
    return {'location': matches[0]}


def container_history(p):
    frames = sorted(p['history'], key=lambda frame: frame['time'])
    return {'sequence': [location for location, _ in groupby(
        frame[p['object']] for frame in frames) if location is not None]}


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


def segment_intersects(first, second, bounds):
    # Slab intersection includes contacts. The obstacle is already inflated by
    # the translating object's half-extents and the stated clearance.
    lo, hi = 0.0, 1.0
    for origin, end, lower, upper in zip(first, second, bounds[0], bounds[1]):
        delta = end - origin
        if not delta:
            if not lower <= origin <= upper:
                return False
            continue
        near, far = sorted(((lower - origin) / delta, (upper - origin) / delta))
        lo, hi = max(lo, near), min(hi, far)
        if lo > hi:
            return False
    return True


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
    'C72-T01': history_location,
    'C74-T01': container_history,
    'P004-T01': author_plan,
}
