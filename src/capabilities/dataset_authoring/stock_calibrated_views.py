"""Pose measurements in a right-handed, world-Z-up USD capture."""
import math

import numpy as np

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics
from capabilities.dataset_authoring.fixed_native import (
    camera_point, cameras, center, center_projections, dominant_direction, transform,
)
from capabilities.dataset_authoring.native_primitives import visible
from capabilities.dataset_authoring.route_graph import labeled_values


def _angles(capture):
    camera = capture.view(0)['camera']
    calibrated_intrinsics(camera['K'])
    right, up, back = transform(camera)[:3, :3]
    horizontal = math.hypot(*back[:2])
    if horizontal < 1e-6:
        raise ValueError('Vertical viewing direction makes roll singular')
    return {'roll_deg': math.degrees(math.atan2(right[2], up[2])),
            'pitch_deg': math.degrees(math.atan2(-back[2], horizontal))}


def pitch(capture, p):
    angles = _angles(capture)
    if abs(angles['roll_deg']) > 1e-5:
        raise ValueError('Pitch-only measurements require zero roll')
    return {'degrees': angles['pitch_deg']}


def roll_pitch(capture, p):
    if p['convention'] != 'world Z up, pitch up positive, roll about camera back':
        raise ValueError('Specify upward pitch and right-handed roll about camera back')
    return _angles(capture)


def _larger(a, b, labels):
    if abs(a-b) <= 1e-6:
        raise ValueError('Camera measurements are tied or unresolved')
    return {'choice_id': labels[0] if a > b else labels[1]}


def higher_view(capture, p):
    a, b = cameras(capture, p)
    return _larger(a[3, 2], b[3, 2], ('A', 'B'))


def closer_view(capture, p):
    if len({p[key] for key in 'ABC'}) != 3:
        raise ValueError('Use three distinct public image indices')
    a, b, c = [transform(capture.view(p[key])['camera'])[3, :3] for key in 'ABC']
    return _larger(math.dist(a, c), math.dist(a, b), ('B', 'C'))


def _matrix_choice(options, expected, count=None):
    items = dict(labeled_values(options, 'matrix options'))
    if len(items) < 2 or count and len(items) != count:
        raise ValueError('Supply distinct labeled matrix candidates')
    matrices, matching = [], []
    for key, value in items.items():
        matrix = np.asarray(value, dtype=float)
        rotation = matrix[:3, :3] if matrix.ndim == 2 else None
        if (not isinstance(key, str) or not key.strip() or matrix.shape != expected.shape
                or not np.isfinite(matrix).all()
                or not np.allclose(rotation.T @ rotation, np.eye(3), rtol=0, atol=1e-6)
                or np.linalg.det(rotation) <= 0
                or len(matrix) == 4 and not np.allclose(matrix[3], [0, 0, 0, 1], rtol=0, atol=1e-6)
                or any(np.allclose(matrix, m, rtol=0, atol=1e-6) for m in matrices)):
            raise ValueError('Candidates must be distinct proper rigid transforms with column vectors')
        matrices.append(matrix)
        if np.allclose(expected, matrix, rtol=0, atol=1e-6):
            matching.append(key)
    if len(matching) != 1:
        formula = ('R_B @ R_A.T, using the upper 3x3 blocks of the two USD row-vector camera-to-world '
                   'matrices (camera coordinates, not world-axis yaw)' if expected.shape == (3, 3)
                   else 'solve(T_B.T, T_A.T) using the two USD row-vector camera-to-world matrices')
        raise ValueError(f'Select one matching relative pose: {len(matching)} matches. Supply exactly one '
                         f'A-to-B column-vector candidate within 1e-6 per entry of {formula}.')
    return {'choice_id': matching[0]}


def transform_choice(capture, p):
    if p['calibration'] != 'USD camera to world, column vectors, metres':
        raise ValueError('Specify camera-to-world USD calibration with column vectors')
    a, b = cameras(capture, p)
    return _matrix_choice(p['transforms'], np.linalg.solve(b.T, a.T), count=4)


def rotation_choice(capture, p):
    a, b = cameras(capture, p)
    if math.dist(a[3, :3], b[3, :3]) > 1e-6:
        raise ValueError('The rotation-only camera pair must share one optical centre')
    return _matrix_choice(p['rotations'], b[:3, :3] @ a[:3, :3].T)


