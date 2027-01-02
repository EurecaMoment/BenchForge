"""Native silhouette, eye-camera and container-interior measurements."""
import math
from fractions import Fraction

import numpy as np
from PIL import Image

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics, pixel_center_offset
from capabilities.dataset_authoring.fixed_native import entity, transform
from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box, visible
from capabilities.dataset_authoring.stock_scene_variants import projection_tiles
from capabilities.scene_authoring.geometry.relations import native_part_bounds


_SURFACE_GRID = 8
_SURFACE_DEPTH_TOLERANCE_M = .01


def _pixels(capture, index, identifier):
    target = entity(capture.entities(), identifier)
    view = capture.view(index)
    prim = target['prim_path']
    codes = [int(code) for code, path in view['instance_info']['idToLabels'].items()
             if isinstance(path, str) and (path == prim or path.startswith(prim + '/'))]
    data = capture.array(view, 'instance')
    with Image.open(capture.media[index]) as image:
        if data.shape != (image.height, image.width):
            raise ValueError('The native instance mask must match the displayed image')
    return np.isin(data, codes)


def contour_class(capture, p):
    image = p['image']
    classes = p['classes']
    if (not isinstance(classes, list) or len(classes) < 2 or len(set(classes)) != len(classes)
            or set(classes) - {'circle', 'square', 'rectangle'}):
        raise ValueError('Use mutually exclusive circle, square and non-square rectangle categories')
    mask = _pixels(capture, image['view_index'], image['object'])
    y, x = np.nonzero(mask)
    if not len(y) or min(y) == 0 or min(x) == 0 or y.max() >= mask.shape[0]-1 or x.max() >= mask.shape[1]-1:
        raise ValueError('The silhouette must be visible and clear of the viewport boundary')
    crop = mask[y.min():y.max()+1, x.min():x.max()+1]
    h, w = crop.shape
    if min(h, w) < 16:
        raise ValueError('The visible contour needs at least 16 pixels along both axes')
    if crop.all():
        if h != w and abs(h-w) < 3:
            raise ValueError('The rectangle lies too close to the square boundary')
        label = 'square' if h == w else 'rectangle'
    else:
        yy, xx = np.ogrid[:h, :w]
        radius = np.hypot(yy - (h-1)/2, xx - (w-1)/2)
        if (abs(h-w) > 1 or not crop[radius < min(h,w)/2-1].all()
                or crop[radius > max(h,w)/2+1].any()):
            raise ValueError('The visible silhouette is not an unambiguous basic contour')
        label = 'circle'
    if label not in classes:
        raise ValueError('Measured contour missing from declared classes')
    return {'label': label}


def eye_camera(capture, index):
    """Share the accepted view's exact pose and projection with the author and the oracle."""
    camera = capture.view(index)['camera']
    matrix = transform(camera)
    k = calibrated_intrinsics(camera['K'])
    if not np.allclose(k[0, 1], 0):
        raise ValueError('Horizontal field of view requires an unskewed pinhole camera')
    with Image.open(capture.media[index]) as image:
        width = image.width
    hfov = math.degrees(math.atan(k[0, 2] / k[0, 0]) + math.atan((width-k[0, 2]) / k[0, 0]))
    return {'position': matrix[3, :3].tolist(), 'heading': (-matrix[2, :3]).tolist(), 'hfov': hfov}


def eye_visibility(capture, p):
    # The denominator is the sampled, in-frustum silhouette without occluders.
    # The numerator comes from the actual accepted instance image.
    observer = p.get('observer', p)
    target = p['target']
    index = observer['view_index'] if 'observer' in p else target['view_index']
    identifier = target if 'observer' in p else target['id']
    threshold = observer['min_fraction'] if 'observer' in p else target['min_fraction']
    if type(threshold) not in (int, float) or not 0 <= threshold < 1:
        raise ValueError('Specify a visible fraction threshold in [0,1)')
    pixels = _pixels(capture, index, identifier)
    for key, expected in eye_camera(capture, index).items():
        value = np.asarray(observer[key], dtype=float)
        if value.shape != np.shape(expected) or not np.allclose(value, expected, atol=1e-6, rtol=0):
            from capabilities.dataset_authoring.evidence_dependency import ParameterError

            field = 'observer.' + key if 'observer' in p else key
            raise ParameterError(field, 'Observer position, heading and HFOV must match the accepted eye camera. '
                                 f'Use {expected} for media index {index}.')
    box = axis_aligned_solid_box(capture.entities()[identifier])
    projected = np.vstack(list(projection_tiles(capture, index, [box])))
    denominator = int(projected.sum())
    if not denominator:
        if pixels.any():
            raise ValueError('Target segmentation contradicts the observer frustum')
        return {'value': False}
    if denominator < 16:
        raise ValueError('The observer projection must span at least 16 pixels')
    if (pixels & ~projected).any():
        raise ValueError('Native target pixels extend outside the sampled box projection')
    count = np.count_nonzero(pixels & projected)
    return {'value': bool(count / denominator > threshold)}


