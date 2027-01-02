"""Measurements over accepted scene geometry, camera calibration and annotations."""
from collections import Counter
import math
import re

import numpy as np

from capabilities import legacy_input as historic
from capabilities.task_catalog.measurement_roles import SOLID_RELATION_PROGRAM
from capabilities.dataset_authoring.evidence_dependency import ParameterError
from capabilities.dataset_authoring.legacy_answers import CENTER_DESCRIPTION, canonical_parameter
from capabilities.dataset_authoring.fixed_constraints import labeled_values, unique_choice
from capabilities.dataset_authoring.fixed_native import (
    camera_point, center, dominant_direction, entity, instance_mask, transform,
)
from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box, limits, primitive_class, visible
from capabilities.dataset_authoring.stock_scene_variants import multiview_primitive, projected_intersection, solid_relation
from capabilities.dataset_authoring.stock_calibrated_views import PROGRAMS as CALIBRATED_PROGRAMS
from capabilities.dataset_authoring.stock_depth import PROGRAMS as DEPTH_PROGRAMS
from capabilities.dataset_authoring.stock_visibility_variants import PROGRAMS as VISIBILITY_PROGRAMS
from capabilities.dataset_authoring.stock_description_variants import PROGRAMS as DESCRIPTION_PROGRAMS
from capabilities.dataset_authoring.stock_metric_spans import PROGRAMS as SPAN_PROGRAMS
from capabilities.dataset_authoring.stock_anatomy import PROGRAMS as ANATOMY_PROGRAMS
from capabilities.dataset_authoring.stock_control_contacts import PROGRAMS as CONTACT_PROGRAMS
from capabilities.dataset_authoring.stock_object_views import PROGRAMS as OBJECT_PROGRAMS
from capabilities.dataset_authoring.soft_grasp import contact_stability, reachable_poses
from capabilities.dataset_authoring.sparse_detections import sparse_detections
from storage.artifacts import read


def area(capture, p):
    program = read(capture.file('program.json'))
    room, = [room for room in program['rooms'] if room['id'] == p['room']]
    inner = room['bounds']['size']
    if room.get('representation') != 'explicit_objects' or len(inner) != 3 or min(inner) <= 0:
        raise ValueError('Use a rectangular room with authored interior floor bounds')
    return {'value': inner[0] * inner[1], 'unit': 'm²'}


def box_iou(a, b):
    b = np.asarray(b, dtype=float)
    if b.shape != (2, 3) or not np.isfinite(b).all() or np.any(b[1] <= b[0]):
        raise ValueError('Candidate must be a valid world AABB')
    overlap = float(np.prod(np.maximum(np.minimum(a[1], b[1]) - np.maximum(a[0], b[0]), 0)))
    return overlap / (float(np.prod(a[1] - a[0]) + np.prod(b[1] - b[0])) - overlap)


def unique_entity_targets(entities, attribute):
    """Resolve the accepted values that identify exactly one entity."""
    counts = Counter(row[attribute] for row in entities.values())
    return {row[attribute]: row for row in entities.values() if counts[row[attribute]] == 1}


def category_box(capture, p):
    category = p['category']
    targets = unique_entity_targets(capture.entities(), 'kind')
    if not isinstance(category, str) or category not in targets:
        raise ValueError('Use a category with exactly one target in the accepted scene')
    truth = limits(targets[category])
    return unique_choice(p['boxes'], lambda option: box_iou(truth, option) >= .5)


