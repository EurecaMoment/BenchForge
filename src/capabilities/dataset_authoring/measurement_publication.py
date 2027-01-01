"""Publish contracted measurement operands from accepted native observations."""
import json
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from capabilities.data_acquisition.measurements.public_measurements import (
    backproject_center, pixel_center_offset,
)
from capabilities.dataset_authoring.assessment_input_contracts import (
    _role_terms, contract_for_template, input_role, raw_references, validate_reference_payload,
)
from capabilities.dataset_authoring.native_axis import longest_span_inputs, size_measurement_card
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.task_catalog.execution_support import execution_template_id
from storage.artifacts import write


REGION_TABLE = 'Polygon and candidate centers in first-image pixels [column, row] by ID: '
CENTER_TABLE = 'Marker data [column, row, du_px, dv_px, dz_m]: '
CENTER_RULE = ('For each marker, read the surface depth in metres at its zero-based column and row. '
               'Add dz_m to obtain the axial depth of the geometric center. '
               'Add the calibration pixel-center offset and [du_px, dv_px] to [column, row] '
               'before backprojecting this center with K.')


def _with_table(spec, prefix, values):
    context = [line for line in spec.get('context', ()) if not line.startswith(prefix)]
    line = prefix + json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    return {**spec, 'context': [*context, line]}


def publish_region(capture, parameters, spec):
    """Show the exact operands of polygon membership without exposing the membership result."""
    from capabilities.dataset_authoring.fixed_geometry import region_operands
    from capabilities.dataset_authoring.measurement_roles import public_candidate_id

    polygon, projected = region_operands(capture, parameters)
    if not projected:
        raise ValueError('Choose a view with visible candidates whose centers project in front of the camera.')
    options = spec.get('options') or sorted(projected)
    identifiers = [public_candidate_id(line) for line in options]
    if len(identifiers) != len(projected) or set(identifiers) != projected.keys():
        raise ValueError('List the complete projected candidate set as ID: label. '
                         'Declare parameters.candidates to measure a subset.')
    return _with_table({**spec, 'options': options}, REGION_TABLE,
                       {'polygon': polygon, 'centers': {key: projected[key] for key in identifiers}})


def publish_centers(capture, index, labels, projections, spec):
    """Specify a correction to the public surface sample, never the world center or final answer."""
    from capabilities.dataset_authoring.fixed_native import center, optical_rotation, transform

    camera = capture.view(index)['camera']
    offset = pixel_center_offset(camera)
    origin = transform(camera)[3, :3]
    rotation = optical_rotation(camera)
    entities = capture.entities()
    values = {}
    for row in projections:
        key = row['object_id']
        x, y = row['pixel']['column'], row['pixel']['row']
        native = row['center_observation']
        surface = row['surface_observation']
        # Use precisely the float32 sample written to the public TIFF.
        depth = float(np.float32(surface['axial_depth_m']))
        du, dv = np.asarray(native['pixel_uv']) - surface['pixel_uv']
        dz = native['axial_depth_m'] - depth
        values[labels[key]] = [x, y, du, dv, dz]
        observation = {'pixel_uv': [x, y] + offset + [du, dv], 'axial_depth_m': depth + dz,
                       'source': 'projected_native_aabb_center'}
        point = backproject_center(observation, camera, reference=False)
        if not np.allclose(rotation @ point + origin, center(entities, key), rtol=0, atol=1e-6):
            raise ValueError('The public depth correction cannot reproduce the measured center. '
                             'Use another calibrated view of the same objects.')
    spec = _with_table(spec, CENTER_TABLE, values)
    return {**spec, 'conditions': list(dict.fromkeys([*spec['conditions'], CENTER_RULE]))}


def _local_extent_grid(spans_m):
    """Render two scaled orthographic projections of the same local box."""
    spans_cm = tuple(100 * value for value in spans_m)
    interval = 10 ** math.floor(math.log10(max(spans_cm) / 6))
    cell_cm = math.ceil(max(spans_cm) / (6 * interval)) * interval
    per_cell = 62
    image = Image.new('RGB', (930, 480), 'white')
    draw = ImageDraw.Draw(image)
    heading = ImageFont.load_default(size=20)
    tick_font = ImageFont.load_default(size=14)
    draw.text((465, 18), 'Object-local bounding-box projections', fill='#17252f',
              anchor='mt', font=heading)
    baseline = 410
    for panel, vertical in enumerate(('Y', 'Z')):
        origin = 67 + panel * 460
        draw.text((origin + 3 * per_cell, 62), f'Local X and {vertical}', fill='#17252f',
                  font=heading, anchor='mt')
        for mark in range(7):
            offset = mark * per_cell
            draw.line((origin + offset, baseline, origin + offset, baseline - 6 * per_cell),
                      fill='#a4adb3')
            draw.line((origin, baseline - offset, origin + 6 * per_cell, baseline - offset),
                      fill='#a4adb3')
            draw.text((origin + offset, baseline + 8), f'{mark * cell_cm:g}', fill='#17252f',
                      anchor='mt', font=tick_font)
            if mark:
                draw.text((origin - 7, baseline - offset), f'{mark * cell_cm:g}', fill='#17252f',
                          anchor='rm', font=tick_font)
        width = round(spans_cm[0] / cell_cm * per_cell)
        height = round(spans_cm[1 + panel] / cell_cm * per_cell)
        draw.rectangle((origin, baseline - height, origin + width, baseline),
                       outline='#11589b', width=2)
        draw.text((origin + 3 * per_cell, baseline + 35), 'X (cm)', fill='#17252f',
                  anchor='mt', font=tick_font)
        draw.text((origin - 45, 70), f'{vertical} (cm)', fill='#17252f', font=tick_font)
    return image, cell_cm


