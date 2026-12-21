"""Oriented native bounds and continuous bounds for pose-changing trajectories."""
from itertools import product
import math

from capabilities.scene_authoring.geometry.parts import rotation_matrix


IDENTITY = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))


def _dot(a, b):
    return math.fsum(x * y for x, y in zip(a, b))


def _sub(a, b):
    return [x - y for x, y in zip(a, b)]


def _cross(a, b):
    return (a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0])


def _rotate(matrix, vector):
    return [_dot(row, vector) for row in matrix]


def native_geometry(box, origin, rotation):
    """Retain the frozen box in the object's initial rotation frame."""
    axes = box.get('axes', IDENTITY)
    numbers = [*box.get('center', []), *box.get('half_extents', [])]
    if (len(box.get('center', [])) != 3 or len(box.get('half_extents', [])) != 3
            or any(type(n) not in (int, float) or not math.isfinite(n) for n in numbers)
            or any(n < 0 for n in box['half_extents'])
            or len(axes) != 3 or any(len(axis) != 3 for axis in axes)
            or any(type(n) not in (int, float) or not math.isfinite(n) for axis in axes for n in axis)
            or any(abs(_dot(a, b) - (i == j)) > 1e-6 for i, a in enumerate(axes) for j, b in enumerate(axes))):
        raise ValueError('Frozen oriented native clearance bounds are invalid')
    inverse = tuple(zip(*rotation))
    offset = _rotate(inverse, _sub(box['center'], origin))
    local_axes = [_rotate(inverse, axis) for axis in axes]
    return dict(local_offset=offset, local_axes=local_axes, half_extents=box['half_extents'],
                initial_rotation=rotation, sweep_radius=math.sqrt(_dot(offset, offset))
                + math.sqrt(_dot(box['half_extents'], box['half_extents'])))


def rotation_angles(matrix):
    """Inverse of the production rotateXYZ convention, including pitch singularities."""
    pitch = math.asin(max(-1., min(1., -matrix[2][0])))
    if abs(math.cos(pitch)) > 1e-8:
        roll, yaw = math.atan2(matrix[2][1], matrix[2][2]), math.atan2(matrix[1][0], matrix[0][0])
    else:
        roll, yaw = math.atan2(-matrix[1][2], matrix[1][1]), 0.
    return [math.degrees(value) for value in (roll, pitch, yaw)]


def pose_box(geometry, pose):
    rotation = rotation_matrix(pose['rotation_deg'])
    offset = _rotate(rotation, geometry['local_offset'])
    return {'center': [a + b for a, b in zip(pose['translation'], offset)],
            'axes': [_rotate(rotation, axis) for axis in geometry['local_axes']],
            'half_extents': geometry['half_extents']}


def _vertices(box):
    axes = box.get('axes', IDENTITY)
    return [[box['center'][i] + sum(sign * extent * axis[i]
             for sign, extent, axis in zip(signs, box['half_extents'], axes)) for i in range(3)]
            for signs in product((-1., 1.), repeat=3)]


def _point_box_squared(point, box):
    offset = _sub(point, box['center'])
    return sum(max(abs(_dot(offset, axis)) - extent, 0.)**2
               for axis, extent in zip(box.get('axes', IDENTITY), box['half_extents']))


def _edge_distance_squared(a, b, c, d):
    u, v, w = _sub(b, a), _sub(d, c), _sub(a, c)
    uu, uv, vv, uw, vw = _dot(u, u), _dot(u, v), _dot(v, v), _dot(u, w), _dot(v, w)
    if uu <= 1e-30:
        t = max(0., min(1., vw / vv)) if vv > 1e-30 else 0.
        delta = [x - t*y for x, y in zip(w, v)]
        return _dot(delta, delta)
    if vv <= 1e-30:
        s = max(0., min(1., -uw / uu))
        delta = [x + s*y for x, y in zip(w, u)]
        return _dot(delta, delta)
    denominator = uu * vv - uv * uv
    s = max(0., min(1., (uv * vw - vv * uw) / denominator)) if denominator > 1e-30 else 0.
    t = (uv * s + vw) / vv
    if t < 0.:
        t, s = 0., max(0., min(1., -uw / uu))
    elif t > 1.:
        t, s = 1., max(0., min(1., (uv - uw) / uu))
    delta = [x + s*y - t*z for x, y, z in zip(w, u, v)]
    return _dot(delta, delta)


def box_gap(left, right, *, sufficient_gap=math.inf):
    """Signed overlap or Euclidean distance between two oriented boxes."""
    la, ra = left.get('axes', IDENTITY), right.get('axes', IDENTITY)
    offset = _sub(right['center'], left['center'])
    separation = -math.inf
    for axis in (*la, *ra, *(_cross(a, b) for a in la for b in ra)):
        length = math.sqrt(_dot(axis, axis))
        if length < 1e-12:
            continue
        radius = sum(extent * abs(_dot(axis, basis))
                     for box in (left, right)
                     for extent, basis in zip(box['half_extents'], box.get('axes', IDENTITY)))
        separation = max(separation, (abs(_dot(axis, offset)) - radius) / length)
    if separation <= 0. or separation > sufficient_gap:
        return separation
    lv, rv = _vertices(left), _vertices(right)
    nearest = min([_point_box_squared(v, right) for v in lv]
                  + [_point_box_squared(v, left) for v in rv])
    edges = [(i, i ^ bit) for i in range(8) for bit in (1, 2, 4) if not i & bit]
    for a, b in edges:
        for c, d in edges:
            nearest = min(nearest, _edge_distance_squared(lv[a], lv[b], rv[c], rv[d]))
    return math.sqrt(nearest)



