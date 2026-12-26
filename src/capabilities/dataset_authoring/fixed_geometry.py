"""Measurements over accepted scene geometry, camera calibration and annotations."""
import math

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.legacy_answers import CENTER_DESCRIPTION, canonical_parameter
from capabilities.dataset_authoring.fixed_constraints import unique_choice
from capabilities.dataset_authoring.fixed_native import center, dominant_direction, entity, transform
from storage.artifacts import read


def area(capture, p):
    program = read(capture.file('program.json'))
    room, = [room for room in program['rooms'] if room['id'] == p['room']]
    inner = room['bounds']['size']
    if room.get('representation') != 'explicit_objects' or len(inner) != 3 or min(inner) <= 0:
        raise ValueError('Use a rectangular room with authored interior floor bounds')
    return {'value': inner[0] * inner[1], 'unit': 'm²'}


def limits(row):
    result = np.array([row['world_aabb'][key] for key in ('min', 'max')], dtype=float)
    if result.shape != (2, 3) or not np.isfinite(result).all() or np.any(result[1] <= result[0]):
        raise ValueError('Expected a finite positive-volume box in world metres')
    return result


def box_iou(a, b):
    b = np.asarray(b, dtype=float)
    if b.shape != (2, 3) or not np.isfinite(b).all() or np.any(b[1] <= b[0]):
        raise ValueError('Candidate must be a valid world AABB')
    overlap = float(np.prod(np.maximum(np.minimum(a[1], b[1]) - np.maximum(a[0], b[0]), 0)))
    return overlap / (float(np.prod(a[1] - a[0]) + np.prod(b[1] - b[0])) - overlap)


def category_box(capture, p):
    candidates = [row for row in capture.entities().values() if row['kind'] == p['category']]
    if len(candidates) != 1:
        raise ValueError('Use a category with exactly one target in the accepted scene')
    truth = limits(candidates[0])
    return unique_choice(p['boxes'], lambda option: box_iou(truth, option) >= .5)


def referring_entity(entities, referring):
    matched = [row for row in entities.values() if row['label'] == referring]
    if len(matched) != 1:
        raise ValueError('The public description needs one exact accepted object label')
    return matched[0]


def referring_box(capture, p):
    truth = limits(referring_entity(capture.entities(), p['referring']))
    return unique_choice(p['boxes'], lambda option: box_iou(truth, option) >= .5)


def referring_pixel(capture, p):
    view = capture.view(0)
    row = referring_entity(capture.entities(), p['referring'])
    path = row['prim_path']
    codes = {int(code) for code, prim in view['instance_info']['idToLabels'].items()
             if isinstance(prim, str) and (prim == path or prim.startswith(path + '/'))}
    if not codes:
        raise ValueError('The object needs a measured visible instance mask')
    instances = capture.array(view, 'instance')

    def matches(pixel):
        col, row = pixel
        if type(col) is not int or type(row) is not int or not 0 <= row < instances.shape[0] or not 0 <= col < instances.shape[1]:
            raise ValueError('A candidate point is outside the public image')
        return int(instances[row, col]) in codes

    return unique_choice(p['points'], matches)


def view_object(view, identifier):
    if 'objects' not in view:
        raise ValueError('The selected view lacks native visibility annotations')
    return next((row for row in view['objects'] if row['object_id'] == identifier), None)


def visible(view, identifier):
    row = view_object(view, identifier)
    return bool(row and row['mask']['area_px'] > 0)


def visibility_pair(capture, p):
    entity(capture.entities(), p['object'])
    visible_a = visible(capture.view(0), p['object'])
    visible_b = visible(capture.view(1), p['object'])
    return {'label': {(True, False): 'A', (False, True): 'B', (True, True): 'both', (False, False): 'neither'}[
        visible_a, visible_b]}


def view_visibility_set(capture, p):
    entity(capture.entities(), p['target'])
    return {'ids': sorted(identifier for identifier, index in p['viewpoints'].items()
                          if visible(capture.view(index), p['target']))}


def north_reference(capture, p):
    origin = center(capture.entities(), p['building'])
    labels = (('west', 'east'), ('south', 'north'))
    directions = []
    for index in (0, 1):
        view = capture.view(index)
        if not visible(view, p['building']):
            raise ValueError('The shared building must be visible in both public views')
        position = transform(view['camera'])[3, :3]
        directions.append(dominant_direction((position - origin)[:2], labels))
    if directions[0]['label'] != 'north':
        raise ValueError('The first public view must be from the north side')
    return directions[1]


