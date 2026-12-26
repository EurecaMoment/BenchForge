"""Resolve directed support paths and report the evidence for each native hop."""

from capabilities.scene_authoring.geometry.relations import supported_by_native_parts, supported_by_parts
import numpy as np


def support_path(objects, source, target):
    """Follow declared support without crossing a mount or merging branches at ground."""
    path, seen = [source], {source}
    while path[-1] in objects:
        obj = objects[path[-1]]
        metadata = obj.get('metadata')
        mount = metadata.get('spatial_attachment') if isinstance(metadata, dict) else None
        parent = obj.get('support')
        if mount and not (mount.get('target') == parent and mount.get('axis') == 2
                          and mount.get('object_face') == 'min' and mount.get('target_face') == 'max'):
            break
        if not parent or parent in seen:
            break
        path.append(parent)
        if parent == target or parent == 'ground':
            break
        seen.add(parent)
    return path


def relation_requires_measurement(relation):
    return relation.get('purpose') == 'measurement' or relation.get('requires_measurement') is True or any(
        key.endswith(('_distance_m', '_clearance_m', '_tolerance_m', '_gap_m'))
        or key in {'distance_m', 'clearance_m', 'tolerance_m', 'gap_m'}
        for key in relation
    )


def separated_support_bounds(child, parent):
    """Return a lower bound on separation when AABBs exceed the contact tolerance."""
    lo, hi = child
    other_lo, other_hi = parent
    gap = max(max(lo[i], other_lo[i]) - min(hi[i], other_hi[i]) for i in range(3))
    return gap if gap > .04 + 1e-9 else None


def measured_mesh_support(child, parent, entities, measurement):
    """Use pose-bound native triangle measurements without treating an envelope as a surface."""
    if (measurement.get('source') != 'native_flattened_collision_triangles'
            or measurement.get('passed') is not True
            or measurement.get('child') != child or measurement.get('support') != parent
            or measurement.get('child_prim_path') != entities[child].get('prim_path')
            or measurement.get('support_prim_path') != entities[parent].get('prim_path')
            or not measurement.get('child_collision_paths') or not measurement.get('support_collision_paths')):
        return False
    for role, identity in (('child', child), ('support', parent)):
        if measurement.get(role + '_world_transform') != entities[identity].get('world_transform'):
            return False
    try:
        near = measurement['near_contact_samples']
        points = np.asarray([row['child_point_m'] for row in near], dtype=float)
        support = np.asarray([row['support_point_m'] for row in near], dtype=float)
        distances = np.asarray([row['vertical_gap_m'] for row in near], dtype=float)
        tolerance = float(measurement['contact_tolerance_m'])
        touch = float(measurement['touch_tolerance_m'])
        if (len(points) < 3 or points.shape != support.shape or points.shape[1] != 3
                or not np.isfinite([points, support]).all() or not np.isfinite(distances).all()
                or not 0 < tolerance <= .04 or not 0 < touch <= .004
                or np.any(distances < -touch) or np.any(distances > tolerance)
                or np.min(np.abs(distances)) > touch
                or not np.allclose(points[:, :2], support[:, :2], rtol=0, atol=1.e-8)
                or not np.allclose(points[:, 2] - support[:, 2], distances, rtol=0, atol=1.e-8)):
            return False
        offsets = points[:, :2] - points[0, :2]
        doubled_area = np.abs(offsets[:, 0, None] * offsets[:, 1]
                              - offsets[:, 1, None] * offsets[:, 0])
        return bool(np.max(doubled_area) > 2.e-8)
    except (KeyError, ValueError, TypeError, IndexError):
        return False


def native_support(child, parent, boxes, entities, executed_parts, *, declared_parent=None):
    """Distinguish native top-face evidence, insufficient bounds, and a measured gap."""
    if child not in boxes or (parent != 'ground' and parent not in boxes):
        return None, 'native support evidence is missing'
    lo, hi = boxes[child]
    if parent == 'ground':
        if abs(lo[2]) <= .04:
            return True, 'native bounds at nominal ground'
        return None, 'native bounds differ from nominal ground Z=0; check the actual floor and visible contact'
    measurement = entities[child].get('support_measurement')
    if measurement and measured_mesh_support(child, parent, entities, measurement):
        return True, 'native collision triangles and settled mesh samples verify contact'
    if executed_parts.get(parent) and supported_by_native_parts((lo, hi), entities[parent]):
        return True, 'native bounds match an executed primitive support surface'
    if (declared_parent and declared_parent.get('kind') == 'box'
            and declared_parent.get('dynamic') is False
            and abs(float(declared_parent.get('yaw_deg', 0)) / 90
                    - round(float(declared_parent.get('yaw_deg', 0)) / 90)) <= 1.e-8
            and not entities[parent].get('geometry_parts')
            and supported_by_parts((lo, hi), [boxes[parent]])):
        return True, 'captured bounds match the declared static axis-aligned solid box'
    if separated_support_bounds((lo, hi), boxes[parent]) is not None:
        return False, 'a measured gap separates the object from its declared support'
    return None, 'native bounds do not verify this support; inspect actual contact in the captured views'


def support_check(objects, source, target, states):
    """Confirm a transitive relation only when the target and each measured hop agree."""
    path = support_path(objects, source, target)
    hops = [{'source': child, 'target': parent, 'passed': states.get((child, parent))}
            for child, parent in zip(path, path[1:])]
    reaches_target = len(path) > 1 and path[-1] == target
    if any(hop['passed'] is False for hop in hops):
        return False, hops
    if reaches_target and all(hop['passed'] is True for hop in hops):
        return True, hops
    return None, hops


def visual_relation_indices(brief, native_checks):
    """Use the same visual relation coverage in the prompt and the acceptance gate."""
    unconfirmed = {row['index'] for row in native_checks if row.get('visual_check_required')}
    return {i for i, row in enumerate(brief['relations'])
            if row['type'] not in {'supported_by', 'mounted_to'} or i in unconfirmed}
