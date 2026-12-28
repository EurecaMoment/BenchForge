"""Mechanisms, deterministic grid pose transitions and camera-frustum queries."""
from collections import defaultdict, deque
import json
import math

from capabilities.dataset_authoring.stock_decision_variants import _ids, _number, _xyz
from capabilities.dataset_authoring.stock_finite_rules import fields


def gear_speed(p):
    mechanism = fields(p['mechanism'], 'teeth meshes shafts driver_direction')
    teeth = mechanism['teeth']
    if not isinstance(teeth, dict) or any(type(n) is not int or n <= 0 for n in teeth.values()):
        raise ValueError('Declare positive integer tooth counts')
    _ids(list(teeth))
    driver, target = _ids([p['driver'], p['target']])
    direction = mechanism['driver_direction']
    if driver not in teeth or target not in teeth or direction not in ('clockwise', 'counterclockwise'):
        raise ValueError('Declare driver and target wheel IDs and a signed rotation convention')
    rpm = _number(p['rpm'])
    if rpm <= 0:
        raise ValueError('Driver rpm must be positive')
    graph = defaultdict(list)
    for kind in ('meshes', 'shafts'):
        pairs = mechanism[kind]
        if not isinstance(pairs, list):
            raise ValueError('Use wheel pairs for each coupling')
        for pair in pairs:
            if not isinstance(pair, list) or len(pair) != 2 or set(_ids(pair)) - teeth.keys():
                raise ValueError('Couplings must join distinct declared wheels')
            a, b = pair
            ratio = -_number(teeth[a]) / teeth[b] if kind == 'meshes' else _number(1)
            graph[a].append((b, ratio))
            graph[b].append((a, 1 / ratio))
    speeds = {driver: rpm if direction == 'clockwise' else -rpm}
    pending = deque([driver])
    while pending:
        wheel = pending.popleft()
        for other, ratio in graph[wheel]:
            expected = speeds[wheel] * ratio
            if other not in speeds:
                speeds[other] = expected
                pending.append(other)
            elif speeds[other] != expected:
                raise ValueError('Inconsistent rigid coupling or gear cycle')
    if target not in speeds:
        raise ValueError('Target is not connected to the driver')
    value = speeds[target]
    if not math.isfinite(float(value)) or float(value) == 0:
        raise ValueError('Target rpm cannot be represented')
    return {'speed': float(abs(value)), 'unit': 'rpm', 'direction': 'clockwise' if value > 0 else 'counterclockwise'}


_HEADINGS = ('north', 'east', 'south', 'west')
_STEPS = ((0, 1), (1, 0), (0, -1), (-1, 0))


def _pair(value):
    if not isinstance(value, list) or len(value) != 2 or any(type(v) is not int for v in value):
        raise ValueError('Use integer [x,y] cells')
    return tuple(value)


def grid_trace(p):
    rules = fields(p['rules'], 'size blocked invalid')
    width, height = _pair(rules['size'])
    if (width < 1 or height < 1 or not isinstance(rules['blocked'], list)
            or rules['invalid'] not in ('stop', 'noop')):
        raise ValueError('Declare a positive grid, blocked cells and either stop or noop')
    blocked = {_pair(cell) for cell in rules['blocked']}

    def inside(point):
        return 0 <= point[0] < width and 0 <= point[1] < height

    state = fields(p['state'], 'position heading')
    position = _pair(state['position'])
    if not inside(position) or position in blocked or any(not inside(cell) for cell in blocked):
        raise ValueError('Invalid initial or blocked cell')
    if state['heading'] not in _HEADINGS:
        raise ValueError('Use a cardinal heading')
    heading = _HEADINGS.index(state['heading'])
    actions = _ids(p['actions'], unique=False)
    if not actions or set(actions) - {'left', 'right', 'forward', 'backward'}:
        raise ValueError('Use left/right quarter-turns or forward/backward unit steps')
    trace = []
    failure = None
    for index, action in enumerate(actions, start=1):
        if action in ('left', 'right'):
            heading = (heading + (1 if action == 'right' else -1)) % 4
        else:
            sign = 1 if action == 'forward' else -1
            candidate = tuple(x + sign * delta for x, delta in zip(position, _STEPS[heading]))
            if inside(candidate) and candidate not in blocked:
                position = candidate
            elif failure is None:
                failure = index
        trace.append({'position': list(position), 'heading': _HEADINGS[heading]})
        if failure and rules['invalid'] == 'stop':
            break
    return trace, failure


