"""Finite assembly, cube nets and exact rotation or projection predicates."""
from itertools import combinations
import json

from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _minimum, _number, _xyz
from capabilities.dataset_authoring.stock_finite_rules import fields


def _cells(values, dimensions):
    if (not isinstance(values, list) or not values or
            any(not isinstance(row, list) or len(row) != dimensions or any(type(x) is not int for x in row)
                for row in values)):
        raise ValueError(f'Use nonempty {dimensions}-dimensional integer cell coordinates')
    cells = {tuple(row) for row in values}
    if len(cells) != len(values):
        raise ValueError('Repeated occupied cell')
    return cells


def _placements(piece, target, turns):
    rotated = piece
    for angle in range(0, 360, 90):
        if angle in turns:
            x, y = min(rotated)
            for u, v in sorted(target):
                offset = (u - x, v - y)
                occupied = frozenset((a + offset[0], b + offset[1]) for a, b in rotated)
                if occupied <= target:
                    yield occupied, (angle, offset)
        rotated = {(-b, a) for a, b in rotated}


def assembly_witnesses(p):
    spec = fields(p['target'], 'cells rotations')
    target = _cells(spec['cells'], 2)
    turns = spec['rotations']
    if (not isinstance(turns, list) or not turns
            or any(type(x) is not int or x not in (0, 90, 180, 270) for x in turns)):
        raise ValueError('Declare the allowed square-grid rotations')
    solutions = {}
    for key, pair in _choices(p['pairs']).items():
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError('Each option must have two pieces')
        a, b = (_cells(piece, 2) for piece in pair)
        if len(a) + len(b) != len(target):
            continue
        second = dict(_placements(b, target, turns))
        for occupied, pose in _placements(a, target, turns):
            complement = frozenset(target - occupied)
            if complement in second:
                solutions[key] = (pose, second[complement])
                break
    return solutions


def assembly(p):
    return _minimum(dict.fromkeys(assembly_witnesses(p), 0), p['pairs'])


def _neg(axis):
    return tuple(-x for x in axis)


def _orientations(net):
    faces = _choices(net)
    if len(faces) != 6:
        raise ValueError('A cube requires six faces')
    _cells(list(faces.values()), 2)
    labels = {tuple(cell): key for key, cell in faces.items()}
    start = min(labels)
    poses = {start: ((1, 0, 0), (0, 1, 0), (0, 0, 1))}
    todo = [start]
    while todo:
        x, y = todo.pop()
        r, u, n = poses[x, y]
        adjacent = {(x+1, y): (_neg(n), u, r), (x-1, y): (n, u, _neg(r)),
                    (x, y+1): (r, _neg(n), u), (x, y-1): (r, n, _neg(u))}
        for cell, pose in adjacent.items():
            if cell not in labels:
                continue
            if cell in poses:
                if poses[cell] != pose:
                    raise ValueError('Inconsistent fold cycle')
            else:
                poses[cell] = pose
                todo.append(cell)
    if len({pose[2] for pose in poses.values()}) != 6:
        raise ValueError('Net does not close to six distinct cube faces')
    return {labels[cell]: pose for cell, pose in poses.items()}


def opposite(p):
    if p['solid'] != 'cube':
        raise ValueError('Use a cube')
    poses = _orientations(p['net'])
    if not isinstance(p['face'], str) or p['face'] not in poses:
        raise ValueError('Select a declared face')
    normal = _neg(poses[p['face']][2])
    return {'choice_id': next(key for key, pose in poses.items() if pose[2] == normal)}


def edge_endpoints(net):
    # Doubled cube coordinates keep all endpoints integral. Exclude hinges.
    edges = {}
    poses = _orientations(net)
    positions = set(map(tuple, net.values()))
    for face, (r, u, n) in poses.items():
        x, y = net[face]
        for mark, neighbor, outward, along in (
                ('E', (x+1, y), r, u), ('W', (x-1, y), _neg(r), u),
                ('N', (x, y+1), u, r), ('S', (x, y-1), _neg(u), r)):
            if neighbor not in positions:
                edges[f'{face}.{mark}'] = frozenset(
                    tuple(a + b + sign*c for a, b, c in zip(n, outward, along)) for sign in (-1, 1))
    return edges


def coinciding_edge(p):
    edges = edge_endpoints(p['net'])
    edge = p['edge']
    if not isinstance(edge, str) or edge not in edges:
        raise ValueError('Select a marked exterior edge, such as face.E')
    matches = [key for key, endpoints in edges.items() if key != edge and endpoints == edges[edge]]
    if len(matches) != 1:
        raise ValueError('A single edge mate is required')
    return {'choice_id': matches[0]}


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _det(a, b, c):
    return sum(a[i]*(b[(i+1)%3]*c[(i+2)%3] - b[(i+2)%3]*c[(i+1)%3]) for i in range(3))