def _bearing(capture, index, identifier):
    view = capture.view(index)
    eye = transform(view['camera'])[3, :3]
    offset = eye - center(capture.entities(), identifier)
    if not visible(view, identifier) or math.hypot(*offset[:2]) <= 1e-6:
        raise ValueError('Use visible views away from the vertical axis of the object')
    return math.atan2(offset[0], offset[1]), eye[2]


def referenced_side(capture, p):
    if p['reference_view'] == p['target_view']:
        raise ValueError('Select two distinct views of the object')
    ref, target = [_bearing(capture, p[field], p['object'])[0] for field in ('reference_view', 'target_view')]
    return dominant_direction([math.cos(target-ref), math.sin(target-ref)],
                              (('back', 'front'), ('left', 'right')))


def orbit_order(capture, p):
    views = p['views']
    if not isinstance(views, dict) or not 3 <= len(views) <= 4 or any(
            not isinstance(key, str) or not key.strip() for key in views):
        raise ValueError('Declare three to four candidate view IDs mapped to image indices')
    reference, height = _bearing(capture, p['reference'], p['object'])
    angles = {}
    for key, index in views.items():
        angle, z = _bearing(capture, index, p['object'])
        if abs(z-height) > 1e-6:
            raise ValueError('Orbit views must share a common height')
        offset = (angle-reference) % math.tau
        if index != p['reference'] and min(offset, math.tau-offset) < 1e-6:
            raise ValueError('An additional view coincides with the reference direction')
        if any(abs(offset-previous) < 1e-6 for previous in angles.values()):
            raise ValueError('Orbit directions must be distinguishable')
        angles[key] = offset
    return {'sequence': sorted(angles, key=angles.get)}


def between(capture, p):
    if len({p[key] for key in 'ABC'}) != 3:
        raise ValueError('Select three distinct measured entities')
    entities = capture.entities()
    a, b, c = [center(entities, p[key]) for key in 'ABC']
    rule = p['between_rule']
    if isinstance(rule, dict) and set(rule) == {'strict_axis'} and rule['strict_axis'] in ('X', 'Y', 'Z'):
        axis = 'XYZ'.index(rule['strict_axis'])
        lo, hi = sorted((b[axis], c[axis]))
        return {'value': bool(lo < a[axis] < hi)}
    if not isinstance(rule, dict) or set(rule) != {'segment_epsilon_m'}:
        raise ValueError('Specify strict_axis or segment_epsilon_m')
    tolerance = rule['segment_epsilon_m']
    delta = c-b
    if (type(tolerance) not in (int, float) or not math.isfinite(tolerance)
            or tolerance < 0 or np.linalg.norm(delta) <= 1e-6):
        raise ValueError('Use distinct endpoints and a finite nonnegative tolerance')
    fraction = ((a-b) @ delta) / (delta @ delta)
    return {'value': bool(0 <= fraction <= 1 and math.dist(a, b + fraction*delta) <= tolerance)}


def bind_axis_candidates(parameters, specification):
    """Bind a displayed candidate roster to the same IDs used by native replay."""
    options = specification.get('options') or []
    if not options:
        return
    if not isinstance(options, list) or any(not isinstance(value, str) for value in options):
        raise ValueError('List each candidate as its public entity ID, optionally followed by a description')
    identifiers = [value.partition(':')[0].strip() for value in options]
    if any(not value for value in identifiers) or len(set(identifiers)) != len(identifiers):
        raise ValueError('List distinct public candidate IDs')
    # None is a response for an empty set. The anchor may appear as a distractor.
    relation = parameters.get('relation')
    anchor = relation.get('anchor') if isinstance(relation, dict) else None
    public_candidates = [value for value in identifiers if value not in ('None', anchor)]
    if not public_candidates:
        raise ValueError('Provide at least one public candidate other than the anchor')
    declared = parameters.get('candidates', public_candidates)
    if (not isinstance(declared, list) or any(not isinstance(value, str) for value in declared)
            or len(declared) != len(public_candidates) or set(declared) != set(public_candidates)):
        raise ValueError('The public options and parameters.candidates must identify the same entities')
    parameters['candidates'] = sorted(public_candidates)


