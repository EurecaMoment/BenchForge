"""Trajectory-grounded order, phase and open-loop motion decisions."""

from itertools import groupby, permutations
import math

import numpy as np

from capabilities.dataset_authoring.fixed_native import trajectory_body as body, trajectory_camera as camera
from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _minimum, _number, _xyz
from capabilities.dataset_authoring.stock_finite_rules import fields


def _labels(episode, frames):
    if (not isinstance(frames, dict) or len(frames) < 3 or len(frames) != len(episode.rows)
            or any(type(i) is not int for i in frames.values()) or set(frames.values()) != episode.rows.keys()):
        raise ValueError('Bind every public sample to one distinct frame label')
    _ids(list(frames))
    order = sorted(frames, key=lambda label: episode.rows[frames[label]]['step'])
    if len({row['step'] for row in episode.rows.values()}) != len(order):
        raise ValueError('Repeated timestamps cannot establish strict order')
    return order


def falling(episode, p):
    event = fields(p['event'], 'kind object')
    if event['kind'] != 'falling_world_z':
        raise ValueError('Use an uninterrupted downward fall on world Z')
    order = _labels(episode, p['frames'])
    heights = [body(episode.rows[p['frames'][key]], event['object'])[2] for key in order]
    if any(x - y < 0.01 for x, y in zip(heights, heights[1:])):
        raise ValueError('Every successive displayed height must decrease by at least a centimetre')
    return {'sequence': order}


def dual_order(episode, p):
    order = _labels(episode, p['frames'])
    if len(order) > 8:
        raise ValueError('At most eight frames for exhaustive order verification')
    rule = fields(p['motion_rule'], 'objects start_frame max_step_m')
    objects = _ids(rule['objects'])
    limits = rule['max_step_m']
    start = rule['start_frame']
    if (len(objects) != 2 or not isinstance(limits, list) or len(limits) != 2
            or start != order[0] or any(_number(limit) <= 0 for limit in limits)):
        raise ValueError('Declare two motion limits and the measured initial frame')
    edges = []
    for name, limit in zip(objects, limits):
        points = {key: body(episode.rows[p['frames'][key]], name) for key in order}
        edges.append({(a, b) for a, b in permutations(order, 2) if math.dist(points[a], points[b]) <= limit})
    counts = [0, 0, 0]
    unique = None
    for rest in permutations(order[1:]):
        candidate = (start, *rest)
        steps = set(zip(candidate, candidate[1:]))
        valid = [steps <= allowed for allowed in edges]
        counts[0] += valid[0]
        counts[1] += valid[1]
        if all(valid):
            unique = list(candidate)
            counts[2] += 1
    if min(counts[:2]) < 2 or counts[2] != 1 or unique != order:
        raise ValueError('Both tracks must be necessary and jointly recover exactly the native ordering')
    return {'sequence': order}


def _phases(episode, clip):
    from capabilities.dataset_authoring.fixed_native import dominant_direction

    fields(clip, 'object frames')
    rows = episode.public()
    if len(rows) < 3 or clip['frames'] != list(episode.rows):
        raise ValueError('Bind all displayed samples in time order')
    points = [body(row, clip['object']) for row in rows]
    phases = []
    for first, second in zip(points, points[1:]):
        delta = second - first
        if np.linalg.norm(delta) < 1e-5:
            phases.append('stationary')
        else:
            axes = (('left', 'right'), ('backward', 'forward'), ('down', 'up'))
            phases.append(dominant_direction(delta, axes, epsilon=.001)['label'])
    return [key for key, _ in groupby(phases)]


def current_stage(episode, p):
    phases = _phases(episode, p['clip'])
    if len(phases) != 1:
        raise ValueError('A current-stage clip may not cross a phase boundary')
    stages = _choices(p['stages'])
    names = _ids(list(stages.values()))
    if set(names) - {'left', 'right', 'forward', 'backward', 'up', 'down', 'stationary'}:
        raise ValueError('Use only declared world-axis motion stages')
    return _minimum({key: 0 for key, value in stages.items() if value == phases[0]}, stages)


def prior_stage(episode, p):
    phases = _phases(episode, p['video'])
    event = p['event']
    if phases.count(event) != 1 or phases[0] == event or phases[-1] == event:
        raise ValueError('Require exactly one event with observed stages before and after')
    return {'label': phases[phases.index(event) - 1]}