def rigid_rotation(p):
    reference = _choices(p['reference'])
    labels = sorted(reference)
    xyz = [_xyz(reference[key]) for key in labels]
    basis = next((idx for idx in combinations(range(len(labels)), 3) if _det(*(xyz[i] for i in idx))), None)
    if basis is None:
        raise ValueError('Need three linearly independent marked offsets from the fixed center')
    volume = _det(*(xyz[i] for i in basis))
    accepted = {}
    for key, candidate in _choices(p['options']).items():
        if not isinstance(candidate, dict) or candidate.keys() != reference.keys():
            raise ValueError('Each candidate must supply exactly the same markers')
        rotated = [_xyz(candidate[label]) for label in labels]
        # Matching all inner products ensures isometry. The signed triple product excludes mirrors.
        if (_det(*(rotated[i] for i in basis)) == volume and
                all(_dot(x, xyz[i]) == _dot(y, rotated[i]) for x, y in zip(xyz, rotated) for i in basis)):
            accepted[key] = 0
    return _minimum(accepted, p['options'])


def projected_mask(p):
    camera = fields(p['camera_spec'], 'projection right up depth')
    if camera['projection'] != 'orthographic':
        raise ValueError('Voxel silhouette uses orthographic projection')
    axes = [camera[key] for key in ('right', 'up', 'depth')]
    if any(x not in ('x', 'y', 'z', '-x', '-y', '-z') for x in axes) or len({x[-1] for x in axes}) != 3:
        raise ValueError('Select distinct signed grid axes')
    depth_buffer = {}
    for voxel in _cells(p['object'], 3):
        u, v, depth = [voxel['xyz'.index(axis[-1])] * (-1 if axis.startswith('-') else 1) for axis in axes]
        depth_buffer[u, v] = min(depth_buffer.get((u, v), depth), depth)
    matches = {key: 0 for key, mask in _choices(p['options']).items() if _cells(mask, 2) == depth_buffer.keys()}
    return _minimum(matches, p['options'])


def best_rotation(p):
    obj = fields(p['object'], 'yaw_deg symmetry_period_deg')
    period = _number(obj['symmetry_period_deg'])
    if period <= 0 or 360 % period:
        raise ValueError('Symmetry period must divide 360 degrees')
    delta = _number(p['orientation']) - _number(obj['yaw_deg'])
    costs = {}
    for key, turn in _choices(p['rotations']).items():
        error = (delta - _number(turn)) % period
        costs[key] = min(error, period - error)
    return _minimum(costs, p['rotations'])


def _swap(p):
    key = next(field for field in ('pairs', 'options', 'rotations') if field in p)
    options = p[key]
    names = list(options)
    for a, b in zip(names, names[1:]):
        yield key, {**options, a: options[b], b: options[a]}


def _net_trials(p):
    yield 'net', {key: [x+1, y] for key, (x, y) in p['net'].items()}
    if 'face' in p:
        for key in p['net']:
            yield 'face', key
    else:
        for key in edge_endpoints(p['net']):
            yield 'edge', key


PROGRAMS = {'C36-T02': assembly, 'C37-T02': opposite, 'C37-T03': coinciding_edge,
            'C39-T02': rigid_rotation, 'C40-T02': projected_mask, 'C50-T02': best_rotation}
TRIALS = {tid: _net_trials if tid.startswith('C37-') else _swap for tid in PROGRAMS}


def presentation(tid, p):
    stem = {
        'C36-T02': 'Which pairs cover the target exactly without overlap, using the permitted rotations and grid translations?',
        'C37-T02': 'Which face is opposite the selected face after folding the unit-square net into a cube?',
        'C37-T03': 'Which exterior edge meets the selected edge when folded into a cube? Use face.N/E/S/W with +Y north.',
        'C39-T02': 'Which labeled XYZ offsets match the reference under proper 3D rotation about the origin?',
        'C40-T02': 'Which occupied pixel sets match the orthographic silhouette of the listed unit voxel centers?',
        'C50-T02': 'Which signed yaw rotations in degrees minimize angular error modulo the specified symmetry period?',
    }[tid]
    if tid == 'C37-T02':
        options = [key for key in p['net'] if key != p['face']]
    elif tid == 'C37-T03':
        options = [key for key in edge_endpoints(p['net']) if key != p['edge']]
    else:
        options = list(next(p[k] for k in ('pairs', 'options', 'rotations') if k in p))
    return {'stem': stem, 'options': options, 'context': [json.dumps(p, ensure_ascii=False)],
            'conditions': ['Use the declared coordinates and labels.'], 'response': 'Return all correct IDs.'}
