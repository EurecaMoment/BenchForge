"""Task-driven layout constraints, CPU candidate screening and fixed-camera FLUX input."""
from copy import deepcopy
import json
import math
from itertools import product

import numpy as np
from PIL import Image, ImageDraw

from capabilities.scene_authoring.geometry.preview import preview_scene_geometry, initial_bounds_overlaps
from capabilities.scene_authoring.geometry.reference_layout import scene_camera_calibration
from capabilities.scene_authoring.validation.program import validate_program
from capabilities.scene_authoring.validation.support_relations import support_path
from service_access.openai_client import completion
from storage.files import write_json


def _program(candidate, camera):
    objects = []
    for obj in candidate['objects']:
        objects.append({
            'id': obj['object_id'], 'label': obj['label'], 'kind': 'box',
            'size': obj['size'], 'xy': obj['xy'], 'support': obj.get('support', 'ground'),
            'base_z': obj.get('base_z', 0), 'yaw_deg': obj.get('yaw_deg', 0),
            'dynamic': False, 'mass_kg': 0,
        })
    program = {'schema': 'benchforge.scene/v2', 'scene_id': 'task_layout_preview',
               'title': 'Task layout proxy', 'assumptions': ['Design proxies'], 'objects': objects, 'cameras': [camera]}
    validate_program(program)
    return program


def _pixel_projection(points, calibration):
    pose = np.asarray(calibration['camera_to_world'])
    coords = (points - pose[:3, 3]) @ pose[:3, :3]
    if np.min(coords[:, 2]) <= .01:
        return None, None
    projected = coords @ np.asarray(calibration['intrinsics_px']).T
    return projected[:, :2] / projected[:, 2:], coords[:, 2]


def _project(bounds, calibration, obj):
    # Preserve the authored yaw in the sketch, while keeping the conservative AABB for collision checks.
    center = (np.array(bounds['min']) + bounds['max']) / 2
    corners = np.array(list(product(*[(-side / 2, side / 2) for side in obj['size']])))
    angle = math.radians(obj.get('yaw_deg', 0))
    cosine, sine = math.cos(angle), math.sin(angle)
    corners[:, :2] = corners[:, :2] @ [[cosine, sine], [-sine, cosine]]
    pixels, depths = _pixel_projection(corners + center, calibration)
    if pixels is None:
        return None
    width, height = calibration['image_size']
    return {'box': [float(pixels[:, 0].min() / width), float(pixels[:, 1].min() / height),
                    float(pixels[:, 0].max() / width), float(pixels[:, 1].max() / height)],
            'depth_m': float(depths.mean()), 'corners_px': pixels.tolist(),
            'corner_depths_m': depths.tolist()}


def _distance(a, b):
    return math.sqrt(sum(max(0, a['min'][axis] - b['max'][axis],
                             b['min'][axis] - a['max'][axis])**2 for axis in range(3)))


def _path_intersects(points, bounds, clearance):
    # Slab intersection on each continuous segment, expanded by the requested clearance.
    low = np.asarray(bounds['min']) - clearance
    high = np.asarray(bounds['max']) + clearance
    for start, end in zip(points, points[1:]):
        start = np.asarray(start, dtype=float)
        direction = np.asarray(end, dtype=float) - start
        enter, leave = 0., 1.
        for axis in range(3):
            if abs(direction[axis]) < 1e-9:
                if not low[axis] <= start[axis] <= high[axis]:
                    break
                continue
            p, q = sorted([(low[axis] - start[axis]) / direction[axis],
                           (high[axis] - start[axis]) / direction[axis]])
            enter, leave = max(enter, p), min(leave, q)
            if enter > leave:
                break
        else:
            return True
    return False


def _visible(projection):
    if not projection:
        return False
    x0, y0, x1, y1 = projection['box']
    return 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1


def _visible_fraction(source, projected):
    projection = projected[source]
    if not _visible(projection):
        return 0.
    window = 128
    x0, y0, x1, y1 = projection['box']
    covered = Image.new('L', (window, window))
    draw = ImageDraw.Draw(covered)
    for key, other in projected.items():
        if key == source or not other or other['depth_m'] >= projection['depth_m']:
            continue
        a, b, c, d = other['box']
        if max(x0, a) >= min(x1, c) or max(y0, b) >= min(y1, d):
            continue
        rectangle = [(a - x0) / (x1 - x0), (b - y0) / (y1 - y0),
                     (c - x0) / (x1 - x0), (d - y0) / (y1 - y0)]
        draw.rectangle([round(v * (window - 1)) for v in rectangle], fill=255)
    return 1 - covered.histogram()[-1] / window**2