def _rotation(angle):
    angle = math.radians(float(angle % 360))
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def _attitude(row, path):
    sample, = [item for item in row['bodies'] if item['prim_path'] == path]
    quat = np.asarray(sample['orientation_xyzw'], dtype=float)
    if quat.shape != (4,) or not np.isfinite(quat).all() or abs(np.linalg.norm(quat) - 1) > 1e-5:
        raise ValueError('Expected a unit quaternion')
    x, y, z, w = quat / np.linalg.norm(quat)
    return np.array([[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                     [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                     [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]])


def _interface(spec):
    fields(spec, 'mode end_effector_prim turns_deg max_actions')
    turns = _choices(spec['turns_deg'])
    if (spec['mode'] != 'world_yaw' or type(spec['max_actions']) is not int
            or not 1 <= spec['max_actions'] <= 12 or len(turns) > 8
            or any(type(v) is not int or not 0 < abs(v) <= 180 for v in turns.values())):
        raise ValueError('Use 1 to 12 signed integer yaw actions around world +Z')
    return turns


def _net_yaw(spec, answer):
    turns = _interface(spec)
    actions = fields(answer, 'actions')['actions']
    if not isinstance(actions, list) or not 1 <= len(actions) <= spec['max_actions']:
        raise ValueError('Plan outside declared budget')
    return sum(turns[fields(row, 'action')['action']] for row in actions) % 360


def equivalent_yaw(spec, truth, prediction):
    expected = _net_yaw(spec, truth)
    try:
        return _net_yaw(spec, prediction) == expected
    except (KeyError, TypeError, ValueError):
        return False


def _arm(episode, p):
    spec = p['action_spec']
    _interface(spec)
    rows = episode.public()
    if len(rows) != 2 or p['images'] != list(episode.rows):
        raise ValueError('Provide the two registered endpoint images')
    path = spec['end_effector_prim']
    if math.dist(*(body(row, path) for row in rows)) > 1e-5:
        raise ValueError('A yaw-only action cannot translate the gripper')
    first, last = [_attitude(row, path) for row in rows]
    delta = last @ first.T
    if np.allclose(delta, np.eye(3), rtol=0, atol=1e-5):
        raise ValueError('Require nontrivial yaw')
    return delta


def yaw_actions(episode, p):
    delta = _arm(episode, p)
    spec = p['action_spec']
    turns = _interface(spec)
    frontier = {0: []}
    seen = {0}
    for _ in range(spec['max_actions']):
        following = {}
        for angle, steps in frontier.items():
            for key, turn in sorted(turns.items()):
                updated = (angle + turn) % 360
                if updated in seen:
                    continue
                seen.add(updated)
                plan = [*steps, {'action': key}]
                if np.allclose(_rotation(updated), delta, rtol=0, atol=1e-5):
                    return {'actions': plan}
                following[updated] = plan
        frontier = following
    raise ValueError('No reachable measured orientation')


def yaw_candidates(episode, p):
    delta = _arm(episode, p)
    valid = {}
    for key, actions in _choices(p['plans']).items():
        yaw = _net_yaw(p['action_spec'], {'actions': actions})
        if np.allclose(_rotation(yaw), delta, rtol=0, atol=1e-5):
            valid[key] = 0
    return _minimum(valid, p['plans'])


def _cameras(episode, indices):
    rows = episode.public()
    if len(rows) < 2 or indices != list(episode.rows):
        raise ValueError('Bind every registered frame in display order')
    poses = []
    for row in rows:
        pose = camera(row)
        rotation = pose[:3, :3]
        calibration = np.asarray(row['frame'].get('K'), dtype=float)
        if (np.linalg.det(rotation) <= 0 or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-6)
                or calibration.shape != (3, 3) or not np.isfinite(calibration).all()
                or min(calibration[0, 0], calibration[1, 1]) <= 0):
            raise ValueError('Require proper calibrated camera poses')
        poses.append(pose)
    return poses


def camera_turns(episode, p):
    poses = _cameras(episode, p['frames'])
    turns = _choices(fields(p['action_spec'], 'world_yaw_deg')['world_yaw_deg'])
    if any(not 0 < abs(_number(turn)) < 180 for turn in turns.values()):
        raise ValueError('Each turn must be strictly between 0 and 180 degrees in magnitude')
    actions = []
    for a, b in zip(poses, poses[1:]):
        if math.dist(a[:3, 3], b[:3, 3]) > 1e-5:
            raise ValueError('Pure yaw requires a fixed camera center')
        matched = [key for key, turn in turns.items() if np.allclose(
            _rotation(turn) @ a[:3, :3], b[:3, :3], atol=1e-5, rtol=0)]
        if len(matched) != 1:
            raise ValueError('Each adjacent camera pair must identify a unique registered turn')
        actions.append({'action': matched[0]})
    return {'actions': actions}


def camera_candidates(episode, p):
    poses = _cameras(episode, p['frames'])
    valid = {}
    for key, sequence in _choices(p['sequences']).items():
        if not isinstance(sequence, list) or len(sequence) != len(poses) - 1:
            raise ValueError('Use one world translation and yaw per observed interval')
        matches = True
        for step, a, b in zip(sequence, poses, poses[1:]):
            fields(step, 'world_m yaw_deg')
            displacement = np.array(list(map(float, _xyz(step['world_m']))))
            rotation = _rotation(_number(step['yaw_deg'])) @ a[:3, :3]
            if (not np.allclose(a[:3, 3] + displacement, b[:3, 3], atol=1e-5, rtol=0)
                    or not np.allclose(rotation, b[:3, :3], atol=1e-5, rtol=0)):
                matches = False
        if matches:
            valid[key] = 0
    return _minimum(valid, p['sequences'])


PROGRAMS = {'C48-T02': falling, 'C48-T03': dual_order, 'C49-T01': current_stage, 'C49-T02': prior_stage,
            'C56-T02': yaw_actions, 'C56-T03': yaw_candidates, 'C57-T02': camera_turns, 'C57-T03': camera_candidates}