def _publish_local_extent(record, receipt, output, published):
    derivation = (record.get('provenance') or {}).get('derivation') or {}
    spans, dependencies = longest_span_inputs(record, receipt, derivation.get('entity_id'))
    key = ('local_extent_grid', spans)
    entry = published.get(key)
    if entry is None:
        image, cell_cm = _local_extent_grid(spans)
        path = (output / f'local_extent_grid_{len(published) + 1}.png').resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
        published[key] = entry = (path, cell_cm)
    path, cell_cm = entry

    media, assets = record.get('media', []), list(record.get('assets', []))
    spec = record['question_spec']
    label = 'Scaled local X–Y and X–Z bounding-box projections'
    ref = {'source': 'assets', 'index': len(assets), 'label': label, 'representation': 'image'}
    record['assets'] = [*assets, str(path)]
    record['question_spec'] = {
        **spec, 'stem': 'What is the longest edge of the object-local bounding box, in centimetres?',
        'context': ['The two projections use the same physical scale and show the X, Y and Z spans.'],
        'conditions': [f'Each grid interval is {cell_cm:g} cm. Read the box edges against the grid.',
                       'Use the object-local axes shown in the projections.'],
        'response': 'Return a JSON object with the numeric field "value" and the field "unit" set to "cm".',
        'options': [], 'media_labels': ['Source view'] * len(media),
        'observation_inputs': [ref], 'image_display': {
            'evaluation': [{key: ref[key] for key in ('source', 'index', 'label')}], 'related': []},
    }
    record['provided_information'] = ['Two orthographic bounding-box projections on a common centimetre grid.']
    return dependencies


def publish_certified_measurements(record, template, receipt, output, published):
    if execution_template_id(template) == 'C07-T02' and 'operator_program' not in template:
        return _publish_local_extent(record, receipt, output, published)
    policy = contract_for_template(template['id'])
    if (execution_template_id(template) != 'C09-T01' or not policy
            or 'measurement_card' not in policy['required_roles']):
        return set()
    spec = record['question_spec']
    media, assets = record.get('media', []), list(record.get('assets', []))
    presentation = validate_spec(spec, record['parameters'], len(media), assets)
    row = {'template_id': template['id'], 'media': media, 'assets': assets,
           'question_presentation': presentation}
    entries = raw_references(row)
    references = [ref for ref in entries if input_role(row, ref) != 'measurement_card']
    replaced = [ref for ref in entries if ref not in references]
    if len(replaced) > 1:
        raise ValueError('Bind one measurement card to the native object comparison')
    card, dependencies = size_measurement_card(record, receipt)
    key = json.dumps(card, sort_keys=True)
    reference = {'source': 'assets', 'index': replaced[0]['index'] if replaced else len(assets),
                 'label': 'Measured local-axis spans in metres (X, Y, Z)',
                 'representation': 'public_json', 'role': 'measurement_card'}
    validate_reference_payload(reference, card)
    path = published.get(key)
    if path is None:
        path = (output / f'measurement_card_{len(published) + 1}.json').resolve()
        write(path, card)
        published[key] = path
    if replaced:
        assets[reference['index']] = str(path)
    else:
        assets.append(str(path))
    references.append(reference)
    record['assets'] = assets
    record['question_spec'] = {**spec, 'observation_inputs': references}
    if display := spec.get('image_display'):
        record['question_spec']['image_display'] = {**display, 'evaluation': [
            {key: ref[key] for key in ('source', 'index', 'label')}
            for ref in references if ref['representation'] == 'image']}
    # This metadata describes the delivered inputs. Keep authored givens that
    # do not describe an excluded modality and publish the actual operands.
    excluded = [pattern for role, pattern in _role_terms().items() if role not in policy['allowed_roles']]
    provided = record['provided_information']
    if isinstance(provided, str):
        provided = [provided]
    description = 'The measurement card contains the three measured local-axis spans for each candidate object.'
    record['provided_information'] = [description, *[
        line for line in provided if line != description and not any(pattern.search(line) for pattern in excluded)
    ]]
    return dependencies
