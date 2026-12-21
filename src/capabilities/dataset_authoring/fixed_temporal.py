"""Replay motion questions from ordered, certified native trajectory samples."""
import math
from pathlib import Path

import numpy as np

from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import dominant_direction
from service_access.production_receipts import retained_references
from storage.artifacts import read


class Trajectory:
    def __init__(self, record, receipt):
        provenance = record['provenance']
        identifier = provenance.get('native_episode_id')
        episodes = [episode for episode in receipt.get('native_episodes', []) if episode['id'] == identifier]
        if len(episodes) != 1 or not episodes[0]['succeeded']:
            raise ValueError('This measurement needs a successful registered native episode')
        episode = episodes[0]
        self.path = Path(episode['path']).resolve()
        stat = self.path.stat()
        if [stat.st_size, stat.st_mtime_ns] != episode['version']:
            raise ValueError('The accepted episode changed after registration')
        document = read(self.path)
        if document.get('schema') not in {
            'benchforge.registered-native-trajectory/v1', 'benchforge.registered-native-trajectory/v2'}:
            raise ValueError('Use native registered samples with synchronized RGB and body state')
        source = {row['jobs']['sensor_capture']: row for row in document['trajectory']
                  if 'sensor_capture' in row['jobs']}
        refs = retained_references(provenance)
        self.rows = {}
        for index, ref in enumerate(refs):
            if ref is not None and ref['batch_id'] == identifier:
                self.rows[index] = source[ref['job_id']]
        if len(self.rows) < 2:
            raise ValueError('At least two public frames must belong to this episode')
        self.dt = episode['dt']

    def public(self, ordered=True):
        rows = list(self.rows.values())
        if ordered and any(first['step'] >= second['step'] for first, second in zip(rows, rows[1:])):
            raise ValueError('Public frames must be in increasing observation order')
        return rows


def camera(row):
    matrix = np.asarray(row['frame']['camera_world'], dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all() or not np.allclose(matrix[3], [0, 0, 0, 1]):
        raise ValueError('Expected a calibrated column-vector camera pose')
    return matrix


def body(row, target):
    matches = [obj for obj in row['bodies'] if obj['prim_path'] == target]
    if len(matches) != 1:
        raise ValueError('The native body must be uniquely identified in every observation')
    position = np.asarray(matches[0]['position_world_m'], dtype=float)
    if position.shape != (3,) or not np.isfinite(position).all():
        raise ValueError('Expected a finite native body position')
    return position


def camera_motion(episode, p):
    views = [camera(row) for row in episode.public()]
    start, end = views[0], views[-1]
    if any(not np.allclose(start[:3, :3], view[:3, :3], atol=1e-3) for view in views[1:]):
        raise ValueError('The pure-translation question excludes camera rotation')
    return dominant_direction(start[:3, :3].T @ (end[:3, 3] - start[:3, 3]),
                              (('左', '右'), ('下', '上'), ('前', '后')))


def body_motion(episode, p):
    rows = episode.public()
    views = [camera(row) for row in rows]
    if any(not np.allclose(views[0], view, atol=1e-5) for view in views[1:]):
        raise ValueError('The object-motion template requires a fixed camera')
    if p['frame'] != '世界XYZ':
        raise ValueError('The motion direction must use the declared world frame')
    delta = body(rows[-1], p['object']) - body(rows[0], p['object'])
    if np.linalg.norm(delta) <= 1e-4:
        if any(np.linalg.norm(body(row, p['object']) - body(rows[0], p['object'])) > 1e-4 for row in rows[1:]):
            raise ValueError('A round trip cannot be classified as stationary')
        return {'label': '静止'}
    return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))