def _ray_entry_depths(origin, directions, parts):
    nearest = np.full(len(directions), np.inf)
    parallel = np.abs(directions) < 1e-9
    divisor = np.where(parallel, 1, directions)
    for part in parts:
        low = np.asarray(part['min']) - origin
        high = np.asarray(part['max']) - origin
        first, second = low / divisor, high / divisor
        entry = np.maximum(.01, np.where(parallel, -np.inf, np.minimum(first, second)).max(axis=1))
        exit = np.where(parallel, np.inf, np.maximum(first, second)).min(axis=1)
        missed_parallel = (parallel & ((low > 0) | (high < 0))).any(axis=1)
        hits = (entry <= exit) & ~missed_parallel
        nearest = np.minimum(nearest, np.where(hits, entry, np.inf))
    return nearest


def _geometry_visibility(identity, projection, rows, calibration):
    if not _visible(projection):
        return 0.
    x0, y0, x1, y1 = projection['box']
    grid = (np.arange(16) + .5) / 16
    width, height = calibration['image_size']
    xs, ys = np.meshgrid((x0 + grid * (x1 - x0)) * width, (y0 + grid * (y1 - y0)) * height)
    pixels = np.column_stack((xs.ravel(), ys.ravel(), np.ones(xs.size)))
    pose = np.asarray(calibration['camera_to_world'])
    origin = pose[:3, 3]
    directions = pixels @ np.linalg.inv(calibration['intrinsics_px']).T @ pose[:3, :3].T
    target = _ray_entry_depths(origin, directions, rows[identity]['initial_part_bounds_m'])
    hit = np.isfinite(target)
    if not hit.any():
        return 0.
    nearest = np.full(len(directions), np.inf)
    for key, row in rows.items():
        if key != identity:
            nearest = np.minimum(nearest, _ray_entry_depths(origin, directions, row['initial_part_bounds_m']))
    return float(np.count_nonzero(hit & (target <= nearest + 1e-5))) / np.count_nonzero(hit)