def camera_point(capture, view, pixel):
    x, y = pixel
    if type(x) is not int or type(y) is not int or view['depth_kind'] != 'optical_axis_z_m':
        raise ValueError('Use integer pixel indices and optical-axis depths')
    depth = capture.array(view, 'depth')
    valid = capture.array(view, 'valid')
    if not 0 <= y < depth.shape[0] or not 0 <= x < depth.shape[1] or not valid[y, x]:
        raise ValueError('The reference point needs a valid depth')
    z = float(depth[y, x])
    if not math.isfinite(z) or z <= 0:
        raise ValueError('Depth must be finite and positive')
    offset = view['camera']['pixel_center_offset_px']
    ray = np.linalg.solve(view['camera']['K'], [x + offset[0], y + offset[1], 1])
    camera = transform(view['camera'])
    return (ray * [z, -z, -z]) @ camera[:3, :3] + camera[3, :3]


def match_surface_point(capture, p):
    a, b = capture.view(0), capture.view(1)
    point = camera_point(capture, a, p['point'])
    matrix = transform(b['camera'])
    x, y, z_back = matrix[:3, :3] @ (point - matrix[3, :3])
    z = -z_back
    if z <= 0:
        raise ValueError('Reference surface projects behind the second camera')
    pixel = np.asarray(b['camera']['K']) @ [x / z, -y / z, 1]
    pixel = pixel[:2] - b['camera']['pixel_center_offset_px']
    tolerance_m = .01

    def matches(option):
        if math.dist(pixel, option) > 1.5:
            return False
        return math.dist(camera_point(capture, b, option), point) <= tolerance_m

    return unique_choice(p['markers'], matches)


def choose_description(capture, p):
    entities = capture.entities()
    delta = center(entities, p['A']) - center(entities, p['B'])
    relation = dominant_direction(delta, (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))['label']
    return unique_choice(p['descriptions'], lambda value: value == relation)


def displacement_after_yaw(capture, p):
    view = capture.view(0)
    entities = capture.entities()
    vector = transform(view['camera'])[:3, :3] @ (
        center(entities, p['A']) - center(entities, p['B']))
    yaw = math.radians(p['turn'])
    # A positive turn rotates the camera right about its up axis.
    updated_x = math.cos(yaw) * vector[0] + math.sin(yaw) * vector[2]
    if abs(updated_x) < 1e-6:
        raise ValueError('Target is on the new view’s left/right boundary')
    return {'label': 'right' if updated_x > 0 else 'left'}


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


def detections(capture, p):
    classes = set(p['classes'])
    entities = capture.entities()
    if 'class_dictionary' in p:
        dictionary = p['class_dictionary']
        if not isinstance(dictionary, dict) or not dictionary:
            raise ValueError('Detection needs a nonempty frozen class dictionary')
        labels = {}
        for entry in dictionary.values():
            if not isinstance(entry, dict):
                raise ValueError('Each detection dictionary entry must identify an entity and its class')
            identifier, label = entry.get('entity_id'), entry.get('class')
            if not isinstance(identifier, str) or identifier not in entities or identifier in labels:
                raise ValueError('Each detection dictionary entity must identify a unique accepted object')
            if not isinstance(label, str) or not label.strip():
                raise ValueError('A detection class label must be a nonempty string')
            labels[identifier] = label
    else:
        labels = {identifier: obj['kind'] for identifier, obj in entities.items()}

    scope = p.get('detection_scope', 'scene')
    if scope not in ('scene', 'visible_in_rgbd'):
        raise ValueError('Specify a supported 3D detection scope')
    if scope == 'visible_in_rgbd':
        if not capture.media:
            raise ValueError('Visible RGB-D detection needs native observations')
        observed = set()
        for index in range(len(capture.media)):
            view = capture.view(index)
            if 'objects' not in view:
                raise ValueError('Visible RGB-D detection needs certified instance visibility')
            observed.update(obj['object_id'] for obj in view['objects'] if obj['mask']['area_px'] > 0)
        labels = {identifier: label for identifier, label in labels.items() if identifier in observed}

    detections = []
    for identifier, label in sorted(labels.items()):
        if label in classes:
            low, high = limits(entities[identifier])
            detections.append({'center': ((low + high) / 2).tolist(), 'size': (high - low).tolist(),
                               'class': label, 'confidence': 1.0})
    return {'detections': detections}


