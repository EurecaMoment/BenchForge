"""Primitives and visibility from accepted native geometry."""
from itertools import combinations
import math

import numpy as np

from capabilities.dataset_authoring.fixed_native import entity
from capabilities.dataset_authoring.legacy_answers import canonical_parameter

def limits(row):
    result = np.array([row['world_aabb'][key] for key in ('min', 'max')], dtype=float)
    if result.shape != (2, 3) or not np.isfinite(result).all() or np.any(result[1] <= result[0]):
        raise ValueError('Expected a finite positive-volume box in world metres')
    return result


def view_object(view, identifier):
    if 'objects' not in view:
        raise ValueError('The selected view lacks native visibility annotations')
    return next((row for row in view['objects'] if row['object_id'] == identifier), None)


def visible(view, identifier):
    row = view_object(view, identifier)
    return bool(row and row['mask']['area_px'] > 0)


def visible_targets(capture, targets, indices):
    """Resolve the visible domain only for measurements that require seeing the target."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError

    views = [capture.view(index) for index in indices]
    available = [name for name in targets if any(visible(view, name) for view in views)]
    if not available:
        raise EvidenceDependencyError(
            'No eligible target is visible in the required public view(s). Bind another approved view '
            'or acquire one showing a compatible target: ' + ', '.join(targets[:6]),
            'public_view_binding', target_ids=targets[:6], checked_views=len(views))
    return available


def primitive_class(capture, p):
    row = entity(capture.entities(), p['object'])
    supplied = row['geometry_parts']
    if supplied['source'] != 'executed_primitive_construction' or len(supplied['parts']) != 1:
        raise ValueError('Use a single analytic primitive')
    part = supplied['parts'][0]
    label = part['shape'] if part['shape'] in ('sphere', 'cylinder', 'cone') else None
    if part['shape'] == 'box':
        sizes = part['size']
        label = 'cube' if math.isclose(max(sizes), min(sizes), abs_tol=1e-8) else 'cuboid'
    if label is None or label not in [canonical_parameter(name) for name in p['classes']]:
        raise ValueError('The accepted primitive must belong to the declared label set')
    return {'label': label}


def axis_aligned_solid_box(row):
    """Measure a single settled world-axis-aligned native box."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError

    parts = (row.get('geometry_parts') or {}).get('parts') or []
    basis = np.asarray(row['world_transform'], dtype=float)[:3, :3]
    if (len(parts) != 1 or parts[0]['shape'] != 'box' or any(parts[0]['rotation_deg_xyz'])
            or basis.shape != (3, 3) or not np.isfinite(basis).all()
            or not np.allclose(basis, np.diag(np.diag(basis)), atol=1e-9)):
        raise EvidenceDependencyError('The selected entity must be a world-axis-aligned solid box primitive',
                                      'native_entity_geometry', geometry='world_axis_aligned_box',
                                      entity_id=row.get('id'))
    return limits(row)


def solid_box_targets(capture, roles, parameters):
    """Confirm the geometry domain using the same primitive test as the native program."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, ParameterError

    entities = capture.entities()
    required = len(roles)
    available = []
    for identifier in entities:
        try:
            axis_aligned_solid_box(entity(entities, identifier))
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        available.append(identifier)
    if len(available) < required:
        raise EvidenceDependencyError(
            f'Need {required} world-axis-aligned solid box primitives. Choose a compatible scene or '
            'measure another property within the contract.', 'native_entity_geometry',
            geometry='world_axis_aligned_box', required=required, available=len(available))
    for key in roles:
        supplied = parameters.get(key)
        if isinstance(supplied, dict):
            supplied = supplied.get('id')
        if supplied is not None and supplied not in available:
            raise ParameterError(key, 'Select a measured solid box from: ' + ', '.join(available[:12]),
                                 candidates=available[:12], actual=supplied)
    if required == 2 and 'A' in parameters and parameters['A'] == parameters.get('B'):
        raise ParameterError('B', 'Use two distinct solid boxes.')
    return available


def certified_surface_box(entity_row):
    if (entity_row.get('geometry_parts') or {}).get('source') != 'executed_primitive_construction':
        raise ValueError('No certified solid geometry')
    return axis_aligned_solid_box(entity_row)


def surface_capture(record, base, receipt):
    """Resolve the physical source without falling through to a sphere model."""
    if not receipt.get('source_directory'):
        return None
    from capabilities.dataset_authoring.fixed_native import Capture

    capture = Capture(record, base, receipt)
    evidence = capture.root / 'evidence.json'
    if record['provenance'].get('native_episode_id') or any(capture.references):
        raise ValueError('Surface distance requires a static accepted capture with certified solid geometry. '
                         'Select a static view or another supported distance measurement.')
    if evidence in capture.approved:
        return capture
    if any(path.parent == capture.root for path in capture.media):
        raise ValueError('This static camera capture has no accepted native entity geometry. '
                         'Use a compatible accepted capture or select another supported distance measurement.')
    return None


def verify_surface_domain(capture, parameters):
    """Check whether the accepted geometry can support the selected measurement."""
    entities = capture.entities()
    named = {role: parameters[role] for role in ('A', 'B') if role in parameters}
    if any(not isinstance(target, str) or not target for target in named.values()):
        raise ValueError('Specify accepted entity IDs for the surface distance')
    if len(set(named.values())) != len(named):
        raise ValueError('Specify two distinct accepted entity IDs for the surface distance')
    boxes = {}
    for role, target in named.items():
        if target not in entities:
            raise ValueError(f'Surface distance target {target!r} is absent from the accepted scene')
        try:
            boxes[role] = certified_surface_box(entity(entities, target))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f'Surface distance target {target!r} needs one certified world-axis-aligned solid box. '
                             'A bounding box around a mesh is insufficient to measure its surface.') from error
    if len(boxes) < 2 and next(certified_surface_pairs(entities, next(iter(named.values()), None)), None) is None:
        raise ValueError('The accepted scene lacks two certified nonpenetrating world-axis-aligned solid boxes '
                         'for the declared targets. Select compatible targets or another distance measurement.')
    return boxes


def _surface_overlap(first, second):
    return np.minimum(first[1], second[1]) - np.maximum(first[0], second[0])


def certified_surface_pairs(entities, target=None):
    """Enumerate certified nonpenetrating pairs, optionally keeping one target fixed."""
    boxes = {}
    for identifier, row in entities.items():
        try:
            boxes[identifier] = certified_surface_box(row)
        except (KeyError, TypeError, ValueError):
            continue
    if target is None:
        pairs = combinations(sorted(boxes), 2)
    elif target in boxes:
        pairs = ((target, other) for other in sorted(boxes) if other != target)
    else:
        return
    for first, second in pairs:
        if not np.all(_surface_overlap(boxes[first], boxes[second]) > 0):
            yield first, second


def solid_box_surface_gap(capture, parameters):
    """Measure exact separation of two certified static box surfaces."""
    boxes = verify_surface_domain(capture, parameters)
    if len(boxes) != 2:
        raise ValueError('Specify two distinct accepted entity IDs for the surface distance')
    overlap = _surface_overlap(boxes['A'], boxes['B'])
    if np.all(overlap > 0):
        raise ValueError('Surface distance excludes penetrating solids')
    return {'value': math.hypot(*np.maximum(-overlap, 0)), 'unit': 'm'}