def _evaluate(program, candidate, constraints, size, *, geometry=None, camera=None):
    source_geometry = geometry is not None
    geometry = geometry if source_geometry else preview_scene_geometry(program)
    calibration = scene_camera_calibration(camera or program['cameras'][0], size)
    rows = {row['object_id']: row for row in geometry['objects']}
    objects = {obj['id']: obj for obj in program['objects']}
    bounds = {key: row['initial_world_bounds_m'] for key, row in rows.items()}
    projected = {key: _project(bounds[key], calibration, {**obj, 'size': rows[key]['actual_size_m']})
                 for key, obj in objects.items()}
    visibility_targets = {row['source'] for row in constraints if row['type'] == 'visible'}
    for key, projection in projected.items():
        if projection:
            fraction = (_geometry_visibility(key, projection, rows, calibration)
                        if source_geometry and key in visibility_targets else _visible_fraction(key, projected))
            projection['visible_fraction_estimate'] = fraction
    overlaps = list(initial_bounds_overlaps(geometry))
    support_gaps = [warning for warning in geometry['warnings']
                    if warning['code'] == 'no_full_box_face_at_declared_height']
    unsupported = {warning['object_id'] for warning in support_gaps}
    checks = []
    for constraint in constraints:
        kind = constraint['type']
        source = constraint.get('source')
        target = constraint.get('target')
        actual = None
        passed = False
        if source in bounds and kind == 'visible':
            actual = (projected[source] or {}).get('visible_fraction_estimate', 0.)
            passed = actual >= constraint.get('min_fraction', .25)
        elif source in bounds and kind == 'supported_by':
            actual = support_path(objects, source, target)
            passed = (len(actual) > 1 and actual[-1] == target
                      and not unsupported.intersection(actual[:-1]))
        elif source in bounds and target in bounds:
            a, b = bounds[source], bounds[target]
            center = lambda box, axis: (box['min'][axis] + box['max'][axis]) / 2
            if kind in {'left_of', 'right_of', 'in_front_of', 'behind'}:
                p, q = projected[source], projected[target]
                if p and q:
                    if kind in {'left_of', 'right_of'}:
                        actual = (p['box'][0] + p['box'][2] - q['box'][0] - q['box'][2]) / 2
                    else:
                        actual = p['depth_m'] - q['depth_m']
                    passed = actual < 0 if kind in {'left_of', 'in_front_of'} else actual > 0
            elif kind in {'above', 'below'}:
                actual = center(a, 2) - center(b, 2)
                passed = actual > 0 if kind == 'above' else actual < 0
            elif kind in {'near', 'clearance'}:
                actual = _distance(a, b)
                passed = actual <= constraint.get('max_m', 1.) if kind == 'near' else actual >= constraint.get('min_m', .1)
        elif kind in {'trajectory', 'connected_by_path'}:
            name = constraint.get('trajectory_id')
            path = candidate.get('trajectories', {}).get(name)
            if isinstance(path, list) and len(path) >= 2:
                pts = np.asarray(path, dtype=float)
                if pts.shape == (len(path), 3) and np.isfinite(pts).all():
                    obstacles = [key for key in bounds if key not in constraint.get('exclude_objects', [])]
                    blocked = [key for key in obstacles if any(
                        _path_intersects(pts, box, constraint.get('min_m', 0.))
                        for box in (rows[key]['initial_part_bounds_m'] if source_geometry else [bounds[key]])
                    )]
                    pixels, _ = _pixel_projection(pts, calibration)
                    in_frame = bool(pixels is not None and (pixels >= 0).all()
                                    and (pixels < size).all())
                    endpoints = {}
                    for field, waypoint in (('from_object', pts[0]), ('to_object', pts[-1])):
                        anchor = constraint.get(field)
                        if anchor is not None:
                            point = {'min': waypoint, 'max': waypoint}
                            endpoints[field] = (_distance(point, bounds[anchor])
                                                if anchor in bounds else None)
                    tolerance = constraint.get('endpoint_tolerance_m', .5)
                    reaches = all(distance is not None and distance <= tolerance
                                  for distance in endpoints.values())
                    actual = {'blocked_by': blocked, 'waypoints_px': pixels.tolist() if pixels is not None else None,
                              'in_frame': in_frame, 'endpoint_distance_m': endpoints}
                    passed = not blocked and reaches and (in_frame or not constraint.get('require_visible', False))
        checks.append({'constraint': constraint, 'passed': bool(passed), 'observed': actual})
    return {'program': program, 'calibration': calibration, 'projections': projected, 'checks': checks,
            'overlaps': overlaps, 'support_warnings': support_gaps,
            'score': sum(c['passed'] for c in checks)}


def _signature(result):
    # Compare normalized layouts at roughly 10% resolution, retaining vertical and camera composition.
    objects = sorted(result['program']['objects'], key=lambda obj: obj['id'])
    positions = np.array([obj['xy'] for obj in objects], dtype=float)
    positions -= positions.mean(axis=0)
    scale = max(float(np.linalg.norm(positions)), 1e-6)
    return tuple((obj['id'], *map(float, np.round(pos / scale, 1)), obj['support'],
                  round(obj['base_z'], 1), round(obj.get('yaw_deg', 0) / 15),
                  tuple(np.round(result['projections'][obj['id']]['box'], 1))
                  if result['projections'][obj['id']] else ())
                 for obj, pos in zip(objects, positions))


def _variants(candidate, seed):
    yield candidate
    # Translate entire support groups together, preserving support geometry.
    rng = np.random.default_rng(seed)
    for _ in range(6):
        variant = deepcopy(candidate)
        objects = {obj['object_id']: obj for obj in variant['objects']}
        shifts = {}
        for identity, obj in objects.items():
            root = identity
            while objects[root].get('support', 'ground') in objects:
                root = objects[root]['support']
            if root not in shifts:
                shifts[root] = rng.uniform(-.35, .35, 2)
            obj['xy'] = (np.asarray(obj['xy']) + shifts[root]).tolist()
        yield variant


