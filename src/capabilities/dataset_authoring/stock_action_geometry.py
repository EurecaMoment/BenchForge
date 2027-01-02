"""Explicit swept boxes, idealized contact, pose control and termination rules."""

import json
import math

from capabilities.dataset_authoring.discrete_rules import apply_rules
from capabilities.dataset_authoring.route_graph import segment_intersects
from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _minimum, _number, _xyz
from capabilities.dataset_authoring.stock_finite_rules import fields


def _positive(value):
    x = _number(value)
    if x <= 0:
        raise ValueError('Expected a positive measurement')
    return x


def _inflated(obstacles, size):
    if not isinstance(obstacles, list) or min(size) <= 0:
        raise ValueError('Declare positive box dimensions and an explicit obstacle list')
    boxes = []
    for obstacle in obstacles:
        if not isinstance(obstacle, list) or len(obstacle) != 2:
            raise ValueError('Use closed obstacle boxes [minXYZ,maxXYZ]')
        low, high = map(_xyz, obstacle)
        if any(x >= y for x, y in zip(low, high)):
            raise ValueError('Obstacle extents must be positive')
        boxes.append(([x - w/2 for x, w in zip(low, size)], [x + w/2 for x, w in zip(high, size)]))
    return boxes


def _clear(a, b, obstacles):
    return not any(segment_intersects(a, b, box) for box in obstacles)


def _distance_squared(a, b):
    return sum((x-y)**2 for x, y in zip(a, b))


def _point(points, key):
    _ids([key])
    if not isinstance(points, dict) or key not in points:
        raise ValueError('The selected entity needs a declared world position')
    return _xyz(points[key])


def reach(p):
    scene = fields(p['scene'], 'targets_m obstacles_m')
    tool = fields(p['agent_spec'], 'origin_m tip_size_m reach_m')
    if p['action'] != 'straight_reach':
        raise ValueError('Only a fixed-orientation telescoping reach is supported')
    a = _xyz(tool['origin_m'])
    b = _point(scene['targets_m'], p['object'])
    boxes = _inflated(scene['obstacles_m'], _xyz(tool['tip_size_m']))
    limit = _positive(tool['reach_m'])
    return {'value': _distance_squared(a, b) <= limit**2 and _clear(a, b, boxes)}


def stable_pinch(p):
    scene = fields(p['scene'], 'gravity_m_s2 free_top_approach')
    obj = fields(p['object'], 'width_m mass_kg friction centered_com')
    gripper = fields(p['gripper'], 'min_opening_m max_opening_m normal_per_pad_n')
    if p['approach'] != 'top_centered_x_pinch' or scene['free_top_approach'] is not True or obj['centered_com'] is not True:
        raise ValueError('Require an unobstructed centered pinch on opposite vertical faces with centered mass')
    lower = _number(gripper['min_opening_m'])
    upper = _positive(gripper['max_opening_m'])
    friction = _number(obj['friction'])
    if lower < 0 or lower >= upper or friction < 0:
        raise ValueError('Invalid jaw stroke or Coulomb friction')
    width = _positive(obj['width_m'])
    weight = _positive(obj['mass_kg']) * _positive(scene['gravity_m_s2'])
    holding_force = 2 * friction * _positive(gripper['normal_per_pad_n'])
    return {'value': lower < width < upper and holding_force > weight}


def improve_position(p):
    scene = fields(p['scene'], 'centers_m size_m obstacles_m')
    start, goal = _point(scene['centers_m'], p['object']), _xyz(p['goal'])
    boxes = _inflated(scene['obstacles_m'], _xyz(scene['size_m']))
    costs = {}
    for key, motion in _choices(p['actions']).items():
        end = tuple(x + dx for x, dx in zip(start, _xyz(motion)))
        error = _distance_squared(end, goal)
        if error < _distance_squared(start, goal) and _clear(start, end, boxes):
            costs[key] = error
    return _minimum(costs, p['actions'])


def _path(values):
    if not isinstance(values, list) or len(values) < 2:
        raise ValueError('Use at least two timed samples at unit intervals')
    return [_xyz(row) for row in values]