def includes_pixel(polygon, pixel):
    inside = False
    x, y = pixel
    for index, a in enumerate(polygon):
        ax, ay = a
        bx, by = polygon[(index + 1) % len(polygon)]
        area = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
        if (abs(area) <= 1e-9 and min(ax, bx) <= x <= max(ax, bx)
                and min(ay, by) <= y <= max(ay, by)):
            return True
        if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
            inside = not inside
    return inside


def region_members(capture, p):
    view = capture.view(0)
    polygon = np.asarray(p['region'], dtype=float)
    if (polygon.ndim != 2 or polygon.shape[1] != 2 or polygon.shape[0] < 3
            or not np.isfinite(polygon).all()):
        raise ValueError('The public image region must be a finite polygon')
    camera = view['camera']
    matrix = transform(camera)
    entities = capture.entities()
    members = []
    for identifier in entities:
        if not visible(view, identifier):
            continue
        x, y, z_back = matrix[:3, :3] @ (center(entities, identifier) - matrix[3, :3])
        if z_back >= 0:
            continue
        pixel = (np.asarray(camera['K']) @ [x / -z_back, y / z_back, 1])[:2] - camera['pixel_center_offset_px']
        if includes_pixel(polygon, pixel):
            members.append(identifier)
    return {'ids': sorted(members)}


def cuboid_overlap(capture, p):
    entities = capture.entities()
    boxes = []
    for key in ('A', 'B'):
        row = entity(entities, p[key])
        parts = row['geometry_parts']['parts']
        basis = np.asarray(row['world_transform'])[:3, :3]
        if (len(parts) != 1 or parts[0]['shape'] != 'box' or any(parts[0]['rotation_deg_xyz'])
                or not np.allclose(basis, np.diag(np.diag(basis)), atol=1e-9)):
            raise ValueError('This replay requires two world-axis-aligned solid box primitives')
        boxes.append(limits(row))
    a, b = boxes
    return {'value': bool(np.all(np.minimum(a[1], b[1]) - np.maximum(a[0], b[0]) > 1e-9))}


def instance_mask(capture, view, prim_path):
    codes = [int(code) for code, prim in view['instance_info']['idToLabels'].items()
             if isinstance(prim, str) and (prim == prim_path or prim.startswith(prim_path + '/'))]
    if not codes:
        raise ValueError('The displayed image has no instance samples for the requested prim')
    return np.isin(capture.array(view, 'instance'), codes)


def facade(capture, view, prim_path):
    surface = capture.array(view, 'normal_world')[instance_mask(capture, view, prim_path)]
    if surface.ndim != 2 or surface.shape[1] != 3 or not len(surface):
        raise ValueError('The view needs accepted per-pixel world normals for the building')
    axis = np.argmax(np.abs(surface), axis=1)
    normal = surface[np.arange(len(surface)), axis]
    upright = (axis < 2) & (np.abs(normal) > .99)
    if not upright.any():
        raise ValueError('No vertical facade is visible')
    votes = np.bincount(2 * axis[upright] + (normal[upright] > 0), minlength=4)
    winner = int(np.argmax(votes))
    if votes[winner] / len(surface) < .65:
        raise ValueError('No single visible facade occupies the required area')
    return winner


def same_facade(capture, p):
    row = entity(capture.entities(), p['building'])
    box = row['geometry_parts']['parts']
    if len(box) != 1 or box[0]['shape'] != 'box':
        raise ValueError('The planar facet binding requires one rectangular building envelope')
    basis = np.asarray(row['world_transform'])[:3, :3]
    if not np.allclose(basis, np.diag(np.diag(basis)), atol=1e-9):
        raise ValueError('The rectangular envelope must align with declared world axes')
    views = [capture.view(i) for i in (0, 1)]
    first, second = [facade(capture, view, row['prim_path']) for view in views]
    return {'value': first == second}