def _interior(container):
    """Recover an open-top rectangular cavity from the floor and all four walls."""
    parts = container['geometry_parts']['parts']
    basis = np.asarray(container['world_transform'])[:3, :3]
    if (len(parts) != 5 or any(part['shape'] != 'box' or any(part.get('rotation_deg_xyz', ())) for part in parts)
            or not np.allclose(basis, np.diag(np.diag(basis)), atol=1e-9)):
        raise ValueError('Use an upright axis-aligned five-panel box container')
    panels = np.asarray(native_part_bounds(container), dtype=float)
    if panels.shape != (5, 2, 3) or not np.isfinite(panels).all() or np.any(panels[:, 1] <= panels[:, 0]):
        raise ValueError('Require five executed positive-volume panels')
    floor = panels[panels[:, 1, 2].argmin()]
    walls = panels[panels[:, 1, 2] > floor[1, 2]]
    if (len(walls) != 4 or np.ptp(walls[:, 1, 2]) > 1e-7
            or np.any(walls[:, 0, 2] > floor[1, 2] + 1e-7)):
        raise ValueError('Walls must meet the floor and define one opening plane')
    inner = floor.copy()
    inner[:, 2] = [floor[1, 2], walls[:, 1, 2].min()]
    pairs = []
    for axis in (0, 1):
        low = int(walls[:, 1, axis].argmin())
        high = int(walls[:, 0, axis].argmax())
        inner[:, axis] = [walls[low, 1, axis], walls[high, 0, axis]]
        pairs.extend([(low, 1-axis), (high, 1-axis)])
    if (len({idx for idx, _ in pairs}) != 4 or np.any(inner[1] <= inner[0])
            or np.any(inner[0, :2] < floor[0, :2]) or np.any(inner[1, :2] > floor[1, :2])
            or any(walls[idx, 0, axis] > inner[0, axis] + 1e-7
                   or walls[idx, 1, axis] < inner[1, axis] - 1e-7 for idx, axis in pairs)):
        raise ValueError('The panels do not enclose a rectangular interior')
    return inner


CONTAINER_PROGRAMS = {'C10-T02', 'C68-T02', 'C68-T03'}


def container_targets(template_id, entities):
    """Use the solver's cavity and solid tests before committing a source."""
    containers, solids = set(), set()
    for key, row in entities.items():
        try:
            _interior(row)
            containers.add(key)
        except (KeyError, ValueError, TypeError, IndexError):
            pass
        try:
            axis_aligned_solid_box(row)
            solids.add(key)
        except (KeyError, ValueError, TypeError, IndexError):
            pass
    if template_id == 'C68-T02':
        return sorted(containers) if solids else []
    # Insertion and exhaustive membership replay visit every other entity.
    return sorted(key for key in containers if entities.keys() - {key} <= solids
                  and (solids or template_id == 'C68-T03'))


def require_container_source(template_id, entities):
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError

    if not container_targets(template_id, entities):
        raise EvidenceDependencyError(
            'No compatible five-panel container and solid box inventory on this revision. '
            'Change the accepted source before authoring.', 'native_container_geometry',
            attribute=template_id)


def _contained(row, inner):
    low, high = axis_aligned_solid_box(row)
    return bool(np.all(low >= inner[0]-1e-7) and np.all(high <= inner[1]+1e-7))


def _evaluation_views(capture):
    from capabilities.dataset_authoring.observation_inputs import references

    record = capture.record
    presentation = record.get('question_presentation') or record.get('question_spec') or {}
    if 'observation_inputs' in record and not {'image_display', 'observation_inputs'}.intersection(presentation):
        presentation = {**presentation, 'observation_inputs': record['observation_inputs']}
    packet = {**record, 'question_presentation': presentation}
    return [ref['index'] for ref in references(packet)
            if ref['source'] == 'media' and ref['representation'] == 'image']


def visible_containment_targets(capture, *, indices=None):
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, PublicInputGap
    from capabilities.dataset_authoring.native_primitives import solid_box_targets
    from capabilities.dataset_authoring.native_primitives import visible_targets

    if indices is None:
        indices = _evaluation_views(capture)
    containers = container_targets('C68-T02', capture.entities())
    solids = solid_box_targets(capture, ['object'], {})
    available = {}
    for role, targets in (('object', solids), ('container', containers)):
        try:
            available[role] = visible_targets(capture, targets, indices)
        except EvidenceDependencyError as error:
            if set(indices) == set(range(len(capture.media))):
                raise
            visible_targets(capture, targets, range(len(capture.media)))
            raise PublicInputGap(['rgb'], f'Include a certified evaluation view showing the {role}') from error
    return available