def placement(p):
    scene = fields(p['scene'], 'centers_m goal_m yaw_deg diameter_m height_m obstacles_m')
    start = _point(scene['centers_m'], p['object'])
    goal = _xyz(scene['goal_m'])
    width = _positive(scene['diameter_m'])
    height = _positive(scene['height_m'])
    obstacles = _inflated(scene['obstacles_m'], [width, width, height])
    start_yaw = _number(scene['yaw_deg']) % 360
    final_yaw = _number(p['orientation']) % 360
    accepted = {}
    for key, samples in _choices(p['trajectories']).items():
        if not isinstance(samples, list) or len(samples) < 2:
            raise ValueError('Use at least two [x,y,z,yaw] poses')
        if any(not isinstance(row, list) or len(row) != 4 for row in samples):
            raise ValueError('Use [x,y,z,yaw] poses')
        points = [_xyz(row[:3]) for row in samples]
        yaws = [_number(row[3]) % 360 for row in samples]
        if (points[0] == start and points[-1] == goal and yaws[0] == start_yaw and yaws[-1] == final_yaw
                and all(_clear(a, b, obstacles) for a, b in zip(points, points[1:]))):
            accepted[key] = 0
    return _minimum(accepted, p['trajectories'])


def lift(p):
    data = fields(p['trajectories'], 'start_m size_m obstacle_m candidates')
    start, goal = _xyz(data['start_m']), _xyz(p['goal'])
    boxes = _inflated([data['obstacle_m']], _xyz(data['size_m']))
    low, high = boxes[0]
    if not segment_intersects(start, goal, boxes[0]) or start[2] > high[2] or goal[2] > high[2]:
        raise ValueError('The obstacle must block the direct placement')
    valid = {}
    for key, values in _choices(data['candidates']).items():
        points = _path(values)
        if points[0] != start or points[-1] != goal or len(points) < 4:
            continue
        if any(not _clear(a, b, boxes) for a, b in zip(points, points[1:])):
            continue
        if (points[1][:2] == start[:2] and points[-2][:2] == goal[:2]
                and all(point[2] > high[2] for point in points[1:-1])
                and any(segment_intersects(a[:2], b[:2], (low[:2], high[:2]))
                        for a, b in zip(points, points[1:]))):
            valid[key] = 0
    return _minimum(valid, data['candidates'])


def center_pitch(p):
    scene = fields(p['scene'], 'camera_points_m pitch_deg vertical_fov_deg horizontal_fov_deg unoccluded')
    x, y, z = _point(scene['camera_points_m'], p['target'])
    if scene['unoccluded'] is not True or y <= 0:
        raise ValueError('Use an unoccluded target forward of the zero-pitch camera')
    pitch, epsilon = _number(scene['pitch_deg']), _number(p['epsilon'])
    vertical, horizontal = _positive(scene['vertical_fov_deg']), _positive(scene['horizontal_fov_deg'])
    if max(vertical, horizontal) >= 180 or not (0 <= epsilon <= min(vertical, horizontal)/2):
        raise ValueError('The center tolerance must lie inside the field of view')
    scale = max(abs(x), abs(y), abs(z))
    x, y, z = [float(v/scale) for v in (x, y, z)]
    accepted = {}
    for key, angle in _choices(p['actions']).items():
        theta = math.radians(float((pitch + _number(angle)) % 360))
        forward = y * math.cos(theta) + z * math.sin(theta)
        up = z * math.cos(theta) - y * math.sin(theta)
        if math.degrees(math.atan2(math.hypot(x, up), forward)) <= float(epsilon) + 1e-10:
            accepted[key] = 0
    return _minimum(accepted, p['actions'])


def plan_diagnostics(p):
    state = fields(p['state'], 'initial actions')
    start, goal = set(_ids(state['initial'])), set(_ids(p['goal']))
    rules = state['actions']
    if not goal or not isinstance(rules, dict) or 'STOP' in rules:
        raise ValueError('Declare a nonempty goal and reserve STOP for termination')
    _ids(list(rules))
    for rule in rules.values():
        if not isinstance(rule, dict) or rule.keys() - {'require', 'add', 'remove'}:
            raise ValueError('Use explicit add, remove and require rules')
        for entries in rule.values():
            _ids(entries)
        if set(rule.get('add', ())) & set(rule.get('remove', ())):
            raise ValueError('Conflicting action effects')
    results = {}
    for key, plan in _choices(p['plans']).items():
        fields(plan, 'actions success')
        actions = _ids(plan['actions'], unique=False)
        if type(plan['success']) is not bool or set(actions) - rules.keys() - {'STOP'}:
            raise ValueError('Declare a boolean outcome and registered actions')
        legal = bool(actions) and actions[-1] == 'STOP' and 'STOP' not in actions[:-1]
        end = apply_rules(start, actions[:-1], rules) if legal else None
        success = end is not None and goal <= end
        results[key] = {'legal_stop': success, 'correct_status': success == plan['success']}
    return results