def final_pose(p):
    trace, _ = grid_trace(p)
    if not 3 <= len(p['actions']) <= 10:
        raise ValueError('Provide 3 to 10 actions')
    return trace[-1]


def invalid_step(p):
    trace, failure = grid_trace(p)
    if failure is None:
        raise ValueError('Include an illegal move for this failure-diagnosis task')
    return {'first_invalid_step': failure, 'final_state': trace[-1]}


def camera_frustum(p):
    scene = fields(p['scene'], 'center_m yaw_deg horizontal_fov_deg vertical_fov_deg points_m')
    points = scene['points_m']
    target, = _ids([p['target']])
    if not isinstance(points, dict) or target not in points:
        raise ValueError('Declare the target in points_m')
    horizontal, vertical = [_number(scene[key]) for key in ('horizontal_fov_deg', 'vertical_fov_deg')]
    if not (0 < horizontal < 180 and 0 < vertical < 180):
        raise ValueError('Use horizontal and vertical fields of view between 0 and 180 degrees')
    center = _xyz(scene['center_m'])
    move = _xyz(p['move'])
    ray = [a - b - c for a, b, c in zip(_xyz(points[target]), center, move)]
    scale = max(map(abs, ray))
    if not scale:
        raise ValueError('The target cannot coincide with the new optical center')
    x, y, z = (float(v / scale) for v in ray)
    yaw = math.radians(float((_number(scene['yaw_deg']) + _number(p['turn'])) % 360))
    right = x * math.cos(yaw) - y * math.sin(yaw)
    depth = x * math.sin(yaw) + y * math.cos(yaw)
    epsilon = 1e-12
    direction = 'center' if abs(right) <= epsilon else 'right' if right > 0 else 'left'
    in_view = (depth > epsilon and abs(right) <= depth * math.tan(math.radians(float(horizontal / 2))) + epsilon
               and abs(z) <= depth * math.tan(math.radians(float(vertical / 2))) + epsilon)
    return {'direction': direction, 'in_fov': in_view}


def _gear_trials(p):
    mechanism = p['mechanism']
    yield 'mechanism', {**mechanism, 'teeth': {key: 2*n for key, n in mechanism['teeth'].items()}}
    yield 'rpm', p['rpm'] * 2


def _grid_trials(p):
    actions = p['actions']
    for turn in ('left', 'right'):
        if len(actions) < 10:
            yield 'actions', [*actions, turn]
        yield 'actions', [*actions[:-1], turn]
    if len(actions) <= 8:
        yield 'actions', ['left', 'right', *actions]
    rules = p['rules']
    width, height = rules['size']
    if width + height <= 1000:
        yield 'rules', {**rules, 'size': [width + 1, height + 1],
                    'blocked': [*rules['blocked'], *([width, y] for y in range(height)),
                                *([x, height] for x in range(width))]}
    yield 'rules', {**rules, 'invalid': 'stop' if rules['invalid'] == 'noop' else 'noop'}


def _camera_trials(p):
    for angle in (360, 90, -90, 180):
        yield 'turn', p['turn'] + angle


PROGRAMS = {'C45-T02': gear_speed, 'C46-T01': final_pose, 'C46-T03': invalid_step, 'C55-T03': camera_frustum}
TRIALS = {'C45-T02': _gear_trials, 'C46-T01': _grid_trials, 'C46-T03': _grid_trials, 'C55-T03': _camera_trials}


def presentation(tid, p):
    if tid == 'C45-T02':
        stem = 'Find the target wheel speed and direction.'
        rule = 'External gears mesh without slip. Wheels on a common shaft rotate together.'
        response = 'Return speed, unit rpm and direction clockwise or counterclockwise.'
    elif tid == 'C55-T03':
        stem = 'After the world translation and then the camera turn, locate the target relative to the optical axis.'
        rule = ('At yaw zero +Y is forward, +X right and +Z up. Yaw is clockwise in degrees. '
                'Compare camera x for left, center or right. Test the closed field of view without occlusion.')
        response = 'Return direction and in_fov.'
    else:
        stem = 'Execute the actions from the initial grid pose.'
        rule = ('Cells start at zero. +X east, +Y north. Left and right are quarter turns. '
                'Moves take one step. A collision stops execution under stop or skips that move under noop.')
        response = ('Return final position and heading.' if tid == 'C46-T01' else
                    'Return the one-based first invalid step and final state.')
    return {'stem': stem, 'conditions': [rule], 'context': [json.dumps(p, ensure_ascii=False)],
            'options': [], 'response': response}