def swept_bounds(geometry, start, end):
    vertices = _vertices(pose_box(geometry, start)) + _vertices(pose_box(geometry, end))
    angular = geometry['sweep_radius'] * sum(abs(math.radians(b-a))
        for a,b in zip(start['rotation_deg'], end['rotation_deg'])) / 2
    return ([min(vertex[i] for vertex in vertices) - angular for i in range(3)],
            [max(vertex[i] for vertex in vertices) + angular for i in range(3)])


def bounds_gap(left, right):
    return math.sqrt(sum(max(a-d, c-b, 0.)**2 for a,b,c,d in zip(*left, *right)))


def _interpolate(start, end, t):
    return {key: [a + (b-a)*t for a, b in zip(start[key], end[key])]
            for key in ('translation', 'rotation_deg')}


def _pose_speed(geometry, start, end):
    return math.dist(start['translation'], end['translation']) + geometry['sweep_radius'] * sum(
        abs(math.radians(b-a)) for a, b in zip(start['rotation_deg'], end['rotation_deg']))



def _pair_speed(left, left_start, left_end, right, right_start, right_end):
    relative_start = _sub(left_start['translation'], right_start['translation'])
    relative_end = _sub(left_end['translation'], right_end['translation'])
    angular = sum(geometry['sweep_radius'] * sum(abs(math.radians(b-a))
                  for a, b in zip(start['rotation_deg'], end['rotation_deg']))
                  for geometry, start, end in ((left, left_start, left_end), (right, right_start, right_end)))
    return math.dist(relative_start, relative_end) + angular


def _continuous_gap(evaluate, speed, margin):
    minimum = math.inf
    for t in (0., 1.):
        gap = evaluate(t, margin)
        minimum = min(minimum, gap)
        if gap <= margin:
            return gap - margin
    pending = [(0., 1.)]
    while pending:
        lo, hi = pending.pop()
        mid = (lo + hi) / 2
        movement = speed * (hi-lo) / 2
        gap = evaluate(mid, margin + movement)
        minimum = min(minimum, gap)
        if gap <= margin:
            return gap - margin
        if gap > margin + movement:
            continue
        if movement <= 1e-8:
            return gap - margin - movement
        pending.extend(((lo, mid), (mid, hi)))
    return minimum - margin


def continuous_pose_gap(geometry, start, end, obstacle, margin):
    """Certify pose-changing box separation with a bound on every corner's motion."""
    def evaluate(t, sufficient):
        return box_gap(pose_box(geometry, _interpolate(start, end, t)),
                       obstacle, sufficient_gap=sufficient)
    return _continuous_gap(evaluate, _pose_speed(geometry, start, end), margin)


def continuous_pair_gap(left_geometry, left_start, left_end, right_geometry, right_start, right_end, margin):
    def evaluate(t, sufficient):
        return box_gap(pose_box(left_geometry, _interpolate(left_start, left_end, t)),
                       pose_box(right_geometry, _interpolate(right_start, right_end, t)),
                       sufficient_gap=sufficient)
    speed = _pair_speed(left_geometry, left_start, left_end, right_geometry, right_start, right_end)
    return _continuous_gap(evaluate, speed, margin)


def continuous_bounds_gap(geometry, start, end, bounds, margin):
    def evaluate(t, sufficient):
        box = pose_box(geometry, _interpolate(start, end, t))
        vertices = _vertices(box)
        return min(min(vertex[i] - bounds[axis][0], bounds[axis][1] - vertex[i])
                   for vertex in vertices for i, axis in enumerate(('x', 'y')))
    return _continuous_gap(evaluate, _pose_speed(geometry, start, end), margin)



def continuous_support_gap(upper, upper_start, upper_end, lower, lower_start, lower_end):
    def evaluate(t, sufficient):
        upper_box = pose_box(upper, _interpolate(upper_start, upper_end, t))
        lower_box = pose_box(lower, _interpolate(lower_start, lower_end, t))
        return min(v[2] for v in _vertices(upper_box)) - max(v[2] for v in _vertices(lower_box))
    speed = _pair_speed(upper, upper_start, upper_end, lower, lower_start, lower_end)
    return _continuous_gap(evaluate, speed, -.002)


def route_poses(plan, initial_poses, body_geometry):
    """Reconstruct full poses once, including inherited rotations and translations."""
    states = {path: {'translation': point, 'rotation_deg': rotation_angles(
        body_geometry[path]['oriented']['initial_rotation']) if path in body_geometry
        and 'oriented' in body_geometry[path] else [0., 0., 0.]}
        for path, point in (initial_poses or {}).items()}
    mounts = {}
    if plan.get('sensor_mount_contract'):
        for track in plan['tracks']:
            camera, body = track['camera_path'], track['body_path']
            if camera not in states or body not in states:
                raise ValueError(f'Embodied clearance needs the frozen camera and carrier poses: {camera}')
            carrier = states[body]
            inverse = tuple(zip(*rotation_matrix(carrier['rotation_deg'])))
            offset = _rotate(inverse, _sub(states[camera]['translation'], carrier['translation']))
            mounts[camera] = (body, offset)
    result = []
    for sample in plan['samples']:
        for change in sample:
            previous = states.get(change['path'], {'rotation_deg': [0., 0., 0.]})
            states[change['path']] = {**previous, **{key: change[key]
                for key in ('translation', 'rotation_deg') if key in change}}
        for camera, (body, offset) in mounts.items():
            carrier = states[body]
            displacement = _rotate(rotation_matrix(carrier['rotation_deg']), offset)
            states[camera] = {**states[camera], 'translation': [
                origin + delta for origin, delta in zip(carrier['translation'], displacement)
            ]}
        result.append(dict(states))
    return result