def full_containment(capture, p):
    from capabilities.dataset_authoring.evidence_dependency import ParameterError

    entities = capture.entities()
    require_container_source('C68-T02', entities)
    available = visible_containment_targets(capture)
    for role, targets in available.items():
        if p[role] not in targets:
            raise ParameterError(role, f'Choose a visible {role} in the bound observations or select another '
                                 'certified view. Available IDs: ' + ', '.join(targets[:6]),
                                 actual=p[role], candidates=targets[:6])
    inner = _interior(entity(entities, p['container']))
    return {'value': _contained(entity(entities, p['object']), inner)}


def container_members(capture, p):
    from capabilities.dataset_authoring.evidence_dependency import PublicInputGap

    entities = capture.entities()
    require_container_source('C68-T03', entities)
    inner = _interior(entity(entities, p['container']))
    indices = p['views']
    if not isinstance(indices, list) or len(set(indices)) < 2:
        raise ValueError('Supply multiple distinct public view indices')
    if not set(indices) <= set(_evaluation_views(capture)):
        raise PublicInputGap(['rgb'], 'Include each declared container view in the evaluation packet')
    views = [capture.view(index) for index in indices]
    if any(not any(visible(view, key) for view in views) for key in entities):
        raise ValueError('Show the container and every candidate in the public views')
    return {'ids': sorted(key for key, row in entities.items()
                          if key != p['container'] and _contained(row, inner))}


def insertion(capture, p):
    """A fixed-pose box follows the stated vertical path through an open top."""
    entities = capture.entities()
    require_container_source('C10-T02', entities)
    cavity = _interior(entity(entities, p['container']))
    bounds = axis_aligned_solid_box(entity(entities, p['object']))
    margin = p['clearance']
    scene = p['scene']
    if (not isinstance(scene, dict) or set(scene) != {'start_m', 'end_m'}
            or type(margin) not in (float, int) or not math.isfinite(margin) or margin < 0):
        raise ValueError('Declare the complete vertical insertion in metres with a nonnegative margin')
    start, end = (np.asarray(scene[field], dtype=float) for field in ('start_m', 'end_m'))
    half = (bounds[1] - bounds[0]) / 2 + margin
    if (start.shape != (3,) or end.shape != (3,) or not np.isfinite([start, end]).all()
            or not np.array_equal(start[:2], end[:2]) or start[2]-half[2] < cavity[1, 2]):
        raise ValueError('The insertion must start above the rim and descend vertically')
    if np.any(end-half < cavity[0]-1e-9) or np.any(end+half > cavity[1]+1e-9):
        return {'value': False}
    # A vertical sweep is exactly the prism between the two inflated extremal faces.
    for key, row in entities.items():
        if key in (p['container'], p['object']):
            continue
        low, high = axis_aligned_solid_box(row)
        if np.all(np.minimum(high, start+half) - np.maximum(low, end-half) > 1e-9):
            return {'value': False}
    return {'value': True}


def projected_visibility(capture, index, identifier):
    """Keep exact pixel counts so public rules and private replay share one domain."""
    box = axis_aligned_solid_box(entity(capture.entities(), identifier))
    projected = np.vstack(list(projection_tiles(capture, index, [box])))
    pixels = _pixels(capture, index, identifier)
    denominator = int(projected.sum())
    if denominator < 16 or (pixels & ~projected).any():
        raise ValueError('The accepted segmentation must fit a resolvable projected box')
    return {'index': index, 'frame_id': capture.view(index)['frame_id'],
            'image_size_px': [pixels.shape[1], pixels.shape[0]],
            'visible_px': int(pixels.sum()), 'projected_px': denominator}


def _fraction(capture, index, identifier):
    measured = projected_visibility(capture, index, identifier)
    return measured['visible_px'] / measured['projected_px']


def compare_visibility(capture, p):
    from capabilities.dataset_authoring.measurement_inputs import check_operands

    check_operands('C28-T01', p, complete=True)
    capture.distinct_views([p['viewA'], p['viewB']])
    views = {role: projected_visibility(capture, p['view' + role], p['object']) for role in ('A', 'B')}
    a, b = (Fraction(view['visible_px'], view['projected_px']) for view in views.values())
    epsilon = Fraction(str(p['epsilon']))
    label = 'same' if abs(a-b) <= epsilon else 'A' if a > b else 'B'
    capture.measurement_proof = {
        'schema': 'benchforge.projected-visibility/v1',
        'object': p['object'], 'views': views,
        'domain': 'in-frame projected box pixels', 'unit': 'fraction',
        'comparison': 'absolute difference <= epsilon', 'epsilon': p['epsilon'],
        'precision': 'exact integer pixel ratios', 'visibility': 'private', 'label': label,
    }
    return {'label': label}


