"""Exact public geometry, discrete plans and final-pose decisions."""
from itertools import islice, product
import json
from math import prod

from capabilities.dataset_authoring.discrete_rules import apply_rules
from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _minimum, _number, _xyz


def fields(obj, names):
    if not isinstance(obj, dict) or set(obj) != set(names.split()):
        raise ValueError(f'Declare exactly these fields: {names}')
    return obj


def area(p):
    shapes = fields(p['geometry'], 'include subtract')
    if p['unit'] not in ('cm²', 'm²', 'cm2', 'm2'):
        raise ValueError('Use square centimetres or square metres')
    included, removed = _ids(shapes['include']), _ids(shapes['subtract'])
    bounds = p['dimensions']
    if (not isinstance(bounds, dict) or not included or set(included) & set(removed)
            or set(included + removed) != bounds.keys() or len(bounds) > 64):
        raise ValueError('Declare 1 to 64 rectangles and the role of each')
    rectangles = {}
    for key, row in bounds.items():
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError('Use rectangles [xmin, ymin, xmax, ymax]')
        x, y, u, v = map(_number, row)
        if x >= u or y >= v:
            raise ValueError('Each rectangle needs positive dimensions')
        rectangles[key] = (x, y, u, v)
    # Sweep the unique boundaries. Coverage is constant within each open cell.
    xs = sorted({x for box in rectangles.values() for x in box[::2]})
    ys = sorted({y for box in rectangles.values() for y in box[1::2]})
    total = 0
    added, deleted = set(included), set(removed)
    for x, u in zip(xs, xs[1:]):
        active = {key: box for key, box in rectangles.items() if box[0] <= x < box[2]}
        for y, v in zip(ys, ys[1:]):
            covering = {key for key, box in active.items() if box[1] <= y < box[3]}
            if covering & added and not covering & deleted:
                total += (u - x) * (v - y)
    return {'value': float(total), 'unit': p['unit']}


def box_dimension(p):
    shape = fields(p['solid'], 'kind wall')
    if shape['kind'] not in ('solid_box', 'closed_hollow_box'):
        raise ValueError('Use a solid or closed hollow rectangular box')
    wall = _number(shape['wall'])
    if wall < 0 or (wall == 0) != (shape['kind'] == 'solid_box'):
        raise ValueError('A solid box has zero wall parameter; hollow boxes require positive uniform walls')
    given = fields(p['constraint'], 'volume unit')
    volume = _number(given['volume'])
    if given['unit'] not in ('m3', 'cm3') or volume <= 0:
        raise ValueError('Declare a positive solid volume or interior capacity in m3 or cm3')
    unknown = p['unknown']
    dimensions = p['dimensions']
    if (not isinstance(unknown, str) or unknown not in ('x', 'y', 'z') or not isinstance(dimensions, dict)
            or set(dimensions) != {'x', 'y', 'z'} - {unknown}):
        raise ValueError('Provide the two known outer dimensions')
    effective = [_number(x) - 2 * wall for x in dimensions.values()]
    if min(effective) <= 0:
        raise ValueError('Wall thickness leaves no usable volume')
    return {'value': float(2 * wall + volume / prod(effective)), 'unit': given['unit'][:-1]}


def safe_plan(p):
    rules = fields(p['state'], 'initial actions budget')
    start, goal, forbidden = (set(_ids(values)) for values in (rules['initial'], p['goal'], p['forbidden']))
    actions, budget = rules['actions'], rules['budget']
    if not goal or not forbidden or type(budget) is not int or budget < 0 or not isinstance(actions, dict):
        raise ValueError('Declare goal, forbidden facts, actions and an inclusive nonnegative step budget')
    _ids(list(actions))
    for rule in actions.values():
        if not isinstance(rule, dict) or rule.keys() - {'require', 'remove', 'add'}:
            raise ValueError('Use require, remove and add predicate lists')
        for values in rule.values():
            _ids(values)
        if set(rule.get('add', ())) & set(rule.get('remove', ())):
            raise ValueError('A fact cannot be simultaneously added and removed')
    valid = {}
    plans = _choices(p['plans'])
    for key, steps in plans.items():
        if set(_ids(steps, unique=False)) - actions.keys():
            raise ValueError('Plan contains an undeclared action')
        if len(steps) > budget or start & forbidden:
            continue
        state = start
        for step in steps:
            state = apply_rules(state, [step], actions)
            if state is None or state & forbidden:
                break
        else:
            if goal <= state:
                valid[key] = 0
    return _minimum(valid, plans)