def oriented_box(capture, p):
    identifier = p['scene']['object']
    row = entity(capture.entities(), identifier)
    parts = row['geometry_parts']
    if (parts['source'] != 'executed_primitive_construction' or len(parts['parts']) != 1
            or parts['parts'][0]['shape'] != 'box' or any(parts['parts'][0]['rotation_deg_xyz'])):
        raise ValueError('Use one certified box without a local part rotation')
    basis = np.asarray(row['world_transform'], dtype=float)[:3, :3]
    if (not np.allclose(basis[2], [0, 0, 1], atol=1e-6) or np.linalg.det(basis) <= 0
            or not np.allclose(basis @ basis.T, np.eye(3), atol=1e-6)):
        raise ValueError('Oriented boxes require an upright rigid pose')
    size = np.asarray(parts['parts'][0]['size'], dtype=float)
    if size.shape != (3,) or not np.isfinite(size).all() or min(size) <= 0 or abs(size[0]-size[1]) < 1e-6:
        raise ValueError('A nonsquare horizontal footprint is required')
    yaw = math.degrees(math.atan2(basis[0, 1], basis[0, 0]))
    origin = center(capture.entities(), identifier)
    candidates = []

    def match(box):
        if not isinstance(box, dict) or set(box) != {'center', 'size', 'yaw_deg'}:
            raise ValueError('Supply center, size and yaw_deg for every candidate')
        for field, value in (('center', origin), ('size', size)):
            candidate = np.asarray(box[field], dtype=float)
            if candidate.shape != (3,) or not np.allclose(value, candidate, rtol=0, atol=1e-6):
                raise ValueError('Vary orientation only, with fixed center and local dimensions')
        angle = box['yaw_deg']
        if (type(angle) not in (int, float) or not math.isfinite(angle)
                or any(abs(math.remainder(angle-other, 180)) <= 1e-6 for other in candidates)):
            raise ValueError('Supply distinct orientations modulo rectangular symmetry')
        candidates.append(angle)
        return abs(math.remainder(angle-yaw, 180)) <= 1e-6

    answer = unique_choice(p['boxes'], match)
    if len(candidates) < 2:
        raise ValueError('Supply at least two oriented boxes')
    return answer


def complete_box_set(capture, p):
    from itertools import permutations

    targets = [limits(row) for row in capture.entities().values() if row['kind'] == p['category']]
    if not 2 <= len(targets) <= 4:
        raise ValueError('Select a category with two to four accepted entities')

    def matches(boxes):
        if not isinstance(boxes, list):
            raise ValueError('Each candidate must list world boxes')
        links = [[i for i, truth in enumerate(targets) if box_iou(truth, box) >= .5] for box in boxes]
        return len(boxes) == len(targets) and any(
            all(target in options for target, options in zip(order, links))
            for order in permutations(range(len(targets))))

    return unique_choice(p['box_sets'], matches)


WORLD_LEFT = 'world XYZ, left is -X'


def world_left_frame(value):
    if isinstance(value, str) and re.fullmatch(
            r'\s*world\s+XYZ\s*[,;]\s*left\s+is\s+[-−]X\s*', value, re.IGNORECASE):
        return WORLD_LEFT
    raise ParameterError('frame', f'Use "{WORLD_LEFT}" for negative world X. Edit the solver field parameters.frame.')


def validate_relation(entities, parameters):
    world_left_frame(parameters.get('frame'))
    anchor = parameters.get('anchor')
    if not isinstance(anchor, str) or anchor not in entities:
        raise ParameterError('anchor', 'Select an exact entity ID from this observation.')
    kind = parameters.get('category')
    candidates = [row for row in entities.values() if row.get('kind') == kind]
    if not candidates or not isinstance(kind, str):
        raise ParameterError('category', 'Select an exact geometric kind from the accepted entity table.')
    x = center(entities, anchor)[0]
    if sum(x - row['current_center'][0] > 1e-6 for row in candidates) != 1:
        raise ParameterError('category', 'Change the anchor or geometric kind to select one target at smaller world X.')
    boxes = parameters.get('boxes')
    if not isinstance(boxes, dict) or len(boxes) < 2:
        raise ParameterError('boxes', 'Map at least two distinct option IDs to world AABBs [min_xyz,max_xyz] in metres.')


def left_box(capture, p):
    validate_relation(capture.entities(), p)
    return conjunctive_box(capture, {'boxes': p['boxes'],
                                     'conditions': [{'category': p['category']}, {'-X': p['anchor']}]})