def joint_plan(p):
    valid = {key: 0 for key, result in plan_diagnostics(p).items() if all(result.values())}
    return _minimum(valid, p['plans'])


def stop_policy(p):
    obs = fields(p['observation'], 'position_m target_m')
    start, goal = _xyz(obs['position_m']), _xyz(obs['target_m'])
    tolerance = _positive(p['tolerance'])
    distance = _distance_squared(start, goal)
    choices = _choices(p['actions'])
    if 'STOP' in choices:
        raise ValueError('STOP is implicit')
    costs = {key: _distance_squared([x+d for x, d in zip(start, _xyz(step))], goal)
             for key, step in choices.items()}
    if distance <= tolerance**2:
        return {'action': 'STOP', 'completed': True}
    best = min(costs.values())
    if best >= distance or list(costs.values()).count(best) != 1:
        raise ValueError('Require a unique improving action')
    return {'action': min(costs, key=costs.get), 'completed': False}


def _agent_trials(p):
    for limit in (0.01, 0.1, 1, 10, 100):
        yield 'agent_spec', {**p['agent_spec'], 'reach_m': limit}


def _pinch_trials(p):
    for force in (0.01, 0.1, 1, 10, 100, 1000):
        yield 'gripper', {**p['gripper'], 'normal_per_pad_n': force}


def _choice_trials(p):
    key = next(k for k in ('actions', 'trajectories', 'plans') if k in p)
    nested = key == 'trajectories' and 'scene' not in p
    options = p[key]['candidates'] if nested else p[key]
    for a, b in zip(options, list(options)[1:]):
        changed = {**options, a: options[b], b: options[a]}
        yield key, {**p[key], 'candidates': changed} if nested else changed


def _stop_trials(p):
    obs = p['observation']
    yield 'observation', {**obs, 'position_m': obs['target_m']}
    for delta in (-1.1, -0.9, 0.9, 1.1):
        x, y, z = obs['target_m']
        yield 'observation', {**obs, 'position_m': [x+delta*p['tolerance'], y, z]}


PROGRAMS = {'C31-T01': reach, 'C31-T03': stable_pinch, 'C50-T01': improve_position, 'C51-T02': placement,
            'C51-T03': lift, 'C54-T03': center_pitch, 'C59-T02': joint_plan, 'C59-T03': stop_policy}
TRIALS = {key: _choice_trials for key in PROGRAMS}
TRIALS.update({'C31-T01': _agent_trials, 'C31-T03': _pinch_trials, 'C59-T03': _stop_trials})


def presentation(tid, p):
    prompt = {
        'C31-T01': 'Can a telescoping tool with the stated axis-aligned tip reach the target in a straight line?',
        'C31-T03': 'Can an ideal centered pinch statically hold the object against gravity with strict friction '
                   'and jaw-stroke margins? Use two opposing vertical contacts and Coulomb friction.',
        'C50-T01': 'Which straight translations of the axis-aligned box minimize final distance while improving it?',
        'C51-T02': 'Which unit-time piecewise linear poses end at the specified position and yaw? '
                   'Use a yaw-independent axis-aligned collision envelope of width diameter_m and the given height.',
        'C51-T03': 'Which unit-time linear paths lift vertically above the box, cross over it while clear and lower '
                   'vertically to the goal? Use fixed axis-aligned object extents.',
        'C54-T03': 'Which pitch changes in degrees bring the target inside the angular center tolerance? '
                   'Use +X right, +Y forward at zero pitch, +Z up and positive pitch upward.',
        'C59-T02': 'Which plans reach every goal legally and report the correct outcome? STOP must occur exactly once '
                   'as the final step when all goals hold. Require preconditions, then remove and add facts.',
        'C59-T03': 'Stop within the closed metric tolerance. Otherwise select the translation minimizing final distance.',
    }[tid]
    if tid in ('C31-T01', 'C31-T03'):
        options, response = [], 'Return true or false.'
    elif tid == 'C59-T03':
        options, response = [], 'Return action and completed, using STOP for completion.'
    else:
        options = p['trajectories']['candidates'] if tid == 'C51-T03' else next(
            p[k] for k in ('actions', 'trajectories', 'plans') if k in p)
        response = 'Return all correct option IDs.'
    return {'stem': prompt, 'context': [json.dumps(p, ensure_ascii=False)], 'options': list(options),
            'conditions': ['Use the stated model. Contact with any closed obstacle is a collision.'], 'response': response}