def _axis_query(capture, p):
    relation = p['relation']
    if (not isinstance(relation, dict) or set(relation) != {'anchor', 'signed_axis', 'epsilon_m'}
            or relation['signed_axis'] not in ('+X', '-X', '+Y', '-Y', '+Z', '-Z')):
        raise ValueError('Declare an anchor ID, a signed world axis and epsilon_m')
    epsilon = relation['epsilon_m']
    if type(epsilon) not in (int, float) or not math.isfinite(epsilon) or epsilon < 0:
        raise ValueError('Specify a finite nonnegative separation')
    entities = capture.entities()
    view = capture.view(0)
    anchor = relation['anchor']
    targets = {row['object_id'] for row in view['objects'] if row['mask']['area_px'] > 0}
    if anchor not in targets or len(targets) < 2:
        raise ValueError('The image must contain the anchor and candidate objects')
    candidates = p.get('candidates', sorted(targets - {anchor}))
    if (not isinstance(candidates, list) or not candidates
            or any(not isinstance(value, str) for value in candidates)
            or len(set(candidates)) != len(candidates)
            or not set(candidates) <= targets - {anchor}):
        raise ValueError('Candidates must be distinct non-anchor IDs visible in the selected certified frame')
    axis = 'XYZ'.index(relation['signed_axis'][1])
    sign = 1 if relation['signed_axis'][0] == '+' else -1
    return entities, view, anchor, candidates, axis, sign, epsilon


def axis_members(capture, p):
    entities, _, anchor, candidates, axis, sign, epsilon = _axis_query(capture, p)
    origin = center(entities, anchor)[axis]
    return {'ids': sorted(key for key in candidates
                          if sign * (center(entities, key)[axis] - origin) > epsilon)}


def validate_axis_depth_observability(capture, parameters):
    """Reject a single-frame query whose displayed depth cannot support the center predicate."""
    entities, view, anchor, candidates, axis, sign, epsilon = _axis_query(capture, parameters)
    projections = center_projections(capture, 0, [anchor, *candidates])
    invalid = [row['object_id'] for row in projections if row['status'] != 'visible']
    if invalid:
        raise ValueError('The accepted RGB-D frame has no depth on the measured entity at the projected center '
                         'for: ' + ', '.join(invalid) + '. Use a compatible frame or declare a smaller visible roster.')
    samples = {row['object_id']: camera_point(capture, view, [row['pixel']['column'], row['pixel']['row']])[axis]
               for row in projections}
    origin = center(entities, anchor)[axis]
    disagree = [key for key in candidates
                if (sign * (samples[key] - samples[anchor]) > epsilon)
                != (sign * (center(entities, key)[axis] - origin) > epsilon)]
    if disagree:
        raise ValueError('The public depth samples and native centers give different spatial relations for: '
                         + ', '.join(disagree) + '. Select a view, candidate roster or threshold with stable relations.')
    return {row['object_id']: (row['pixel']['column'], row['pixel']['row']) for row in projections}


def turned_observer(capture, p):
    position = np.asarray(p['position'], dtype=float)
    if position.shape != (3,) or not np.isfinite(position).all() or any(
            type(p[key]) not in (int, float) or not math.isfinite(p[key]) for key in ('heading', 'turn')):
        raise ValueError('Use XYZ position and signed degrees clockwise from world +Y')
    angle = math.radians(p['heading'] + p['turn'])
    forward = np.array([math.sin(angle), math.cos(angle)])
    right = np.array([forward[1], -forward[0]])
    delta = (center(capture.entities(), p['target']) - position)[:2]
    return dominant_direction([forward @ delta, right @ delta],
                              (('behind', 'in front'), ('left', 'right')))


PROGRAMS = {
    'C17-T02': pitch, 'C17-T03': roll_pitch, 'C20-T02': higher_view, 'C20-T03': closer_view,
    'C21-T02': transform_choice, 'C21-T03': rotation_choice, 'C22-T02': referenced_side,
    'C22-T03': orbit_order, 'C24-T02': between, 'C24-T03': axis_members, 'C25-T03': turned_observer,
}
