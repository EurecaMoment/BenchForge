"""Shared public candidate IDs and graph traversability rules."""

from collections import deque
import math


def labeled_values(options, field):
    if isinstance(options, dict):
        return options.items()
    if isinstance(options, list) and options and all(
            isinstance(row, dict) and set(row) == {'id', 'value'}
            and isinstance(row['id'], str) and row['id'].strip() for row in options):
        values = {row['id']: row['value'] for row in options}
        if len(values) == len(options):
            return values.items()
    raise ValueError(f'{field} requires a mapping from unique public IDs to values or explicit id/value pairs')


def unique_choice(options, accepts):
    matching = [identifier for identifier, value in labeled_values(options, 'Options') if accepts(value)]
    if len(matching) != 1:
        fix = ('Add one valid option consistent with the public constraints.' if not matching else
               'Replace the extra valid options with distinct infeasible distractors.')
        raise ValueError(f'The frozen conditions must determine exactly one option. '
                         f'{len(matching)} options match. {fix} Replay all options against the same inputs.')
    return {'choice_id': matching[0]}


def _graph_route_positions(graph):
    if 'obstacles' not in graph and 'room_bounds_xy' not in graph:
        return None
    nodes = graph['nodes']
    if not isinstance(nodes, dict) or any(not isinstance(value, dict) for value in nodes.values()):
        raise ValueError('Geometric graph nodes must include position_m [x, y] coordinates')
    positions = {node: value.get('position_m') for node, value in nodes.items()}

    def finite_vector(value, length):
        return (isinstance(value, (list, tuple)) and len(value) == length
                and all(type(component) in (int, float) and math.isfinite(component) for component in value))

    if not all(finite_vector(point, 2) for point in positions.values()):
        raise ValueError('Geometric graph nodes must include finite position_m [x, y] coordinates')
    bounds = None
    if 'room_bounds_xy' in graph:
        room = graph['room_bounds_xy']
        values = [room.get(key) for key in ('x_min', 'y_min', 'x_max', 'y_max')] if isinstance(room, dict) else None
        if not finite_vector(values, 4) or any(a >= b for a, b in zip(values[:2], values[2:])):
            raise ValueError('Room bounds must give finite ordered x_min, y_min, x_max and y_max values')
        bounds = (values[:2], values[2:])
    raw_obstacles = graph.get('obstacles', [])
    if not isinstance(raw_obstacles, list):
        raise ValueError('Graph obstacles must list axis-aligned boxes')
    obstacles = []
    for obstacle in raw_obstacles:
        values = obstacle.get('aabb_xy') if isinstance(obstacle, dict) else obstacle
        if not finite_vector(values, 4) or any(a >= b for a, b in zip(values[:2], values[2:])):
            raise ValueError('Each graph obstacle needs ordered aabb_xy [x_min, y_min, x_max, y_max]')
        obstacles.append((values[:2], values[2:]))
    traversable_nodes = {node for node, point in positions.items()
                         if (bounds is None or all(a <= x <= b for a, x, b in zip(bounds[0], point, bounds[1])))
                         and not any(segment_intersects(point, point, bounds) for bounds in obstacles)}
    return positions, obstacles, traversable_nodes


def _graph_route_data(graph, start, goal):
    nodes = graph.get('nodes')
    if not isinstance(nodes, (dict, list)) or not nodes or not all(
            isinstance(node, str) and node.strip() for node in nodes):
        raise ValueError('parameters.map.nodes must name the public traversability graph nodes. '
                         'Supply a nonempty list of string IDs or an object keyed by those IDs. '
                         'Use those same IDs for start, goal and the endpoints of each edge.')
    nodes = set(nodes)
    edge_fields = ('edges_directed', 'edges_undirected')
    if not any(field in graph for field in edge_fields):
        raise ValueError('parameters.map must declare edges_directed or edges_undirected')
    edges = set()
    for field in edge_fields:
        pairs = graph.get(field, ())
        if not isinstance(pairs, (list, tuple)) or any(
                not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(not isinstance(node, str) or node not in nodes for node in pair)
                for pair in pairs):
            raise ValueError(f'parameters.map.{field} must contain pairs of declared node IDs')
        edges.update(tuple(pair) for pair in pairs)
        if field == 'edges_undirected':
            edges.update((second, first) for first, second in pairs)
    start = start.get('node') if isinstance(start, dict) else start
    goal = goal.get('node') if isinstance(goal, dict) else goal
    if any(not isinstance(node, str) or node not in nodes for node in (start, goal)):
        raise ValueError('parameters.start and parameters.goal must name declared graph nodes')

    if geometry := _graph_route_positions(graph):
        positions, obstacles, traversable_nodes = geometry
        nodes = traversable_nodes
        edges = {(a, b) for a, b in edges if a in nodes and b in nodes
                 and not any(segment_intersects(positions[a], positions[b], box) for box in obstacles)}

    return nodes, edges, start, goal


def _graph_routes(routes):
    if isinstance(routes, list):
        return [{'id': row['id'], 'value': row['waypoint_nodes']}
                if isinstance(row, dict) and row.keys() == {'id', 'waypoint_nodes'} else row
                for row in routes]
    return routes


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


def legal_path(grid, path, start, goal):
    if not path or tuple(path[0]) != tuple(start) or tuple(path[-1]) != tuple(goal):
        return False
    return (all(len(point) == 2 and all(type(value) is int for value in point)
                and 0 <= point[0] < len(grid) and 0 <= point[1] < len(grid[point[0]])
                and grid[point[0]][point[1]] == 0 for point in path)
            and all(sum(abs(x - y) for x, y in zip(a, b)) == 1 for a, b in zip(path, path[1:])))


def _grid_cell(point):
    return (isinstance(point, (list, tuple)) and len(point) == 2
            and all(type(value) is int for value in point))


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
