"""Measured optical depths, metric ranges and marked point ordering."""
import json
import math

import numpy as np

from capabilities.data_acquisition.measurements.public_measurements import calibrated_intrinsics, pixel_center_offset
from capabilities.dataset_authoring.fixed_native import center, entity, pixel_depth, transform
from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box, visible
from capabilities.dataset_authoring.route_graph import labeled_values


METRE_CHOICE_TEMPLATES = frozenset({'C02-T02', 'C03-T03'})
PIXEL_DEPTH_TEMPLATES = frozenset({'C06-T01', 'C06-T02', 'C06-T03'})


def bind_pixel_depth_question(template_id, parameters, spec, media_count):
    """Use one frozen query for both the public pixel locations and the oracle."""
    if media_count != 1:
        raise ValueError('A pixel-depth query needs exactly one certified source frame')
    points = parameters.get('points')
    minimum, maximum = (3, 7) if template_id == 'C06-T03' else (4, 8)
    if not isinstance(points, list) or not minimum <= len(points) <= maximum:
        raise ValueError(f'Specify {minimum} to {maximum} points plus one reference')

    def describe(point):
        if not isinstance(point, dict):
            raise ValueError('Each depth point needs an ID, row and column')
        label, row, column = (point.get(field) for field in ('id', 'row', 'column'))
        if (not isinstance(label, str) or not label.strip() or not label.isprintable()
                or type(row) is not int or row < 0 or type(column) is not int or column < 0):
            raise ValueError('Use nonempty point IDs and zero-based integer pixel coordinates')
        return label, row, column

    reference = describe(parameters.get('reference'))
    marks = [describe(point) for point in points]
    if (len({label for label, _, _ in [reference, *marks]}) != len(marks) + 1
            or len({(row, col) for _, row, col in [reference, *marks]}) != len(marks) + 1):
        raise ValueError('Depth query IDs and pixels must each be distinct')

    def display(point):
        label, row, column = point
        return f'{json.dumps(label, ensure_ascii=False)} ({row}, {column})'

    rules = ['Read the attached depth raster at the stated zero-based (row, column) coordinates. '
             'Depth is positive along the optical axis and measured in metres.']
    if template_id == 'C06-T03':
        stem = 'Order the listed points and the reference by increasing optical-axis depth.'
        rules.append('Include the reference in the sequence.')
        response = 'Return a JSON object with the field "sequence" containing the ordered point IDs.'
    else:
        stem = 'Group the listed points by optical-axis depth relative to the reference.'
        rules.append('Exclude the reference from the groups. Sort the nearer and farther groups by increasing depth.')
        if template_id == 'C06-T02':
            epsilon = parameters.get('epsilon')
            if type(epsilon) not in (int, float) or not math.isfinite(epsilon) or epsilon < 0:
                raise ValueError('Specify a finite, nonnegative same-depth tolerance in metres')
            rules.append(f'Depths within {epsilon} metres of the reference belong to the same-depth group.')
            order = 'nearer, same-depth, farther'
        else:
            order = 'nearer, farther'
        response = (f'Return a JSON object with the field "groups", in this order: {order}. '
                    'Use an empty array for each empty group.')
    return {**spec, 'stem': stem, 'context': ['Reference point: ' + display(reference),
                                             'Query points: ' + ', '.join(map(display, marks))],
            'conditions': rules, 'response': response, 'options': [],
            'media_labels': ['Source view for the attached depth raster']}



def _choice_identifier(row):
    identifier = row.get('id', row.get('choice_id'))
    if 'choice_id' in row and identifier != row['choice_id']:
        raise ValueError('Conflicting id and choice_id in distance option')
    return identifier


def normalize_metre_options(options):
    """Accept explicit flat measurements alongside the canonical nested records."""
    if not isinstance(options, list) or not any(isinstance(row, dict) and 'unit' in row for row in options):
        return options
    result = []
    for row in options:
        if not isinstance(row, dict) or not row.keys() <= {'id', 'choice_id', 'value', 'value_m', 'unit', 'display_text'}:
            raise ValueError('Use explicit ID, value and metre unit for each flat distance option')
        identifier, unit = _choice_identifier(row), row.get('unit')
        value = row.get('value', row.get('value_m'))
        if (not isinstance(identifier, str) or not identifier.strip() or unit != 'm'
                or type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                or ('value_m' in row and (type(row['value_m']) not in (int, float) or row['value_m'] != value))):
            raise ValueError('Distance options require unique IDs, positive finite values and explicit metre units')
        result.append({'id': identifier, 'value': {'value': value, 'unit': 'm'}})
    if len({row['id'] for row in result}) != len(result):
        raise ValueError('Distance options require unique public IDs')
    return result


def metre_options(options):
    measurements = {}
    for key, option in labeled_values(options, 'options'):
        if not isinstance(key, str) or not key.strip() or not isinstance(option, dict) or option.get('unit') != 'm':
            raise ValueError('Distance options require IDs and explicit metre units')
        value = option.get('value')
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError('Distance candidates must be positive finite numbers')
        measurements[key] = value
    return measurements


def render_metre_options(options, authored):
    measurements = metre_options(options)
    def identifier(entry):
        if isinstance(entry, str):
            return entry.partition(':')[0].strip()
        if isinstance(entry, dict):
            key = _choice_identifier(entry)
            return key if isinstance(key, str) else None
        return None

    order = [identifier(entry) for entry in authored] if isinstance(authored, list) else []
    if len(order) != len(measurements) or set(order) != measurements.keys():
        order = list(measurements)
    return [f'{key}: {measurements[key]} m' for key in order]