def pose_checks(p):
    obs = fields(p['observation'], 'position_m yaw_deg held_s')
    position = fields(p['position_goal'], 'center_m tolerance_m hold_s')
    orientation = fields(p['orientation_goal'], 'yaw_deg tolerance_deg')
    distance = sum((x - y)**2 for x, y in zip(_xyz(obs['position_m']), _xyz(position['center_m'])))
    angle = abs((_number(obs['yaw_deg']) - _number(orientation['yaw_deg']) + 180) % 360 - 180)
    radius = _number(position['tolerance_m'])
    tolerance = _number(orientation['tolerance_deg'])
    elapsed, required = _number(obs['held_s']), _number(position['hold_s'])
    if min(radius, elapsed, required, tolerance) < 0 or tolerance > 180:
        raise ValueError('Nonnegative tolerances and hold times required, yaw tolerance at most 180')
    return {'position': distance <= radius**2, 'orientation': angle <= tolerance, 'hold': elapsed >= required}


def pose_complete(p):
    return {'value': all(pose_checks(p).values())}


def local_vector(p):
    frame = fields(p['frame'], 'name axes_world')
    axes = frame['axes_world']
    _ids([frame['name']])
    if not isinstance(axes, list) or len(axes) != 3:
        raise ValueError('Declare the three local unit axes in world coordinates')
    basis = [_xyz(row) for row in axes]
    for i, u in enumerate(basis):
        for j, v in enumerate(basis):
            if abs(sum(a * b for a, b in zip(u, v)) - int(i == j)) > 1e-9:
                raise ValueError('The local basis must be orthonormal')
    points = fields(p['scene'], 'points_m')['points_m']
    a, b = _ids([p['A'], p['B']])
    if not isinstance(points, dict) or a not in points or b not in points:
        raise ValueError('Both selected points must be declared')
    displacement = [y - x for x, y in zip(_xyz(points[a]), _xyz(points[b]))]
    return {'vector': [float(sum(x * y for x, y in zip(axis, displacement))) for axis in basis],
            'unit': 'm', 'frame': frame['name']}


def _size(values):
    if not isinstance(values, list) or len(values) != 3 or any(type(x) is not int or x < 1 for x in values):
        raise ValueError('Use three positive integer grid extents')
    return tuple(values)