def intrinsic_side(capture, p):
    row = entity(capture.entities(), p['object'])
    stage_file = capture.file('scene.usdc')
    from pxr import Usd

    stage = Usd.Stage.Open(str(stage_file))
    prim = stage.GetPrimAtPath(row['prim_path'])
    if not prim:
        raise ValueError('The accepted USD does not contain the target prim')
    forward = prim.GetAttribute('benchforge:frontAxis').Get()
    if forward is None:
        raise ValueError('The accepted asset needs an authored semantic front axis')
    forward = np.asarray(forward, dtype=float)
    if forward.shape != (3,) or not np.isfinite(forward).all() or not np.linalg.norm(forward[:2]):
        raise ValueError('The target front axis must be a finite horizontal vector')
    basis = np.asarray(row['world_transform'])[:3, :3]
    forward_world = (forward @ basis)[:2]
    forward_world /= np.linalg.norm(forward_world)
    right_world = np.array([forward_world[1], -forward_world[0]])
    view = capture.view(0)
    if not visible(view, p['object']):
        raise ValueError('Object orientation requires a public visible target')
    eye = transform(view['camera'])[3, :3]
    offset = (eye - center(capture.entities(), p['object']))[:2]
    return dominant_direction([offset @ forward_world, offset @ right_world],
                              (('back', 'front'), ('left', 'right')))


def handle_point(capture, p):
    # The USD relationship identifies the accepted operational handle, which
    # can be a separate submesh inside a larger articulated object.
    from pxr import Usd

    row = entity(capture.entities(), p['object'])
    stage = Usd.Stage.Open(str(capture.file('scene.usdc')))
    prim = stage.GetPrimAtPath(row['prim_path'])
    if not prim:
        raise ValueError('The accepted USD does not contain the articulated object')
    relation = prim.GetRelationship('benchforge:pullHandle')
    handles = relation.GetTargets() if relation else []
    if len(handles) != 1 or not stage.GetPrimAtPath(handles[0]):
        raise ValueError('An accepted pull-handle prim is required')
    width = prim.GetAttribute('benchforge:pullHandleWidthM').Get()
    if width is None or not 0 < width <= p['tool']['jaw_opening_m']:
        raise ValueError('Use a tool that can contact and grasp the accepted handle')
    mask = instance_mask(capture, capture.view(0), str(handles[0]))
    points = np.argwhere(mask)
    if len(points) < 9:
        raise ValueError('The handle is insufficiently visible in the public image')
    target = points[np.argmin(np.sum((points - points.mean(axis=0))**2, axis=1))]
    return {'point': [int(target[1]), int(target[0])]}


def structured_detections(capture, p):
    classes = {canonical_parameter(name) for name in p['classes']}
    entities = capture.entities()
    result = []
    for identifier, row in sorted(entities.items()):
        if row['kind'] not in classes:
            continue
        low, high = limits(row)
        position = (low + high) / 2
        result.append({'id': identifier, 'box3d': {'center': position.tolist(), 'size': (high - low).tolist()},
                       'description': CENTER_DESCRIPTION.format(*position)})
    return {'objects': result}


def spatial_text(capture, p):
    return {'text': choose_relation(capture, p)}


def choose_relation(capture, p):
    if p['frame'] not in (f'{historic.world}XYZ', 'world XYZ'):
        raise ValueError('Use the world XYZ referential convention')
    view = capture.view(0)
    if not all(visible(view, p[key]) for key in ('A', 'B')):
        raise ValueError('Both described objects must be identified in the public observation')
    entities = capture.entities()
    delta = center(entities, p['A']) - center(entities, p['B'])
    return dominant_direction(delta, (('left', 'right'), ('behind', 'in front'), ('below', 'above')))['label']


def cognitive_map(capture, p):
    spec = p['grid_spec']
    lower = np.asarray(spec['origin_xy_m'], dtype=float)
    size = spec['cell_m']
    floor = spec['floor_z_m']
    if lower.shape != (2,) or not np.isfinite([*lower, size, floor]).all() or not size > 0:
        raise ValueError('The map needs finite XY origin, floor height and positive square cell size')
    grid = [['unknown'] * 10 for _ in range(10)]
    observed_ids = set()
    entities = capture.entities()
    if not capture.media:
        raise ValueError('The cognitive map needs public calibrated depth views')
    for index in range(len(capture.media)):
        view = capture.view(index)
        if view['depth_kind'] != 'optical_axis_z_m':
            raise ValueError('The map requires calibrated optical-axis depth')
        depth, valid = (capture.array(view, channel) for channel in ('depth', 'valid'))
        rows, cols = np.nonzero(valid & np.isfinite(depth) & (depth > 0))
        depth_m = depth[rows, cols]
        camera = view['camera']
        offset = camera['pixel_center_offset_px']
        pixels = np.array([cols + offset[0], rows + offset[1], np.ones_like(cols)])
        rays = np.linalg.solve(camera['K'], pixels).T
        pose = transform(camera)
        points = (rays * depth_m[:, None] * [1, -1, -1]) @ pose[:3, :3] + pose[3, :3]
        cells = np.floor((points[:, :2] - lower) / size).astype(int)
        valid_cells = np.logical_and(cells >= 0, cells < 10).all(axis=1)
        for within, status in ((np.abs(points[:, 2] - floor) < .02, 'free'),
                               ((points[:, 2] > floor + .02) & (points[:, 2] < floor + 1.8), 'occupied')):
            for x, y in np.unique(cells[within & valid_cells], axis=0):
                if grid[y][x] != 'occupied':
                    grid[y][x] = status
        observed_ids.update(identifier for identifier in entities if visible(view, identifier))
    objects = {}
    for identifier in sorted(observed_ids):
        element = entity(entities, identifier)
        if element['kind'] not in spec['object_kinds']:
            continue
        x, y = np.floor((center(entities, identifier)[:2] - lower) / size).astype(int)
        if 0 <= x < 10 and 0 <= y < 10:
            objects[identifier] = [int(y), int(x)]
    return {'grid': grid, 'objects': objects}