def conjunctive_box(capture, p):
    rules = p['conditions']
    if not isinstance(rules, list) or not 2 <= len(rules) <= 3:
        raise ValueError('Use two or three conjunctive conditions')
    entities = capture.entities()
    candidates = set(entities)
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or len(rule) != 1 or rule in rules[:index]:
            raise ValueError('Supply distinct predicates with one field each')
        key, value = next(iter(rule.items()))
        if key == 'category':
            candidates &= {name for name, row in entities.items() if row['kind'] == value}
        elif key in ('-X', '+X', '-Y', '+Y', '-Z', '+Z'):
            axis = 'XYZ'.index(key[1])
            anchor = center(entities, value)[axis]
            sign = 1 if key[0] == '+' else -1
            candidates &= {name for name in entities if sign * (center(entities, name)[axis]-anchor) > 1e-6}
        else:
            raise ValueError('Use category or signed world-axis predicates with accepted anchor IDs')
    if len(candidates) != 1:
        raise ValueError('The conjunction must resolve one accepted entity')
    truth = limits(entities[candidates.pop()])
    return unique_choice(p['boxes'], lambda box: box_iou(truth, box) >= .5)


def marker_description(label):
    """Render a category among marked objects without an internal instance suffix."""
    words = ' '.join(label.replace('_', ' ').split())
    return re.sub(r'\s+(?:[0-9]+|[A-Za-z])$', '', words)


def marker_stem(label):
    return f'Which marked point in Figure 1 lies on the object described as “{marker_description(label)}”?'


def referring_entity(entities, referring):
    targets = unique_entity_targets(entities, 'label')
    if not isinstance(referring, str) or referring not in targets:
        raise ValueError('The public description needs one exact accepted object label')
    return targets[referring]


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


def visibility_pair(capture, p):
    entity(capture.entities(), p['object'])
    visible_a = visible(capture.view(0), p['object'])
    visible_b = visible(capture.view(1), p['object'])
    return {'label': {(True, False): 'A', (False, True): 'B', (True, True): 'both', (False, False): 'neither'}[
        visible_a, visible_b]}


