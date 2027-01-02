"""Quasistatic antipodal soft-finger tests on an axis-aligned Cartesian gantry."""
import math

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.native_primitives import limits, visible
from capabilities.dataset_authoring.route_graph import labeled_values, segment_intersects


def positive(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
        raise ValueError('Require finite positive physical parameters')
    return value


def _xyz(value):
    vector = np.asarray(value, dtype=float)
    if vector.shape != (3,) or not np.isfinite(vector).all():
        raise ValueError('Specify finite Cartesian coordinates in metres')
    return vector


def _check_pose(pose, rig, bounds, obstacles, loads):
    start = _xyz(pose['approach_origin_m'])
    end = _xyz(pose['contact_center_m'])
    offset = np.array([0., 0., positive(rig['lift_m'])])
    center = bounds.mean(axis=0)
    half = (bounds[1] - bounds[0]) / 2
    pad = _xyz(rig['pad_size_m']) / 2
    opening = positive(rig['max_jaw_m'])
    if (np.any(pad <= 0) or not 0 <= rig['min_jaw_m'] < 2 * half[0] < opening
            or rig['axes'] != 'world XYZ gantry, jaws +/-X, approach -Z'
            or rig['contact_normals'] != [[1, 0, 0], [-1, 0, 0]]):
        raise ValueError('Require an antipodal parallel-jaw rig with explicit inward normals')
    # For orthogonal prismatic axes the inverse solution equals the world coordinates.
    lower, upper = map(_xyz, rig['joint_limits_m'])
    if np.any(lower >= upper):
        raise ValueError('Require ordered gantry travel limits')
    if (not np.allclose(start[:2], end[:2], atol=1e-8, rtol=0) or start[2] <= bounds[1, 2] + pad[2]
            or abs(end[0] - center[0]) > 1e-8 or np.any(abs(end[1:] - center[1:]) + pad[1:] > half[1:])
            or any(np.any(q < lower) or np.any(q > upper) for q in (start, end, end + offset))):
        return False
    for lo, hi in obstacles:
        # Initial support contact below the target separates on upward motion.
        if hi[2] > bounds[0, 2] and segment_intersects(center, center + offset, (lo - half, hi + half)):
            return False
        inflated = lo - pad, hi + pad
        for sign in (-1, 1):
            opened = np.array([sign * (opening / 2 + pad[0]), 0., 0.])
            closed = np.array([sign * (half[0] + pad[0]), 0., 0.])
            if (segment_intersects(start + opened, end + opened, inflated)
                    or segment_intersects(end + opened, end + closed, inflated)
                    or segment_intersects(end + closed, end + closed + offset, inflated)):
                return False
    # Uniform box, equal normal preload. Opposing soft fingers span all six
    # wrench components. Each supports half the vertical force and half the
    # compensating torque about X. Test the interior of its friction ellipse.
    capacity = positive(rig['friction']) * positive(rig['normal_force_per_pad_N'])
    radius = positive(rig['torsional_radius_m'])
    if radius > min(pad[1:]):
        raise ValueError('Effective torsional radius exceeds the pad footprint')
    mass = positive(rig['mass_kg'])
    ratios = []
    for acceleration in loads:
        force = mass * (9.81 + acceleration) / 2
        moment = force * (end[1] - center[1])
        ratios.append(math.hypot(force / capacity, moment / (capacity * radius)))
    if any(abs(ratio - 1) < 1e-6 for ratio in ratios):
        raise ValueError('Candidate lies on an ambiguous slip boundary')
    return max(ratios) < 1


def _admissible(capture, target, rig, candidates, test):
    options = list(labeled_values(candidates, 'Grasp options'))
    if len(options) < 2 or any(not isinstance(key, str) or not key.strip() for key, _ in options):
        raise ValueError('Use at least two distinct public grasp IDs')
    public = (capture.record.get('question_spec') or {}).get('options')
    if public is not None:
        declared = [text.replace(historic.colon, ':', 1).partition(':')[0].strip() for text in public]
        if sorted(declared) != sorted(key for key, _ in options):
            raise ValueError('Grasp candidate IDs must exactly match the public choices')
    if rig.get('object', target) != target:
        raise ValueError('The physics and pose task must identify the same target')
    entities = capture.entities()
    row = entities[target]
    geometry = row['geometry_parts']
    if (geometry['source'] != 'executed_primitive_construction' or len(geometry['parts']) != 1
            or geometry['parts'][0]['shape'] != 'box' or geometry['parts'][0]['rotation_deg_xyz'] != [0, 0, 0]
            or not np.allclose(np.asarray(row['world_transform'])[:3, :3], np.eye(3), atol=1e-8, rtol=0)
            or not any(visible(capture.view(index), target) for index in range(len(capture.media)))):
        raise ValueError('Use a visible unrotated solid cuboid')
    bounds = limits(row)
    if not np.allclose(bounds[1] - bounds[0], _xyz(rig['size_m']), atol=1e-7, rtol=0):
        raise ValueError('Declared dimensions disagree with the accepted cuboid')
    if not np.allclose(bounds.mean(axis=0), _xyz(rig['center_m']), atol=1e-7, rtol=0):
        raise ValueError('Declared center disagrees with the accepted cuboid')
    if test != {'model': 'uniform box, soft-finger friction ellipse', 'vertical_acceleration_m_s2': [0, 1, 2]}:
        raise ValueError('Freeze the hold and two acceleration trials before choosing a grasp')
    obstacles = [limits(entity) for key, entity in entities.items() if key != target]
    matches = [key for key, pose in options
               if _check_pose(pose, rig, bounds, obstacles, test['vertical_acceleration_m_s2'])]
    if len(matches) == len(options):
        raise ValueError('Include at least one physically invalid alternative')
    return matches


def contact_stability(capture, p):
    rig = p['physics']
    choices = _admissible(capture, rig['object'], rig, p['contacts'], p['stability_test'])
    if len(choices) != 1:
        raise ValueError('Contact tests must uniquely determine a candidate')
    return {'choice_id': choices[0]}


def reachable_poses(capture, p):
    scene = p['scene']
    choices = _admissible(capture, p['object'], scene['physics'], p['poses'], scene['stability_test'])
    if not choices:
        raise ValueError('Require at least one reachable collision-free stable grasp')
    return {'choice_id': choices}