def grasp_clearance(capture, p):
    from capabilities.dataset_authoring.fixed_constraints import segment_intersects

    entities = capture.entities()
    object_id = p['object']
    target = entity(entities, object_id)
    bounds = limits(target)
    grip = p['gripper']
    max_opening, min_opening = grip['max_jaw_m'], grip['min_jaw_m']
    pad_half = np.asarray(grip['pad_size_m'], dtype=float) / 2
    if pad_half.shape != (3,) or np.any(pad_half <= 0) or not 0 <= min_opening < max_opening:
        raise ValueError('Use a parallel gripper with positive pad dimensions and valid jaw limits')
    if not target['geometry_parts']['parts'] or len(target['geometry_parts']['parts']) != 1 or target['kind'] != 'box':
        raise ValueError('The geometric grasp binding requires an accepted solid axis-aligned cuboid')
    transform3 = np.asarray(target['world_transform'])[:3, :3]
    if not np.allclose(transform3, np.diag(np.diag(transform3)), atol=1e-9):
        raise ValueError('Grasp jaw axis and the box contact faces must align with world axes')
    if not min_opening < bounds[1, 0] - bounds[0, 0] < max_opening:
        raise ValueError('The declared tool cannot grasp the target width')
    obstacles = [limits(row) for identifier, row in entities.items() if identifier != object_id]
    center_xyz = bounds.mean(axis=0)

    def feasible(pose):
        start, end = (np.asarray(pose[key], dtype=float) for key in ('approach_origin_m', 'contact_center_m'))
        if (start.shape != (3,) or end.shape != (3,) or not np.isfinite([start, end]).all()
                or abs(end[0] - center_xyz[0]) > 1e-6 or not np.allclose(start[:2], end[:2], atol=1e-8)
                or start[2] <= end[2] or np.any(end[1:] <= bounds[0, 1:]) or np.any(end[1:] >= bounds[1, 1:])):
            return False
        half_gap = max_opening / 2 + pad_half[0]
        close_gap = (bounds[1, 0] - bounds[0, 0]) / 2 + pad_half[0]
        for sign in (-1, 1):
            offset = np.array([sign * half_gap, 0, 0])
            closed_offset = np.array([sign * close_gap, 0, 0])
            for obstacle in obstacles:
                expanded = (obstacle[0] - pad_half, obstacle[1] + pad_half)
                if (segment_intersects(start + offset, end + offset, expanded)
                        or segment_intersects(end + offset, end + closed_offset, expanded)):
                    return False
        return True

    return unique_choice(p['poses'], feasible)


PROGRAMS = {
    'C62-T01': grasp_clearance,
    'C29-T01': cognitive_map,
    'C19-T03': intrinsic_side,
    'C23-T01': same_facade,
    'C30-T01': handle_point,
    'C67-T01': structured_detections,
    'P003-T01': spatial_text,
    'C08-T01': area,
    'C12-T01': category_box,
    'C13-T01': referring_box,
    'C14-T01': referring_pixel,
    'C22-T01': north_reference,
    'C27-T01': match_surface_point,
    'C28-T03': visibility_pair,
    'C32-T01': choose_description,
    'C55-T01': displacement_after_yaw,
    'C63-T03': view_visibility_set,
    'C65-T03': primitive_class,
    'C66-T01': detections,
    'C68-T01': region_members,
    'C69-T01': cuboid_overlap,
}