def _metre_choice(p, target, count=None):
    measurements = metre_options(p['options'])
    if len(measurements) < 2 or (count and len(measurements) != count):
        raise ValueError('Provide the declared number of metric distance candidates')
    values = sorted(measurements.values())
    errors = sorted((abs(value-target), key) for key, value in measurements.items())
    if (any(b-a <= 1e-6 for a, b in zip(values, values[1:])) or errors[0][0] > 1e-6
            or errors[1][0] <= 1e-6):
        raise ValueError('One distinct candidate must match the measured distance within one micrometre')
    return {'choice_id': errors[0][1]}


def depth_candidate(capture, p):
    return _metre_choice(p, pixel_depth(capture, p)['value'], 4)


def ray_distance(capture, p):
    z = pixel_depth(capture, p)['value']
    camera = capture.view(0)['camera']
    uv = np.array([p['pixel']['column'], p['pixel']['row']]) + pixel_center_offset(camera)
    ray = np.linalg.solve(calibrated_intrinsics(camera['K']), [*uv, 1])
    if np.linalg.norm(ray[:2]) <= 1e-9:
        raise ValueError('Select an off-axis pixel for ray distance')
    return {'value': math.hypot(*(z * ray)), 'unit': 'm'}


def _camera_centres(capture, ids):
    view = capture.view(0)
    pose = transform(view['camera'])
    entities = capture.entities()
    positions = {}
    for identifier in ids:
        if not isinstance(identifier, str) or identifier in positions or not visible(view, identifier):
            raise ValueError('Use distinct visible target IDs in the first public frame')
        local = pose[:3, :3] @ (center(entities, identifier) - pose[3, :3])
        if local[2] >= 0:
            raise ValueError('The target center must be in front of the camera')
        positions[identifier] = local
    return positions


def surface_distance(capture, p):
    key = p['object']
    _camera_centres(capture, [key])
    row = entity(capture.entities(), key)
    if row['geometry_parts']['source'] != 'executed_primitive_construction':
        raise ValueError('Nearest surface requires certified solid geometry')
    lower, upper = axis_aligned_solid_box(row)
    origin = transform(capture.view(0)['camera'])[3, :3]
    distance = math.dist(origin, np.clip(origin, lower, upper))
    if not distance:
        raise ValueError('The camera must be outside the measured solid')
    return {'value': distance, 'unit': 'm'}


def centre_candidate(capture, p):
    key = p['object']
    local = _camera_centres(capture, [key])[key]
    return _metre_choice(p, math.hypot(*local))


def _ordered(values):
    ordered = sorted(values, key=values.get)
    if any(values[b] - values[a] <= 1e-6 for a, b in zip(ordered, ordered[1:])):
        raise ValueError('Cannot order tied or unresolved distances')
    return ordered


def nearer_centre(capture, p):
    positions = _camera_centres(capture, [p['A'], p['B']])
    return {'choice_id': _ordered({key: math.hypot(*xyz) for key, xyz in positions.items()})[0]}


def centre_order(capture, p):
    if (not isinstance(p['objects'], list) or not 3 <= len(p['objects']) <= 6
            or not all(isinstance(key, str) for key in p['objects'])):
        raise ValueError('parameters.objects requires 3 to 6 visible entity ID strings from the first public '
                         'frame. Keep region coordinates and descriptions in the presentation.')
    positions = _camera_centres(capture, p['objects'])
    return {'sequence': _ordered({key: -xyz[2] for key, xyz in positions.items()})}


def _samples(capture, p, low, high):
    if not isinstance(p['points'], list) or not low <= len(p['points']) <= high:
        raise ValueError(f'Expected {low} to {high} marked points plus a reference')
    samples, pixels = {}, set()
    for point in [p['reference'], *p['points']]:
        if not isinstance(point, dict):
            raise ValueError('Declare each point by ID, row and column')
        key = point.get('id')
        z = pixel_depth(capture, {'pixel': point})['value']
        pixel = point['row'], point['column']
        if not isinstance(key, str) or not key.strip() or key in samples or pixel in pixels:
            raise ValueError('Depth markers need distinct IDs and distinct pixels')
        pixels.add(pixel)
        samples[key] = z
    return samples


def reference_groups(capture, p):
    samples = _samples(capture, p, 4, 8)
    ref = samples.pop(p['reference']['id'])
    epsilon = p['epsilon']
    if type(epsilon) not in (int, float) or not math.isfinite(epsilon) or epsilon < 0:
        raise ValueError('Declare a finite nonnegative depth tolerance in metres')
    front = {k: z for k, z in samples.items() if z < ref-epsilon}
    back = {k: z for k, z in samples.items() if z > ref+epsilon}
    same = sorted(samples.keys() - front.keys() - back.keys())
    return {'groups': [_ordered(front), same, _ordered(back)]}


def pixel_order(capture, p):
    return {'sequence': _ordered(_samples(capture, p, 3, 7))}


PROGRAMS = {
    'C02-T02': depth_candidate, 'C02-T03': ray_distance,
    'C03-T02': surface_distance, 'C03-T03': centre_candidate,
    'C05-T02': nearer_centre, 'C05-T03': centre_order,
    'C06-T02': reference_groups, 'C06-T03': pixel_order,
}