def view_visibility_set(capture, p):
    entity(capture.entities(), p['target'])
    viewpoints = labeled_values(p['viewpoints'], 'viewpoints (ID to zero-based view index)')
    if any(type(index) is not int or index < 0 for _, index in viewpoints):
        raise ValueError('viewpoints requires nonnegative integer view indices')
    return {'ids': sorted(identifier for identifier, index in viewpoints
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


def match_surface_point(capture, p):
    from PIL import Image
    from capabilities.dataset_authoring.measurement_inputs import check_pixel_bounds

    a, b = capture.view(0), capture.view(1)
    with Image.open(capture.media[0]) as first, Image.open(capture.media[1]) as second:
        check_pixel_bounds('point', p['point'], first.size)
        for identifier, position in labeled_values(p['markers'], 'markers'):
            check_pixel_bounds(f'markers.{identifier}', position, second.size)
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


_SIGNED_WORLD_AXES = (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z'))


def signed_description_options(parameters):
    """Canonical option meanings used by both the renderer and the solver."""
    from capabilities.dataset_authoring.legacy_answers import canonical_label
    from capabilities.dataset_authoring.route_graph import labeled_values

    descriptions = dict(labeled_values(parameters['descriptions'], 'Directional descriptions'))
    axes = {}
    for key, value in descriptions.items():
        # Normalize only a complete signed axis, never a narrative or an option ID.
        if isinstance(value, str):
            match = re.fullmatch(r'(positive|negative)[ _-]([xyz])(?: (?:direction|axis))?', value.strip(), re.I)
            if match:
                value = '_'.join(match.groups()).lower()
        axes[key] = canonical_label('C24-T01', value)
    allowed = {axis for pair in _SIGNED_WORLD_AXES for axis in pair}
    if (any(not isinstance(axis, str) or axis not in allowed for axis in axes.values())
            or not 2 <= len(axes) == len(set(axes.values()))):
        raise ValueError('Map distinct option IDs to distinct signed world axes (+X, -X, +Y, -Y, +Z, -Z). '
                         'Each axis describes A relative to B. Keep narrative wording in the question.')
    return axes


def choose_description(capture, p):
    entities = capture.entities()
    delta = center(entities, p['A']) - center(entities, p['B'])
    relation = dominant_direction(delta, _SIGNED_WORLD_AXES)['label']
    axes = signed_description_options(p)
    if relation not in axes.values():
        raise ValueError('Directional options must include the replayed signed world axis and valid distractors.')
    return unique_choice(axes, lambda value: value == relation)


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


def region_operands(capture, p):
    """Project the same candidate roster for the public packet and native truth."""
    from capabilities.data_acquisition.measurements.public_measurements import (
        calibrated_intrinsics, pixel_center_offset,
    )

    view = capture.view(0)
    guidance = ('The public image region must be a finite polygon. Supply parameters.region as '
                'an array of at least three [column, row] pixel pairs in the certified image. '
                'Keep descriptive text in the question.')
    try:
        polygon = np.asarray(p['region'], dtype=float)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(guidance) from error
    if (polygon.ndim != 2 or polygon.shape[1] != 2 or polygon.shape[0] < 3
            or not np.isfinite(polygon).all()):
        raise ValueError(guidance)
    camera = view['camera']
    matrix = transform(camera)
    entities = capture.entities()
    matrix_k = calibrated_intrinsics(camera['K'])
    offset = pixel_center_offset(camera)
    candidates = p.get('candidates')
    if 'candidates' in p and (not isinstance(candidates, list) or not candidates
            or not all(isinstance(key, str) and key.strip() for key in candidates)
            or len(set(candidates)) != len(candidates)):
        raise ParameterError('candidates', 'Use a nonempty list of distinct visible entity IDs.')
    projected = {}
    for identifier in (entities if candidates is None else candidates):
        if not visible(view, identifier):
            continue
        x, y, z_back = matrix[:3, :3] @ (center(entities, identifier) - matrix[3, :3])
        if z_back >= 0:
            continue
        pixel = (matrix_k @ [x / -z_back, y / z_back, 1])[:2] - offset
        projected[identifier] = pixel.tolist()
    if candidates is not None and (missing := sorted(set(candidates) - projected.keys())):
        raise ParameterError('candidates', 'Use visible IDs with projectable centers in the first image. '
                             'Bind descriptions as ID: label. Unavailable: ' + ', '.join(missing))
    return polygon.tolist(), projected


def region_members(capture, p):
    polygon, projected = region_operands(capture, p)
    return {'ids': sorted(key for key, point in projected.items() if includes_pixel(polygon, point))}


def cuboid_overlap(capture, p):
    if p['A'] == p['B']:
        raise ValueError('Select two distinct accepted boxes')
    entities = capture.entities()
    a, b = [axis_aligned_solid_box(entity(entities, p[key])) for key in ('A', 'B')]
    return {'value': bool(np.all(np.minimum(a[1], b[1]) - np.maximum(a[0], b[0]) > 1e-9))}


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


def facade_choice(capture, p):
    reference = p['reference']
    row = entity(capture.entities(), reference['building'])
    axis_aligned_solid_box(row)
    path = row['prim_path']
    original = facade(capture, capture.view(reference['index']), path)
    candidates = dict(labeled_values(p['candidates'], 'candidates'))
    if len(candidates) < 2 or len({reference['index'], *candidates.values()}) != len(candidates) + 1:
        raise ValueError('Use distinct reference and candidate image indices')
    return unique_choice(candidates, lambda index: facade(capture, capture.view(index), path) == original)


def _world_front(capture, p):
    row = entity(capture.entities(), p['object'])
    return _front_axis(capture.native_stage(), row)


def _front_axis(stage, row):
    prim = stage.GetPrimAtPath(row['prim_path'])
    if not prim:
        raise ValueError('The accepted USD does not contain the target prim')
    forward = prim.GetAttribute('benchforge:frontAxis').Get()
    if forward is None:
        from capabilities.dataset_authoring.semantic_geometry import verified_front

        forward = verified_front(prim, row)
    if forward is None:
        raise ValueError('The accepted asset needs an authored or geometrically verified semantic front axis')
    forward = np.asarray(forward, dtype=float)
    if forward.shape != (3,) or not np.isfinite(forward).all() or not np.linalg.norm(forward[:2]):
        raise ValueError('The target front axis must be a finite horizontal vector')
    basis = np.asarray(row['world_transform'])[:3, :3]
    forward_world = (forward @ basis)[:2]
    if not np.isfinite(forward_world).all() or np.linalg.norm(forward_world) <= 1e-6:
        raise ValueError('The measured front axis must project onto the ground plane')
    return forward_world / np.linalg.norm(forward_world)


def world_facing(capture, p):
    if p['frame'] != 'world XY':
        raise ValueError('Set parameters.frame and its public binding to "world XY" for a world-axis question')
    if not visible(capture.view(0), p['object']):
        raise ValueError('Set parameters.object to the exact source ID of a visible target in the first public view')
    return dominant_direction(_world_front(capture, p), (('-X', '+X'), ('-Y', '+Y')))


def intrinsic_side(capture, p):
    forward_world = _world_front(capture, p)
    right_world = np.array([forward_world[1], -forward_world[0]])
    view = capture.view(0)
    if not visible(view, p['object']):
        raise ValueError('Object orientation requires a public visible target')
    eye = transform(view['camera'])[3, :3]
    offset = (eye - center(capture.entities(), p['object']))[:2]
    return dominant_direction([offset @ forward_world, offset @ right_world],
                              (('back', 'front'), ('left', 'right')))


def _pull_handle(stage, row):
    prim = stage.GetPrimAtPath(row['prim_path'])
    if not prim:
        raise ValueError('The accepted USD does not contain the articulated object')
    relation = prim.GetRelationship('benchforge:pullHandle')
    handles = relation.GetTargets() if relation else []
    if len(handles) != 1 or not stage.GetPrimAtPath(handles[0]):
        raise ValueError('An accepted pull-handle prim is required')
    width = prim.GetAttribute('benchforge:pullHandleWidthM').Get()
    if width is None or not math.isfinite(width) or width <= 0:
        raise ValueError('The accepted pull handle needs a positive finite width')
    return str(handles[0]), width


def semantic_target_ids(capture, attribute, *, directions=None):
    checks = {'front_axis': _front_axis, 'pull_handle': _pull_handle}
    check = checks[attribute]
    stage = capture.native_stage()
    entities = capture.entities()
    targets = []
    for identifier in sorted(entities):
        try:
            value = check(stage, entity(entities, identifier))
            if directions is not None and attribute == 'front_axis':
                axis = int(np.argmax(np.abs(value)))
                directions.add((axis, int(np.sign(value[axis]))))
        except (ValueError, TypeError, KeyError, IndexError):
            continue
        targets.append(identifier)
    return targets


def semantic_inventory(receipt, attribute, *, directions=None):
    from pathlib import Path

    from capabilities.dataset_authoring.fixed_native import Capture, has_native_geometry

    if not has_native_geometry(receipt):
        return []
    try:
        return semantic_target_ids(Capture({}, Path('.'), receipt), attribute, directions=directions)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, ImportError):
        # An unreadable layer is not proof that the scene lacks a target.
        return None


def handle_point(capture, p):
    # The USD relationship identifies the accepted operational handle, which
    # can be a separate submesh inside a larger articulated object.
    row = entity(capture.entities(), p['object'])
    target_path, width = _pull_handle(capture.native_stage(), row)
    if width > p['tool']['jaw_opening_m']:
        raise ValueError('Use a tool that can contact and grasp the accepted handle')
    mask = instance_mask(capture, capture.view(0), target_path)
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


def cognitive_map(capture, p, *, indices=None):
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
    if indices is None:
        indices = range(len(capture.media))
    for index in indices:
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


def update_grid(capture, p):
    previous = p['partial_map']
    count = len(capture.media)
    if count < 2 or type(p['new_view']) is not int or p['new_view'] != count - 1:
        raise ValueError('The last public depth view must follow the observed history')
    spec = {'grid_spec': previous['grid_spec']}
    prior = cognitive_map(capture, spec, indices=range(count-1))['grid']
    if previous['grid'] != prior:
        raise ValueError('The declared partial grid must replay from the public observation history')
    updated = cognitive_map(capture, spec)['grid']
    changed = [f'{row},{col}' for row in range(10) for col in range(10)
               if prior[row][col] != updated[row][col]]
    if not changed:
        raise ValueError('The new view must add or correct occupancy evidence')
    return {'grid': updated, 'changed_cells': changed}


def map_relation(capture, p):
    views = p['views']
    if not isinstance(views, list) or len(views) < 2 or views != list(range(len(capture.media))):
        raise ValueError('List the public depth view indices in order')
    measured = cognitive_map(capture, p)
    query = p['query']
    if not isinstance(query, dict) or set(query) != {'first', 'second', 'axis'} or query['axis'] not in ('row', 'column'):
        raise ValueError('Query two mapped object IDs along row or column')
    if query['first'] == query['second'] or any(query[k] not in measured['objects'] for k in ('first', 'second')):
        raise ValueError('Both distinct query objects must be observed inside the grid')
    axis = ('row', 'column').index(query['axis'])
    first, second = [measured['objects'][query[key]][axis] for key in ('first', 'second')]
    answer = 'same' if first == second else 'less than' if first < second else 'greater than'
    return {'map': measured, 'answer': answer}


def marked_facades(capture, p):
    views = p['views']
    row = entity(capture.entities(), views['building'])
    axis_aligned_solid_box(row)
    if len(capture.media) != 2 or not isinstance(views['markers'], list) or len(views['markers']) != 2:
        raise ValueError('Use a marked facade pixel in each of two images')
    faces = []
    for index, point in enumerate(views['markers']):
        view = capture.view(index)
        path = row['prim_path']
        mask = instance_mask(capture, view, path)
        if (not isinstance(point, list) or len(point) != 2 or not all(type(v) is int for v in point)
                or not 0 <= point[0] < mask.shape[1] or not 0 <= point[1] < mask.shape[0]
                or not mask[point[1], point[0]]):
            raise ValueError('The compared marker must lie on the measured building')
        face = facade(capture, view, path)
        normal = capture.array(view, 'normal_world')[point[1], point[0]]
        if normal[face // 2] * (1 if face % 2 else -1) < .99:
            raise ValueError('The selected marker must lie on the dominant vertical facade')
        faces.append(face)
    return {'value': faces[0] == faces[1]}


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


# Geometry programs whose selector can be checked from an accepted receipt.
UNIQUE_TARGET_PARAMETERS = {
    'C12-T01': ('category', 'kind'),
    'C13-T01': ('referring', 'label'),
    'C14-T01': ('referring', 'label'),
}


from capabilities.dataset_authoring import stock_native_markers

PROGRAMS = {
    **stock_native_markers.PROGRAMS,
    **DESCRIPTION_PROGRAMS,
    **VISIBILITY_PROGRAMS,
    'C62-T01': grasp_clearance,
    'C62-T02': contact_stability,
    'C62-T03': reachable_poses,
    'C23-T02': marked_facades,
    'C29-T02': update_grid,
    'C29-T03': map_relation,
    'C29-T01': cognitive_map,
    'C19-T03': intrinsic_side,
    'C23-T01': same_facade,
    'C30-T01': handle_point,
    'C67-T01': structured_detections,
    'P003-T01': spatial_text,
    **CALIBRATED_PROGRAMS,
    **DEPTH_PROGRAMS,
    **SPAN_PROGRAMS,
    **OBJECT_PROGRAMS,
    **CONTACT_PROGRAMS,
    **ANATOMY_PROGRAMS,
    'C12-T02': oriented_box,
    'C12-T03': complete_box_set,
    'C13-T02': left_box,
    'C13-T03': conjunctive_box,
    'C19-T01': world_facing,
    'C23-T03': facade_choice,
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
    'C65-T02': multiview_primitive,
    'C65-T03': primitive_class,
    'C69-T02': projected_intersection,
    SOLID_RELATION_PROGRAM: solid_relation,
    'C66-T01': detections,
    'C66-T03': sparse_detections,
    'C68-T01': region_members,
    'C69-T01': cuboid_overlap,
}