def placement_witness(p):
    rules = fields(p['packing_rules'], 'orientations gap')
    container = _size(p['container'])
    size = _size(p['object'])
    gap, count = rules['gap'], p['count']
    if type(gap) is not int or gap < 0 or type(count) is not int or count < 1:
        raise ValueError('Require nonnegative integer gap and positive count')
    orientations = rules['orientations']
    if (not isinstance(orientations, list) or not orientations or
            any(not isinstance(row, list) or any(type(x) is not int for x in row)
                or sorted(row) != [0, 1, 2] for row in orientations)):
        raise ValueError('Provide permitted dimension permutations of [0,1,2]')
    if prod(size) * count > prod(container):
        return None
    shapes = sorted({tuple(size[i] for i in order) for order in orientations})
    if len(shapes) == 1:
        shape = shapes[0]
        capacity = prod((limit + gap) // (side + gap) for limit, side in zip(container, shape))
        if capacity < count:
            return None
        if count > 10000:
            raise ValueError('Explicit placement witness exceeds 10000 objects')
        origins = [range(0, limit - side + 1, side + gap) for limit, side in zip(container, shape)]
        return [(pos, shape) for pos in islice(product(*origins), count)]
    # A finite cap rejects oversized requests, never counts a timeout as infeasible.
    if prod(container) > 24:
        raise ValueError('Mixed orientations require at most 24 cells for exhaustive search')
    placements = []
    for shape in shapes:
        for origin in product(*(range(n - m + 1) for n, m in zip(container, shape))):
            placements.append((origin, shape))

    def compatible(first, second):
        a, u = first
        b, v = second
        return any(x + w + gap <= y or y + h + gap <= x for x, w, y, h in zip(a, u, b, v))

    def search(candidates, needed):
        if not needed:
            return []
        for i, anchor in enumerate(candidates):
            if len(candidates) - i < needed:
                break
            remaining = [other for other in candidates[i+1:] if compatible(anchor, other)]
            result = search(remaining, needed - 1)
            if result is not None:
                return [anchor, *result]
        return None

    return search(placements, count)


def fits(p):
    return {'value': placement_witness(p) is not None}


def _area_trials(p):
    for factor, dx in ((1, 1), (2, 0)):
        yield 'dimensions', {k: [factor*x + (dx if i % 2 == 0 else 0) for i, x in enumerate(box)]
                             for k, box in p['dimensions'].items()}


def _box_trials(p):
    left, right = p['dimensions']
    yield 'dimensions', {left: p['dimensions'][right], right: p['dimensions'][left]}
    yield 'constraint', {**p['constraint'], 'volume': p['constraint']['volume'] * 2}


def _safe_trials(p):
    from capabilities.dataset_authoring.stock_decision_variants import _plan_trials

    yield 'state', {**p['state'], 'budget': max(p['state']['budget'], max(map(len, p['plans'].values()))) + 1}
    yield from _plan_trials(p)


def _pose_trials(p):
    obs = p['observation']
    yield 'observation', {**obs, 'yaw_deg': obs['yaw_deg'] + 360}
    goal = p['position_goal']
    for offset in (0, goal['tolerance_m'] + 1):
        x, y, z = goal['center_m']
        yield 'observation', {'position_m': [x + offset, y, z], 'yaw_deg': p['orientation_goal']['yaw_deg'],
                              'held_s': goal['hold_s']}


def _vector_trials(p):
    points = p['scene']['points_m']
    yield 'scene', {'points_m': {key: [x+1, y, z] for key, (x, y, z) in points.items()}}
    yield 'scene', {'points_m': {**points, p['A']: points[p['B']], p['B']: points[p['A']]}}


def _packing_trials(p):
    yield 'count', 1
    yield 'count', prod(p['container']) + 1
    yield 'count', prod(p['container']) + 2
    yield 'container', [(max(p['object']) + p['packing_rules']['gap']) * p['count']] * 3


PROGRAMS = {'C41-T02': area, 'C41-T03': box_dimension, 'C52-T02': safe_plan, 'C58-T02': pose_complete,
            'C60-T02': local_vector, 'C61-T03': fits}
TRIALS = {'C41-T02': _area_trials, 'C41-T03': _box_trials, 'C52-T02': _safe_trials,
          'C58-T02': _pose_trials, 'C60-T02': _vector_trials, 'C61-T03': _packing_trials}


def presentation(tid, p):
    prompt, response = {
        'C41-T02': ('Compute the union area of included rectangles minus the union of excluded rectangles. '
                    'Rectangles give xmin, ymin, xmax, ymax in the length unit corresponding to unit.',
                    'Return the area and declared square unit.'),
        'C41-T03': ('Find the missing outer box length. Volume means solid volume for a solid box or inner '
                    'capacity for a closed hollow box with uniform walls.', 'Return the length and length unit.'),
        'C52-T02': ('Which plans achieve every goal within budget without any forbidden predicate at any step? '
                    'Check preconditions, then remove and add facts.', 'Return all correct plan IDs.'),
        'C58-T02': ('Is the object inside both closed position and yaw tolerances for the required hold time? '
                    'Use Euclidean metres and circular degrees.', 'Return true or false.'),
        'C60-T02': ('Express displacement A to B in the given local axes listed in world coordinates.',
                    'Return the vector, unit m and frame name.'),
        'C61-T03': ('Can all boxes fit on the integer XYZ grid? Permute dimensions only as listed. '
                    'Require at least gap cells of separation along one axis per pair, with no wall gap.',
                    'Return true or false.'),
    }[tid]
    options = [f'{key}: {value}' for key, value in p.get('plans', {}).items()]
    return {'stem': prompt, 'context': [json.dumps(p, ensure_ascii=False)], 'options': options,
            'conditions': ['Use the specified input values.'], 'response': response}