def _render(result, output):
    width, height = result['calibration']['image_size']
    image = Image.new('RGB', (width, height), (210, 214, 219))
    draw = ImageDraw.Draw(image)
    objects = {obj['id']: obj for obj in result['program']['objects']}
    faces = ((0, 1, 3, 2), (4, 5, 7, 6), (0, 1, 5, 4), (2, 3, 7, 6), (0, 2, 6, 4), (1, 3, 7, 5))
    palette = [(120, 151, 170), (193, 148, 108), (143, 166, 126), (174, 134, 152)]
    polygons = []
    labels = []
    for index, (key, projection) in enumerate(result['projections'].items()):
        if not projection:
            continue
        points = projection['corners_px']
        depths = projection['corner_depths_m']
        color = palette[index % len(palette)]
        for face_index, face in enumerate(faces):
            shade = 0.72 + .05 * face_index
            polygons.append((sum(depths[i] for i in face) / len(face),
                             [tuple(points[i]) for i in face], tuple(round(v * shade) for v in color)))
        if projection['visible_fraction_estimate'] > .15:
            box = projection['box']
            labels.append(((max(0, box[0] * width), max(0, box[1] * height)), objects[key]['label'][:36]))
    for _, polygon, color in sorted(polygons, key=lambda row: row[0], reverse=True):
        draw.polygon(polygon, fill=color, outline=(85, 92, 100))
    for point, label in labels:
        draw.text(point, label, fill=(25, 32, 42))
    image.save(output)


def _rank(row):
    return row['score'], -len(row['overlaps']), -len(row['support_warnings'])


