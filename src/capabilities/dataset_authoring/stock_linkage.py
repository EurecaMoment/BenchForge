"""Instantaneous planar linkage velocity from the bar-constraint Jacobian."""
import json

import numpy as np

from capabilities.dataset_authoring.stock_decision_variants import _choices, _ids, _number
from capabilities.dataset_authoring.stock_finite_rules import fields


def joint_velocity(p):
    diagram = fields(p['diagram'], 'joints bars options')
    joints = diagram['joints']
    if not isinstance(joints, dict) or not 2 <= len(joints) <= 64:
        raise ValueError('Declare 2 to 64 planar pin joints')
    labels = _ids(list(joints))
    if any(not isinstance(pt, list) or len(pt) != 2 for pt in joints.values()):
        raise ValueError('Declare planar joint coordinates')
    xy = np.asarray([[float(_number(v)) for v in pt] for pt in joints.values()])
    fixed = set(_ids(p['pivots']))
    if not fixed or fixed - joints.keys():
        raise ValueError('Select fixed pivots from the diagram')
    drive = fields(p['input_motion'], 'pivot joint omega_rad_s')
    pivot, driven = _ids([drive['pivot'], drive['joint']])
    target, = _ids([p['target']])
    omega = float(_number(drive['omega_rad_s']))
    if not omega or pivot not in fixed or driven not in joints or driven in fixed or target not in joints or target in fixed:
        raise ValueError('Select a fixed driver pivot and movable input and target joints')
    if not isinstance(diagram['bars'], list):
        raise ValueError('Provide pin pairs for each rigid bar')
    bars = set()
    equations, rhs = [], []
    for pair in diagram['bars']:
        if not isinstance(pair, list) or len(pair) != 2 or set(_ids(pair)) - joints.keys():
            raise ValueError('Connect two distinct known joints per bar')
        edge = frozenset(pair)
        if edge in bars:
            raise ValueError('Duplicate bar')
        bars.add(edge)
        a, b = (labels.index(key) for key in pair)
        delta = xy[a] - xy[b]
        length = np.linalg.norm(delta)
        if length < 1e-8 or not np.isfinite(length):
            raise ValueError('Degenerate link length')
        # d/dt ||A-B||² = 2 (A-B) dot (velocity_A - velocity_B).
        row = np.zeros_like(xy)
        row[a], row[b] = delta/length, -delta/length
        equations.append(row.ravel())
        rhs.append(0.)
    if frozenset((pivot, driven)) not in bars:
        raise ValueError('The driving arm must be an explicit link')
    x, y = xy[labels.index(driven)] - xy[labels.index(pivot)]
    drive_velocity = (-omega*y, omega*x)
    for key in [*sorted(fixed), driven]:
        for axis in (0, 1):
            row = np.zeros_like(xy)
            row[labels.index(key), axis] = 1
            equations.append(row.ravel())
            rhs.append(drive_velocity[axis] if key == driven else 0.)
    jacobian = np.asarray(equations)
    solution, _, rank, singular = np.linalg.lstsq(jacobian, rhs, rcond=None)
    if (rank != xy.size or singular[-1] <= singular[0]*1e-8
            or not np.isfinite(solution).all() or not np.allclose(jacobian @ solution, rhs, atol=1e-9, rtol=1e-8)):
        raise ValueError('Singular, underdetermined or incompatible linkage constraints')
    return solution.reshape(xy.shape)[labels.index(target)]


def direction(p):
    velocity = joint_velocity(p)
    x, y = velocity
    if abs(abs(x)-abs(y)) <= 1e-8 * max(1., abs(x), abs(y)):
        raise ValueError('No unique dominant direction at this pose')
    expected = ('right' if x > 0 else 'left') if abs(x) > abs(y) else ('up' if y > 0 else 'down')
    options = _choices(p['diagram']['options'])
    labels = _ids(list(options.values()))
    if set(labels) - {'right', 'left', 'up', 'down'} or expected not in labels:
        raise ValueError('Use distinct cardinal directions including the measured one')
    return {'choice_id': next(key for key, label in options.items() if label == expected)}


def trials(p):
    motion = p['input_motion']
    for factor in (2, -1):
        yield 'input_motion', {**motion, 'omega_rad_s': motion['omega_rad_s'] * factor}


PROGRAMS = {'C45-T03': direction}
TRIALS = {'C45-T03': trials}


def presentation(tid, p):
    return {'stem': 'Which cardinal direction dominates the instantaneous target joint velocity?',
            'conditions': ['Use rigid planar links, fixed pivots, +X right, +Y up and positive counterclockwise rotation.'],
            'response': 'Return one option ID.', 'context': [json.dumps(p, ensure_ascii=False)],
            'options': [f'{key}: {label}' for key, label in p['diagram']['options'].items()]}