def region_count(capture, p):
    region = p['region']
    left, top, right, bottom = region['bounds_px']
    threshold = region['min_visible_fraction']
    if (any(type(x) not in (int, float) or not math.isfinite(x) for x in (left, top, right, bottom, threshold))
            or left >= right or top >= bottom or not 0 <= threshold < 1):
        raise ValueError('Specify a closed pixel rectangle and visible fraction threshold in [0,1)')
    view = capture.view(0)
    camera = view['camera']
    pose = transform(camera)
    intrinsic = calibrated_intrinsics(camera['K'])
    offset = pixel_center_offset(camera)
    count = 0
    for key, row in capture.entities().items():
        if row.get('kind') != p['category'] or not visible(view, key):
            continue
        origin = axis_aligned_solid_box(row).mean(axis=0)
        x, y, back = pose[:3, :3] @ (origin - pose[3, :3])
        if back >= 0:
            continue
        u, v = (intrinsic @ [x / -back, y / back, 1])[:2] - offset
        if left <= u <= right and top <= v <= bottom and _fraction(capture, 0, key) > threshold:
            count += 1
    return {'value': count}


def _visible_samples(capture, index, identifier, points):
    view = capture.view(index)
    if view['depth_kind'] != 'optical_axis_z_m':
        raise ValueError('Projected surface samples require optical-axis depth')
    mask = _pixels(capture, index, identifier)
    depth, valid = [capture.array(view, channel) for channel in ('depth', 'valid')]
    if depth.shape != mask.shape or valid.shape != mask.shape:
        raise ValueError('Use aligned depth, validity and instance evidence')
    camera = view['camera']
    pose = transform(camera)
    optical = ((points - pose[3, :3]) @ pose[:3, :3].T) * [1, -1, -1]
    optical = optical[optical[:, 2] > 1e-6]
    uvz = optical @ calibrated_intrinsics(camera['K']).T
    uv = uvz[:, :2] / uvz[:, 2:3] - pixel_center_offset(camera)
    x, y = np.floor(uv + .5).astype(int).T
    inside = (x >= 0) & (x < mask.shape[1]) & (y >= 0) & (y < mask.shape[0])
    x, y = x[inside], y[inside]
    if not len(x):
        raise ValueError('Both views must contain projected samples')
    same_depth = np.abs(depth[y, x] - optical[inside, 2]) <= _SURFACE_DEPTH_TOLERANCE_M
    return int(np.count_nonzero(mask[y, x] & valid[y, x] & same_depth))


def visible_surface_samples(capture, index, identifier):
    low, high = axis_aligned_solid_box(entity(capture.entities(), identifier))
    if np.min(high-low) <= 2 * _SURFACE_DEPTH_TOLERANCE_M:
        raise ValueError('Opposite faces must be separated beyond the depth tolerance')
    # One identical 8 x 8 cell-centre lattice on each face for both cameras.
    lattice = (np.arange(_SURFACE_GRID) + .5) / _SURFACE_GRID
    points = []
    for axis in range(3):
        for side in (0., 1.):
            coords = [lattice, lattice, lattice]
            coords[axis] = [side]
            points.extend(np.stack(np.meshgrid(*coords), axis=-1).reshape(-1, 3))
    samples = low + np.asarray(points) * (high-low)
    return _visible_samples(capture, index, identifier, samples)


def surface_count(capture, p):
    from capabilities.dataset_authoring.measurement_inputs import check_operands

    check_operands('C28-T02', p, complete=True)
    views = p['views']
    capture.distinct_views(views.values())
    scores = {key: visible_surface_samples(capture, index, p['object']) for key, index in views.items()}
    if len(set(scores.values())) != 2:
        raise ValueError('The two surface counts are tied')
    capture.measurement_proof = {
        'schema': 'benchforge.surface-visibility/v1', 'object': p['object'],
        'views': {key: {'index': index, 'frame_id': capture.view(index)['frame_id'],
                        'visible_samples': scores[key]} for key, index in views.items()},
        'samples_per_face': _SURFACE_GRID ** 2, 'depth_tolerance_m': _SURFACE_DEPTH_TOLERANCE_M,
        'unit': 'sample', 'visibility': 'private',
    }
    return {'choice_id': max(scores, key=scores.get)}


PROGRAMS = {'C10-T02': insertion, 'C11-T02': region_count, 'C28-T01': compare_visibility,
            'C28-T02': surface_count, 'C63-T01': eye_visibility, 'C63-T02': eye_visibility, 'C65-T01': contour_class,
            'C68-T02': full_containment, 'C68-T03': container_members}