def motion_description(episode, p):
    target = p['object']
    rows = episode.public()
    points = np.array([body(row, target) for row in rows])
    interval = np.diff([row['step'] for row in rows]) * episode.dt
    velocities = np.diff(points, axis=0) / interval[:, None]
    moving = [np.linalg.norm(vector) > 1e-4 for vector in velocities]
    if not any(moving):
        return unique_choice(p['descriptions'], lambda value: value == '静止')
    direction = dominant_direction(points[-1] - points[0], (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']
    axes = {'X': 0, 'Y': 1, 'Z': 2}
    axis, sign = axes[direction[1]], 1 if direction[0] == '+' else -1
    if any(vector[axis] * sign < -1e-4 for vector in velocities):
        raise ValueError('Use a one-direction observation without a reversal')
    return unique_choice(p['descriptions'], lambda value: value == direction)


def order_frames(episode, p):
    labels = p['frames']
    if len(labels) != len(episode.rows) or set(labels.values()) != set(episode.rows):
        raise ValueError('Bind unique public frame labels to the displayed native samples')
    sequence = sorted(labels, key=lambda label: episode.rows[labels[label]]['step'])
    direction = p['direction']
    axis = {'x': 0, 'y': 1, 'z': 2}[direction['axis']]
    sign = direction['sign']
    if type(sign) is not int or sign not in (-1, 1):
        raise ValueError('Specify positive or negative motion on a displayed axis')
    values = [body(episode.rows[labels[label]], direction['object'])[axis] * sign for label in sequence]
    if any(a >= b - 1e-6 for a, b in zip(values, values[1:])):
        raise ValueError('The declared cue must be strictly monotonic across frames')
    return {'sequence': sequence}


def moves_between(a, b, spec):
    delta = np.asarray(b - a, dtype=float)
    step = spec['step_m']
    if not math.isfinite(step) or step <= 0:
        raise ValueError('The action interface requires a positive fixed step')
    counts = np.rint(delta / step).astype(int)
    if not np.allclose(counts * step, delta, atol=1e-4) or np.sum(np.abs(counts)) > 128:
        raise ValueError('Pose difference must be exactly executable within the fixed discrete actions')
    actions = []
    for axis, count in zip('xyz', counts):
        actions.extend({'action': spec['actions'][axis + ('+' if count > 0 else '-')]}
                       for _ in range(abs(count)))
    if not actions:
        raise ValueError('Use a nontrivial motion')
    return actions


def navigation_moves(episode, p):
    views = [camera(row) for row in episode.public()]
    if any(not np.allclose(views[0][:3, :3], view[:3, :3], atol=1e-4) for view in views[1:]):
        raise ValueError('The navigation template is restricted to static orientation')
    return {'actions': [action for first, second in zip(views, views[1:])
                        for action in moves_between(first[:3, 3], second[:3, 3], p['action_examples'])]}


def arm_moves(episode, p):
    rows = episode.public()
    spec = p['action_spec']
    path = spec['end_effector_prim']
    a, b = body(rows[0], path), body(rows[-1], path)
    return {'actions': moves_between(a, b, spec)}


def destination_frames(episode, p):
    labels = p['frames']
    if not labels or set(labels.values()) - episode.rows.keys():
        raise ValueError('Each candidate needs a displayed certified historical frame')
    goal = p['goal']
    target = np.asarray(goal['position_world_m'], dtype=float)
    radius = goal['radius_m']
    if target.shape != (3,) or not np.isfinite(target).all() or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Provide an explicit finite spatial goal and positive success radius')
    return {'ids': sorted(label for label, index in labels.items()
                          if math.dist(body(episode.rows[index], goal['object']), target) <= radius)}


def historic_relation(episode, p):
    if p['frame'] != '世界XYZ':
        raise ValueError('Use the declared world XYZ axes')
    row, = [row for row in episode.public() if row['step'] == p['time']]
    delta = body(row, p['A']) - body(row, p['B'])
    return dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))


PROGRAMS = {
    'C15-T01': camera_motion,
    'C16-T01': body_motion,
    'C33-T01': motion_description,
    'C48-T01': order_frames,
    'C56-T01': arm_moves,
    'C57-T01': navigation_moves,
    'C73-T01': historic_relation,
    'C76-T01': destination_frames,
}
