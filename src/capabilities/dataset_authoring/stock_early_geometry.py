"""Public metric floor plans, straight tools and frontoparallel calibration."""
from fractions import Fraction
import math

from capabilities.dataset_authoring.route_graph import labeled_values, segment_intersects


def _scalar(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Use finite metric measurements')
    return Fraction(str(value))


def _point(value, dimensions):
    if not isinstance(value, (list, tuple)) or len(value) != dimensions:
        raise ValueError(f'Expected {dimensions} coordinates')
    return tuple(map(_scalar, value))


def _cross(a, b, c):
    return (b[0]-a[0]) * (c[1]-a[1]) - (b[1]-a[1]) * (c[0]-a[0])


def _boundary(parameters):
    plan = parameters['floorplan']
    if not isinstance(plan, dict) or set(plan) != {'rooms_m'} or not isinstance(plan['rooms_m'], dict):
        raise ValueError('floorplan.rooms_m must map each room ID to ordered interior vertices in metres')
    vertices = plan['rooms_m'].get(parameters['room'])
    if not isinstance(vertices, list) or len(vertices) < 3:
        raise ValueError('Select a room with at least three vertices')
    points = [_point(vertex, 2) for vertex in vertices]
    if len(set(points)) < len(points):
        raise ValueError('Supply each vertex once, without a repeated closing point')
    edges = list(zip(points, points[1:] + points[:1]))
    for i, (a, b) in enumerate(edges):
        previous = points[i-1]
        if _cross(previous, a, b) == 0 and sum((u-v)*(w-v) for u, v, w in zip(previous, a, b)) > 0:
            raise ValueError('Adjacent room edges overlap')
        for c, d in edges[i+2:]:
            if a == d:
                continue
            if any(max(u, v) < min(w, z) or max(w, z) < min(u, v) for u, v, w, z in zip(a, b, c, d)):
                continue
            if _cross(a, b, c)*_cross(a, b, d) <= 0 and _cross(c, d, a)*_cross(c, d, b) <= 0:
                raise ValueError('Room boundary must be a simple polygon')
    return edges


def room_area(parameters):
    edges = _boundary(parameters)
    area = abs(sum(x*v-y*u for (x, y), (u, v) in edges)) / 2
    return {'value': float(area), 'unit': 'm²'}


def net_room_area(parameters):
    edges = _boundary(parameters)
    if any(x != u and y != v for (x, y), (u, v) in edges):
        raise ValueError('Net area requires an orthogonal room')
    excluded = parameters['excluded']
    if not isinstance(excluded, list) or not excluded:
        raise ValueError('Specify rectangular exclusions in metres')
    boxes = [_point(box, 4) for box in excluded]
    if any(x >= u or y >= v for x, y, u, v in boxes):
        raise ValueError('Expected [xmin, ymin, xmax, ymax] for each exclusion')
    # Inside an open vertical slab, all room and exclusion intervals are constant.
    xs = sorted({a[0] for a, _ in edges} | {x for box in boxes for x in box[::2]})
    area = 0
    for left, right in zip(xs, xs[1:]):
        x = (left + right) / 2
        ys = sorted(y for (a, y), (b, _) in edges if min(a, b) < x < max(a, b))
        removed = sorted((y, v) for a, y, b, v in boxes if a < x < b)
        for low, high in zip(ys[::2], ys[1::2]):
            cursor = low
            for start, end in removed:
                if start >= high:
                    break
                area += (right - left) * max(0, start - cursor)
                cursor = max(cursor, end)
            area += (right - left) * max(0, high - cursor)
    return {'value': float(area), 'unit': 'm²'}


def room_trials(parameters):
    for room in parameters['floorplan']['rooms_m']:
        yield 'room', room
    plan = parameters['floorplan']['rooms_m']
    yield 'floorplan', {'rooms_m': {key: list(reversed(vertices)) for key, vertices in plan.items()}}


def exclusion_trials(parameters):
    boxes = parameters['excluded']
    if len(boxes) > 1:
        yield 'excluded', list(reversed(boxes))
        for index in range(len(boxes)):
            yield 'excluded', boxes[:index] + boxes[index+1:]
    x, y, u, v = boxes[0]
    middle = (x+u) / 2
    yield 'excluded', [[x, y, middle, v], [middle, y, u, v], *boxes[1:]]
    yield 'excluded', [[x, y, middle, v], *boxes[1:]]


def straight_reach(parameters):
    scene = parameters['scene']
    if not isinstance(scene, dict) or set(scene) != {'obstacles_m'} or not isinstance(scene['obstacles_m'], list):
        raise ValueError('Specify all closed AABB obstacles in scene.obstacles_m, or an empty list')
    first, last = (_point(parameters[key], 3) for key in ('base', 'target'))
    reach = _scalar(parameters['reach'])
    if not Fraction(1, 5) <= reach <= 2:
        raise ValueError('Tool reach must be between 0.2 and 2 metres')
    clear = True
    for box in scene['obstacles_m']:
        if not isinstance(box, list) or len(box) != 2:
            raise ValueError('Specify each obstacle as [lower_xyz, upper_xyz]')
        bounds = [_point(point, 3) for point in box]
        if any(a >= b for a, b in zip(*bounds)):
            raise ValueError('Obstacle extent must be positive')
        if segment_intersects(first, last, bounds):
            clear = False
    return {'value': clear and sum((a-b)**2 for a, b in zip(first, last)) <= reach**2}


def reach_trials(parameters):
    for reach in (.2, .5, 1, 1.5, 2):
        yield 'reach', reach


def calibrated_fov(parameters):
    view = parameters['calibration_view']
    fields = {'model', 'height_px', 'span_px', 'span_m', 'depth_m'}
    if not isinstance(view, dict) or set(view) != fields or view['model'] != 'centered_undistorted_frontoparallel':
        raise ValueError('Use a centered undistorted pinhole view of a frontoparallel vertical segment')
    height, pixels, span, depth = (_scalar(view[key]) for key in ('height_px', 'span_px', 'span_m', 'depth_m'))
    if height.denominator != 1 or not 0 < pixels <= height or min(span, depth) <= 0:
        raise ValueError('Specify an integral image height and a positive, fully observed calibration span and depth')
    fy = pixels * depth / span
    degrees = math.degrees(2 * math.atan(float(height / (2 * fy))))
    options = dict(labeled_values(parameters['options'], 'options'))
    if len(options) != 4 or any(not isinstance(key, str) or not key.strip() for key in options):
        raise ValueError('Supply four labeled angles in degrees')
    angles = [_scalar(angle) for angle in options.values()]
    if len(set(angles)) != 4 or any(not 0 < angle < 180 for angle in angles):
        raise ValueError('Use four distinct physical fields of view')
    matches = [key for key, angle in options.items() if math.isclose(angle, degrees, rel_tol=0, abs_tol=1e-7)]
    if len(matches) != 1:
        raise ValueError('Exactly one candidate must match the recovered field of view')
    return {'choice_id': matches[0]}


def fov_trials(parameters):
    options = dict(labeled_values(parameters['options'], 'options'))
    view = parameters['calibration_view']
    for candidate in options.values():
        fy = view['height_px'] / (2 * math.tan(math.radians(candidate) / 2))
        depth = fy * view['span_m'] / view['span_px']
        yield 'calibration_view', {**view, 'depth_m': depth}
    yield 'calibration_view', {**view, 'span_m': view['span_m'] * 2, 'depth_m': view['depth_m'] * 2}


def reach_public_context(parameters):
    """Describe the exact measurement inputs shared by authored and control items."""
    return [
        f"World coordinates in metres [X, Y, Z]: tool origin {parameters['base']}; "
        f"contact point {parameters['target']}; maximum reach {parameters['reach']} m.",
        f"Closed obstacle boxes [lower XYZ, upper XYZ] in metres: {parameters['scene']['obstacles_m']}.",
    ]


def geometry_presentation(tid, p):
    if tid == 'C18-T02':
        view = p['calibration_view']
        options = dict(labeled_values(p['options'], 'options'))
        return {'stem': 'Which vertical field of view is consistent with this calibration?',
                'context': [f"Image height {view['height_px']} px. A vertical segment of length {view['span_m']} m "
                            f"at optical depth {view['depth_m']} m spans {view['span_px']} px."],
                'conditions': ['Use a centered undistorted pinhole camera and a frontoparallel segment.'],
                'options': [f'{key}: {angle} degrees' for key, angle in options.items()],
                'response': 'Return one option ID.'}
    if tid == 'C10-T03':
        return {'stem': 'Can the straight tool reach the contact point?',
                'context': reach_public_context(p),
                'conditions': ['Use a zero-width segment. Any obstacle contact blocks extension.'],
                'options': [], 'response': 'Return true or false.'}
    room = p['room']
    conditions = ['Use the ordered interior boundary in metres.']
    if tid == 'C08-T03':
        conditions.append(f"Subtract the union of these [xmin, ymin, xmax, ymax] rectangles inside the room: {p['excluded']}.")
    return {'stem': f'What floor area remains in room {room}?',
            'context': [f"Room {key}: {points}" for key, points in p['floorplan']['rooms_m'].items()],
            'conditions': conditions, 'options': [], 'response': 'Return the area in square metres.'}