def prepare_task_layout(spec, description, directory, stop, context, model, size, *, scene_design=None):
    """Freeze the selected geometrically screened layout and its original projection."""
    path = directory / 'task_layout.json'
    preview = directory / 'task_layout_preview.png'
    if path.is_file() and preview.is_file():
        return json.loads(path.read_text(encoding='utf-8')), preview
    instances = []
    for hint in spec.get('objects', []):
        identity = hint['object_id']
        count = hint.get('count', 1)
        ids = [identity] if count == 1 else [f'{identity}_{index}' for index in range(1, count + 1)]
        instances.extend({**hint, 'object_id': instance_id, 'count': 1} for instance_id in ids)
    hinted_ids = {obj['object_id'] for obj in instances}
    expanded_spec = {**spec, 'objects': instances} if 'objects' in spec else spec
    required_ids = hinted_ids | {row['object_id'] for row in (scene_design or {}).get('object_roles', [])}
    prompt = (
        'Translate this spatial-intelligence scene request into a geometric proxy layout, preserving all required '
        'objects, relationships, camera evidence and motion paths. Return JSON with capability_targets (strings), '
        'constraints (each has type, source, target as exact object IDs, optional min_m/max_m; supported types '
        'visible (optional min_fraction), left_of, right_of, in_front_of, behind, above, below, near, clearance, supported_by, trajectory; '
        'visible only needs source; trajectory instead needs trajectory_id, exclude_objects, min_m and require_visible. '
        'Use connected_by_path for connectivity, with the same fields as trajectory plus from_object, to_object '
        'and optional endpoint_tolerance_m), '
        'and candidates (each with camera {position,target,up,focal_length_mm,horizontal_aperture_mm}, '
        'objects [{object_id,label,size:[width,depth,height in meters],xy:[x,y],support,base_z,yaw_deg}], '
        'trajectories {trajectory_id:[[x,y,z],...]}, where appropriate). Give objects short English labels. '
        'Use z up; object xy is world center, '
        'base_z relative to support top; ordinary ground is support=ground. Include 2 to 4 genuinely different '
        'spatial compositions with identical necessary object IDs and constraints. Keep required objects visible, '
        'clearance meaningful, support stable, trajectory clear. Represent walls/rooms only where needed. '
        'Include constraints for actual evidence required by the request. Use the supplied exact instance IDs in '
        'every candidate and in each constraint or support reference. For unsupported semantic predicates '
        'describe evidence in capability_targets; do not invent numeric requirements. Preserve supplied camera '
        'and instance identifiers. All boxes are pre-generation proxy dimensions. Scene request: ' + description +
        '\nVisual prompt and hints: ' + json.dumps(expanded_spec, ensure_ascii=False))
    if required_ids:
        prompt += '\nRequired instance IDs, already expanded: ' + json.dumps(sorted(required_ids))
    if scene_design:
        prompt += ('\nFrozen S1 scene design. Retain every object role ID. Translate each applicable requirement, '
                   'relation and camera requirement into geometry checks, and describe semantic conditions requiring '
                   'native verification in capability_targets. The scene design governs the visual brief. ' +
                   json.dumps(scene_design, ensure_ascii=False))
    plan = completion(prompt, directory / 'task_layout_model', (), 10000,
                      stop=stop, context=context, model=model, bounded_review=True)
    if (not isinstance(plan, dict) or not isinstance(plan.get('constraints'), list)
            or not isinstance(plan.get('capability_targets'), list)
            or not isinstance(plan.get('candidates'), list) or not plan['candidates']):
        raise ValueError('Task layout model must return capability_targets, constraints and candidates')
    constraints = plan['constraints']
    if not all(isinstance(row, dict) and isinstance(row.get('type'), str) for row in constraints):
        raise ValueError('Task layout constraints need a type and the referenced objects or trajectory')
    requested = list(spec.get('capability_targets', []))
    if scene_design:
        requested.extend(row['requirement'] for row in scene_design['hard_requirements'])
    targets = list(dict.fromkeys([*requested, *(v for v in plan['capability_targets'] if isinstance(v, str))]))
    constraints.extend({'type': 'visible', 'source': key} for key in sorted(hinted_ids)
                       if not any(row['type'] == 'visible' and row.get('source') == key for row in constraints))
    if scene_design:
        declared_supports = {
            (row['source'], row['target']) for row in scene_design['relations']
            if row['type'] == 'supported_by'
        }
        declared_supports.difference_update(
            (row.get('source'), row.get('target')) for row in constraints if row['type'] == 'supported_by'
        )
        constraints.extend({'type': 'supported_by', 'source': source, 'target': target}
                           for source, target in sorted(declared_supports))
    failures = []
    signatures = {}
    for index, candidate in enumerate(plan['candidates']):
        try:
            camera = spec.get('camera') or candidate['camera']
            program = _program(candidate, camera)
            missing_ids = required_ids - {obj['id'] for obj in program['objects']}
            if missing_ids:
                raise ValueError(f'Missing requested object IDs: {sorted(missing_ids)}')
        except (KeyError, TypeError, ValueError) as error:
            failures.append({'candidate': index, 'error': str(error)})
            continue
        for variant_index, variant in enumerate(_variants(candidate, spec.get('seed', 42) + index)):
            if stop.is_set():
                raise RuntimeError('task layout canceled')
            try:
                checked = _evaluate(_program(variant, camera), variant, constraints, size)
            except (KeyError, TypeError, ValueError) as error:
                failures.append({'candidate': index, 'variant': variant_index, 'error': str(error)})
                continue
            signature = _signature(checked)
            checked.update(candidate=index, variant=variant_index, trajectories=variant.get('trajectories', {}))
            if signature not in signatures or _rank(checked) > _rank(signatures[signature]):
                signatures[signature] = checked
    evaluated = list(signatures.values())
    if not evaluated:
        write_json(directory / 'task_layout_failures.json', failures)
        raise ValueError('No valid CPU layout candidate; inspect task_layout_failures.json')
    # Retain the best feasible composition; record unresolved checks for the existing review stage.
    evaluated.sort(key=_rank, reverse=True)
    selected = evaluated[0]
    _render(selected, preview)
    receipt = {'schema': 'benchforge.task-layout/v1', 'gt_source': False,
               'capability_targets': targets, 'constraints': constraints,
               **({'scene_design': scene_design} if scene_design else {}),
               'selected': selected,
               'candidates': [{key: row[key] for key in ('candidate', 'variant', 'score', 'checks',
                                                        'overlaps', 'support_warnings', 'program', 'trajectories')}
                              for row in evaluated],
               'invalid_candidates': failures,
               'preview': str(preview)}
    write_json(path, receipt)
    return receipt, preview



def _normalized_box(mask, size):
    source = mask.get('source_path')
    box = mask.get('bbox_xyxy_px')
    basis = 'reported_detection_box'
    if source:
        try:
            with Image.open(source) as image:
                if image.size == tuple(size):
                    box = image.convert('L').getbbox()
                    basis = 'original_image_mask'
        except OSError:
            pass
    if not box:
        return None, None
    w, h = size
    return [float(value) / side for value, side in zip(box, (w, h, w, h))], basis


def _box_center(box):
    return [(box[0] + box[2]) / 2, (box[1] + box[3]) / 2]


