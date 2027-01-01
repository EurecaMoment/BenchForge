"""Certified box dimensions with checks against their observed image scale."""
import math
import numpy as np

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
from capabilities.dataset_authoring.fixed_native import entity, transform
from capabilities.dataset_authoring.native_primitives import certified_surface_box, visible
from capabilities.dataset_authoring.stock_scene_variants import projection_tiles
from capabilities.dataset_authoring.stock_visibility_variants import _pixels


SPAN_SOURCE_DOMAINS = {
    'C07-T03': ('certified thin board in the 2 to 50 mm range', 1),
    'C09-T02': ('certified thin boards with distinct thicknesses', 3),
    'C09-T03': ('certified single solid boxes with distinct longest dimensions', 2),
}


def _extent(row, *, thickness):
    bounds = certified_surface_box(row)
    lengths = bounds[1] - bounds[0]
    axis = int(np.argmin(lengths) if thickness else np.argmax(lengths))
    if thickness and sorted(lengths)[1] <= 2 * lengths[axis]:
        raise ValueError('Use a thin board with a uniquely identified thickness')
    return bounds, axis, float(lengths[axis])


def _distinct_targets(measured):
    result = []
    previous = -math.inf
    for value, identifier in sorted(measured):
        if value - previous > 1e-6:
            result.append(identifier)
            previous = value
    return result


def span_source_targets(template_id, entities):
    """Find one stable representative for each measurably distinct span."""
    measured = []
    for identifier, row in entities.items():
        try:
            _, _, value = _extent(row, thickness=template_id != 'C09-T03')
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        if template_id != 'C07-T03' or .002-1e-9 <= value <= .05+1e-9:
            measured.append((value, identifier))
    return _distinct_targets(measured)


def _measured_extent(capture, identifier, *, thickness):
    row = entity(capture.entities(), identifier)
    bounds, axis, extent = _extent(row, thickness=thickness)
    view = capture.view(0)
    if not visible(view, identifier):
        raise ValueError('The target must be visible in the calibrated image')
    pose = transform(view['camera'])
    intrinsic = calibrated_intrinsics(view['camera']['K'])
    center = bounds.mean(axis=0)
    endpoints = np.tile(center, (2, 1))
    endpoints[:, axis] = bounds[:, axis]
    optical = ((endpoints - pose[3, :3]) @ pose[:3, :3].T) * [1, -1, -1]
    if min(optical[:, 2]) <= 0:
        raise ValueError('The measured extent must lie in front of the camera')
    projected = optical @ intrinsic.T
    a, b = projected[:, :2] / projected[:, 2:3]
    pixels = _pixels(capture, 0, identifier)
    footprint = np.vstack(list(projection_tiles(capture, 0, [bounds])))
    if (math.dist(a, b) < 2 or not pixels.any() or not np.array_equal(pixels, footprint)
            or pixels[[0, -1], :].any() or pixels[:, [0, -1]].any()):
        raise ValueError('Require a resolved, complete and unoccluded target silhouette')
    rows, cols = np.nonzero(pixels)
    image_span = int(max(np.ptp(rows), np.ptp(cols))) + 1
    return extent, image_span


def board_thickness(capture, p):
    metres, _ = _measured_extent(capture, p['object'], thickness=True)
    if not .002-1e-9 <= metres <= .05+1e-9:
        raise ValueError('Board thickness must lie in the 2 to 50 mm range')
    return {'value': metres * 1000, 'unit': 'mm'}


def thickness_order(capture, p):
    ids = p['objects']
    if not isinstance(ids, list) or not 3 <= len(ids) <= 5 or len(set(ids)) != len(ids):
        raise ValueError('Identify three to five distinct boards')
    values = {key: _measured_extent(capture, key, thickness=True)[0] for key in ids}
    order = sorted(values, key=values.get)
    if any(values[b]-values[a] <= 1e-6 for a, b in zip(order, order[1:])):
        raise ValueError('The board thicknesses must be distinguishable')
    return {'sequence': order}


def _inverted(first, width_a, second, width_b):
    return abs(first-second) > 1e-6 and (width_a-width_b) * (first-second) < 0


def inverted_scale(capture, p):
    a, b = p['A'], p['B']
    first, width_a = _measured_extent(capture, a, thickness=False)
    second, width_b = _measured_extent(capture, b, thickness=False)
    if not _inverted(first, width_a, second, width_b):
        raise ValueError('Actual and apparent longest dimensions must be strictly reversed')
    return {'choice_id': a if first > second else b}


def span_view_targets(capture, program):
    """Return an admissible example, checking every possible substitute for a hidden target."""
    description, minimum = SPAN_SOURCE_DOMAINS[program]
    entities = capture.entities()
    domain = span_source_targets(program, entities)
    if len(domain) < minimum:
        raise EvidenceDependencyError(
            f'This capture lacks {minimum} eligible measurement targets: {description}. '
            'Use a compatible accepted capture or another executable measurement.',
            'native_entity_geometry', attribute=program, required=minimum, available=len(domain))
    if not capture.media:
        return domain[:8]
    visible_spans = []
    for identifier in entities:
        try:
            extent, width = _measured_extent(capture, identifier, thickness=program != 'C09-T03')
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        if program == 'C07-T03' and not .002-1e-9 <= extent <= .05+1e-9:
            continue
        if program == 'C09-T03':
            for other, other_width, key in visible_spans:
                if _inverted(extent, width, other, other_width):
                    return sorted([key, identifier])
            visible_spans.append((extent, width, identifier))
        else:
            visible_spans.append((extent, identifier))
            distinct = _distinct_targets(visible_spans)
            if len(distinct) >= minimum:
                return sorted(distinct)
    need = (' a strictly reversed apparent and physical ordering' if program == 'C09-T03'
            else f' {minimum} distinct, fully visible board thicknesses')
    raise EvidenceDependencyError(
        'Choose a different calibrated first view with complete, unoccluded silhouettes and' + need + '.',
        'public_view_binding', required=minimum, measurement=program, checked_views=1)


PROGRAMS = {'C07-T03': board_thickness, 'C09-T02': thickness_order, 'C09-T03': inverted_scale}