def _reference_checks(constraints, rows, observed):
    # Evaluate evidence available from the original image and its depth prediction.
    by_id = {row['object_id']: row for row in rows}
    results = []
    for constraint in constraints:
        source = constraint.get('source')
        target = constraint.get('target')
        relation = constraint['type']
        left = by_id.get(source, {}).get('observed_mask_box_normalized')
        right = by_id.get(target, {}).get('observed_mask_box_normalized')
        measured, basis = None, None
        if relation == 'visible':
            basis = 'original-image mask presence'
            status = 'observed' if left else 'missing'
        elif relation in {'left_of', 'right_of'}:
            direct_masks = all(by_id.get(key, {}).get('box_basis') == 'original_image_mask'
                               for key in (source, target))
            basis = 'original-image mask centers' if direct_masks else 'reported detection box centers'
            if left and right:
                measured = _box_center(left)[0] - _box_center(right)[0]
                status = 'matched' if (measured < 0 if relation == 'left_of' else measured > 0) else 'contradicted'
            else:
                status = 'missing'
        elif relation in {'in_front_of', 'behind', 'above', 'below'}:
            field = ('camera_position_m' if relation in {'in_front_of', 'behind'}
                     else 'world_position_m')
            basis = 'FastDA3 predicted position in ' + field
            a = observed.get(source, {}).get('position_estimate', {}).get(field)
            b = observed.get(target, {}).get('position_estimate', {}).get(field)
            if a and b:
                measured = a[2] - b[2]
                status = ('prediction_agrees' if (measured < 0 if relation in {'in_front_of', 'below'}
                                                  else measured > 0) else 'prediction_disagrees')
            else:
                status = 'missing'
        else:
            status = 'requires_scene_evidence'
        results.append({'constraint': constraint, 'status': status, 'basis': basis, 'difference': measured})
    return results


def reference_correspondence(task_layout, inventory, estimate):
    # Compare original-image masks and estimates against intended fixed-camera projections.
    expected = task_layout['selected']['projections']
    observed = {obj['object_id']: obj for obj in estimate.get('objects', [])}
    inventory_by_id = {obj['object_id']: obj for obj in inventory}
    size = estimate.get('image_size') or task_layout['selected']['calibration']['image_size']
    rows = []
    for key, projection in expected.items():
        item = observed.get(key, {})
        mask = item.get('mask', {})
        actual, basis = _normalized_box(mask, size)
        intended = projection['box'] if projection else None
        iou, center_delta = None, None
        if intended and actual:
            area = lambda b: max(0, b[2] - b[0]) * max(0, b[3] - b[1])
            inter = area([max(intended[0], actual[0]), max(intended[1], actual[1]),
                          min(intended[2], actual[2]), min(intended[3], actual[3])])
            union = area(intended) + area(actual) - inter
            iou = inter / union if union else 0.
            center_delta = [a - b for a, b in zip(_box_center(actual), _box_center(intended))]
        rows.append({'object_id': key, 'planned_box_normalized': intended,
                     'inventory_box_normalized': inventory_by_id.get(key, {}).get('box'),
                     'observed_mask_box_normalized': actual, 'box_basis': basis,
                     'box_iou': iou, 'center_delta_normalized': center_delta,
                     'mask_path': mask.get('source_path'),
                     'position_estimate': item.get('position_estimate'),
                     'status': 'observed' if actual else 'missing'})
    return {'schema': 'benchforge.task-layout-reference/v1', 'gt_source': False,
            'reference_image': estimate.get('reference_image'), 'camera': estimate.get('camera_assumption'),
            'objects': rows, 'unplanned_instances': sorted(set(observed) - set(expected)),
            'constraint_checks': _reference_checks(task_layout['constraints'], rows, observed)}


def geometry_guard(task_layout, inventory, estimate):
    # Reject strong direct-image reversals for relations already satisfied by the selected proxy.
    correspondence = reference_correspondence(task_layout, inventory, estimate)
    selected_checks = task_layout['selected']['checks']
    conflicting = [actual for planned, actual in zip(selected_checks, correspondence['constraint_checks'])
                   if planned['passed'] and actual['status'] == 'contradicted'
                   and actual['basis'] == 'original-image mask centers'
                   and abs(actual['difference']) >= .04]
    correspondence['geometry_guard'] = {
        'status': 'blocked' if conflicting else 'clear',
        'blocking_checks': conflicting,
    }
    return correspondence
