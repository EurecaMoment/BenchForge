"""Publish allowed camera observations from the exact frames accepted in S3."""
import json
import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from capabilities.data_acquisition.measurements.public_measurements import (
    calibrated_intrinsics, pixel_center_offset,
)
from capabilities.dataset_authoring.assessment_input_contracts import (
    CALIBRATION_SCHEMA, contract_for_row, input_role, validate_reference_payload,
)
from capabilities.dataset_authoring.evidence_contract import open_workspace_source
from capabilities.dataset_authoring.fixed_native import Capture, center_projections, optical_rotation, transform
from capabilities.dataset_authoring.measurement_publication import (
    CENTER_RULE, CENTER_TABLE, REGION_TABLE, publish_centers, publish_region,
)
from capabilities.dataset_authoring.observation_inputs import RGBD_ATTACHMENT_ROLES, required_rgbd_roles
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.replay_cache import cached_file, version
from capabilities.dataset_authoring.stock_depth import PIXEL_DEPTH_TEMPLATES
from capabilities.task_catalog.execution_support import execution_template_id
from capabilities.task_catalog.measurement_roles import DISTANCE_PROGRAMS
from service_access.access_scope import current_access
from storage.artifacts import read, write


class InvalidQuestionPresentation(ValueError):
    """The public question must be valid before its observations can be bound."""


def _readable_calibration(path, accepted):
    if current_access() is not None and path not in accepted:
        with open_workspace_source(path) as stream:
            payload = json.loads(stream.read(2 * 1024 * 1024))
    else:
        payload = read(path)
    validate_reference_payload({'role': 'calibration', 'representation': 'public_json'}, payload)
    return payload


def _matches_camera_calibration(card, camera):
    for key, read_expected in (
        ('K', lambda: calibrated_intrinsics(camera['K'])),
        ('pixel_center_offset_px', lambda: pixel_center_offset(camera)),
        ('T_world_camera_usd', lambda: transform(camera)),
        ('camera_rotation_to_world_3x3', lambda: optical_rotation(camera)),
    ):
        if key in card:
            expected = read_expected()
            actual = np.asarray(card[key], dtype=float)
            if actual.shape != expected.shape or not np.allclose(actual, expected, rtol=0, atol=1e-6):
                return False
    return True


def _write_depth(capture, view, size, path, role):
    if view.get('depth_kind') != 'optical_axis_z_m':
        raise ValueError('Public depth requires certified positive optical-axis depth')
    try:
        depth = capture.array(view, 'depth')
        valid = capture.array(view, 'valid')
    except (ValueError, KeyError, FileNotFoundError) as error:
        raise ValueError('The exact certified RGB frame has no matching native depth and validity channels') from error
    if depth.shape != tuple(reversed(size)) or depth.shape != valid.shape:
        raise ValueError('Certified depth and validity dimensions differ from the public image')
    valid = valid.astype(bool) & np.isfinite(depth) & (depth > 0)
    if not valid.any():
        raise ValueError('The certified RGB frame has no valid public depth pixels')
    data = np.where(valid, depth, 0).astype(np.float32) if role == 'depth' else valid.astype(np.uint8) * 255
    path.parent.mkdir(parents=True, exist_ok=True)
    if role == 'depth':
        Image.fromarray(data).save(path, compression='tiff_deflate')
    else:
        Image.fromarray(data).save(path)


def _depth_unit(capture, view, files, *, require_match=False):
    """Confirm all supplied depth channels match the native frame when it is unambiguous."""
    if not files:
        return None
    mismatch = ('A public depth attachment does not match the certified RGB frame. '
                'Use its optical-axis depth in metres or millimetres with invalid pixels set to zero, '
                'or omit the depth attachment so BenchForge can publish it from the accepted frame.')
    if view.get('depth_kind') != 'optical_axis_z_m':
        if require_match:
            raise ValueError(mismatch)
        return None
    try:
        depth = capture.array(view, 'depth')
        valid = capture.array(view, 'valid').astype(bool) & np.isfinite(depth) & (depth > 0)
    except (ValueError, KeyError, FileNotFoundError) as error:
        if require_match:
            raise ValueError(mismatch) from error
        return None
    if depth.shape != valid.shape or not valid.any():
        if require_match:
            raise ValueError(mismatch)
        return None
    frame_version = tuple(sorted((str(path), version(path)) for path in capture.dependencies))

    def verify(path):
        def compare():
            with (open_workspace_source(path) if current_access() is not None and path not in capture.approved
                  else path.open('rb')) as stream, Image.open(stream) as image:
                pixels = np.asarray(image)
            if pixels.shape != depth.shape or np.any(pixels[~valid] != 0):
                return None
            if pixels.dtype.kind == 'f' and np.allclose(pixels[valid], depth[valid], rtol=0, atol=1e-6):
                return 'm'
            if pixels.dtype.kind in 'iu' and pixels.dtype.itemsize >= 2 and np.allclose(
                    pixels[valid] * .001, depth[valid], rtol=0, atol=.000501):
                return 'mm'
            return None

        return cached_file(path, 'verified_public_depth_unit', compare, binding=frame_version, capacity=16)

    units = {verify(path) for path in files}
    if None in units and require_match:
        raise ValueError(mismatch)
    units.discard(None)
    if len(units) > 1:
        raise ValueError('The certified frame has public depth attachments with conflicting metric encodings')
    return next(iter(units), None)



def _center_labels(template_id, parameters, presentation, aliases=None):
    """Map accepted measured IDs to explicit short names from the public question."""
    if template_id in ('C01-T01', 'C01-T02', 'C24-T01', 'C32-T01'):
        names = [parameters['A'], parameters['B']]
    elif template_id == 'C25-T01':
        names = [parameters[key] for key in 'ABC']
    elif template_id in DISTANCE_PROGRAMS and isinstance(parameters.get('objects'), list):
        from capabilities.dataset_authoring.measurement_roles import distance_targets

        names = distance_targets(parameters)
    elif template_id == 'C11-T01' and isinstance(parameters.get('counting_set'), list):
        names = [parameters['anchor'], *parameters['counting_set']]
    elif template_id == 'C24-T03' and isinstance(parameters.get('candidates'), list):
        names = [parameters['relation']['anchor'], *parameters['candidates']]
    elif aliases is not None and {'A', 'B'} <= parameters.keys():
        # Explicit center labels may also describe ordered spatial relations.
        # All participating roles must resolve to distinct measured entities.
        names = [parameters[key] for key in ('A', 'B', 'C') if key in parameters]
        if not all(isinstance(name, str) and name for name in names) or len(set(names)) != len(names):
            raise InvalidQuestionPresentation('Center markers require distinct measured entity IDs')
    else:
        return ()
    text = ' '.join([presentation['stem'], *presentation['context'],
                     *presentation['conditions'], *presentation['options']])
    mapped = dict.fromkeys(names)
    if aliases is not None and (not isinstance(aliases, dict) or set(aliases) != set(mapped)):
        raise InvalidQuestionPresentation('marker_labels must name each measured entity ID exactly once')
    for name in mapped:
        mapped[name] = aliases[name] if aliases is not None else name
    labels = tuple(mapped.values())
    if any(not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+(?: [A-Za-z0-9_.-]+)*', label)
           or len(label) > 36 or not re.search(rf'(?<!\w){re.escape(label)}(?!\w)', text, re.IGNORECASE)
           for label in labels) or len({label.casefold() for label in labels}) != len(labels):
        if aliases is not None:
            raise InvalidQuestionPresentation('marker_labels must use distinct short names from the public question')
        return ()
    return tuple(mapped.items())


def _center_projections(capture, index, labels):
    # Static settled centers must never be used to label a moving retained frame.
    if (len(labels) < 2 or capture.references and capture.references[index]
            or capture.root / 'evidence.json' not in capture.approved):
        return ()
    rows = center_projections(capture, index, [key for key, _ in labels])
    return rows if all(row['status'] == 'visible' for row in rows) else ()


def _marker_overlay(capture, index, markers, edges=None, *, layout=None):
    with Image.open(capture.media[index]) as source:
        image = source.convert('RGB')
    if edges is not None:
        if edges.shape != (image.height, image.width):
            raise InvalidQuestionPresentation('Instance masks must align with the certified RGB frame')
        image.paste((0, 255, 255), mask=Image.fromarray(edges))
    layout = layout or marker_layout(image.size, markers)
    if layout is None:
        return None
    font, placements = layout
    draw = ImageDraw.Draw(image)
    for label, x, y, box, text_x, text_y in placements:
        draw.rectangle(box, fill='black')
        draw.text((text_x, text_y), label, fill='white', font=font, anchor='lt')
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), outline='black', width=3)
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), outline='white')
    return image


def marker_layout(size, markers, *, font_size=None):
    """Plan the same non-overlapping labels for native selection and publication."""
    image_width, image_height = size
    placements = []
    font = ImageFont.load_default(size=font_size or max(13, min(size) // 42))
    occupied = []
    for x, y in markers.values():
        if not 5 <= x < image_width - 5 or not 5 <= y < image_height - 5:
            return None
        if any(left - 5 <= x <= right + 5 and top - 5 <= y <= bottom + 5
               for left, top, right, bottom in occupied):
            return None
        occupied.append((x - 5, y - 5, x + 5, y + 5))
    for label, (x, y) in markers.items():
        _, _, width, height = font.getbbox(label, anchor='lt')
        if width >= image_width - 6:
            return None
        text_x = min(max(3, x - width // 2), image_width - width - 4)
        side_y = min(max(3, y - height // 2), image_height - height - 3)
        positions = ((text_x, y - height - 10), (text_x, y + 10),
                     (x - width - 10, side_y), (x + 10, side_y))
        for text_x, text_y in positions:
            box = (text_x - 3, text_y - 3, text_x + width + 3, text_y + height + 2)
            if (box[0] < 0 or box[2] >= image_width or box[1] < 0 or box[3] >= image_height
                    or any(box[0] <= r and box[2] >= l and box[1] <= b and box[3] >= t
                           for l, t, r, b in occupied)):
                continue
            break
        else:
            return None
        occupied.append(box)
        placements.append((label, x, y, box, text_x, text_y))
    return font, placements


AXIS_PIXELS = 'Depth sample pixels (zero-based column, row)'
AXIS_SAMPLE_RULE = 'Use the single depth pixel at each listed position with the supplied calibration.'


def _axis_marker_layout(size, pixels):
    """Reuse the very pixels on which S4 proved the public classification."""
    markers = pixels
    layout = marker_layout(size, markers)
    if layout is None:
        markers = {str(i): point for i, point in enumerate(pixels.values(), 1)}
        layout = marker_layout(size, markers) or marker_layout(size, markers, font_size=13)
    if layout is None:
        raise InvalidQuestionPresentation('Choose a view or a smaller roster with legible, separated projections.')
    entries = []
    for label, (entity, (x, y)) in zip(markers, pixels.items(), strict=True):
        name = entity if label == entity else f'{label}={entity}'
        entries.append(f'{name} ({x}, {y})')
    return markers, layout, AXIS_PIXELS + ': ' + ', '.join(entries)


def _axis_spec(spec, legend, relation):
    # The renderer owns the marker legend, color and sampling instructions.
    # Keep the authored task, reference frame, selection rules and options.
    def retained(line):
        return not (line.startswith(AXIS_PIXELS) or re.search(
            r'\b(?:crosshairs?|overlay|marker labels?)\b', line, re.I))

    conditions = [line for line in spec['conditions'] if retained(line)]
    conditions.append(f"Compare the signed world {relation['signed_axis']} component relative to "
                      f"{relation['anchor']}. Use a strict threshold of {relation['epsilon_m']} m.")
    conditions.append(AXIS_SAMPLE_RULE)
    labels = ['Figure 1' if not retained(label) else label for label in spec['media_labels']]
    return {**spec, 'media_labels': labels,
            'context': [line for line in spec['context'] if retained(line)] + [legend],
            'conditions': list(dict.fromkeys(conditions))}


def needs_axis_rebinding(template, spec):
    if execution_template_id(template) != 'C24-T03' or 'operator_program' in template:
        return False
    roles = {ref.get('role') for ref in spec.get('observation_inputs', ())}
    return 'depth' in roles and ('marker_image' not in roles
                                 or AXIS_SAMPLE_RULE not in spec.get('conditions', ())
                                 or not any(line.startswith(AXIS_PIXELS) for line in spec.get('context', ())))


def preserve_axis_samples(spec, revised):
    """Keep the source pixel binding on an edited public packet."""
    region = next((line for line in (spec.get('context') or ()) if isinstance(line, str)
                   and line.startswith(REGION_TABLE)), None)
    if region:
        _restore_table(revised, REGION_TABLE, region)
    for prefix, rule in ((AXIS_PIXELS, AXIS_SAMPLE_RULE), (CENTER_TABLE, CENTER_RULE)):
        _preserve_samples(spec, revised, prefix, rule)
    return revised


def _restore_table(revised, prefix, legend):
    context = revised.get('context')
    if not isinstance(context, list) or not all(isinstance(line, str) for line in context):
        raise InvalidQuestionPresentation('Keep the public context as a list of text.')
    if any(line.startswith(prefix) and line != legend for line in context):
        raise InvalidQuestionPresentation('Keep the frozen pixel coordinates or omit the table to inherit it.')
    revised['context'] = [line for line in context if line != legend] + [legend]


def _preserve_samples(spec, revised, prefix, rule):
    legend = next((line for line in (spec.get('context') or ()) if isinstance(line, str)
                   and line.startswith(prefix)), None)
    if not legend or rule not in (spec.get('conditions') or ()):
        return
    if not isinstance(revised.get('conditions'), list) or not all(isinstance(line, str) for line in revised['conditions']):
        raise InvalidQuestionPresentation('Keep the public context and conditions as lists of text.')
    _restore_table(revised, prefix, legend)
    for line in (revised.get('stem'), *revised['conditions'], *revised['context']):
        if isinstance(line, str) and re.search(
                r'\b(?:median|mean|average|averaged|smoothed)\b.{0,32}\bdepth\b|'
                r'\bdepth\b.{0,24}\b(?:median|mean|averaged|smoothed)\b', line, re.I):
            raise InvalidQuestionPresentation('Sample the certified pixel directly. Omit neighborhood aggregation.')
    roles = {ref.get('role') for ref in revised.get('observation_inputs', ()) if isinstance(ref, dict)}
    if not {'rgb', 'marker_image', 'depth', 'calibration'} <= roles:
        raise InvalidQuestionPresentation('Retain the RGB view, projected markers, calibration and depth inputs.')
    revised['conditions'] = [line for line in revised['conditions'] if line != rule] + [rule]


def publish_certified_rgbd(record, template, base, receipt, output, published, *, native_points=False):
    """Complete only contracted or explicitly promised RGB-D roles."""
    spec = record.get('question_spec')
    if not isinstance(spec, dict):
        return set()
    media, assets = record.get('media', []), list(record.get('assets', []))
    row = {'template_id': template['id'], 'media': media, 'assets': assets}
    policy = contract_for_row(row)
    claims = {'stem': spec.get('stem', ''), 'context': spec.get('context', []),
              'conditions': spec.get('conditions', [])}
    required = {RGBD_ATTACHMENT_ROLES[role] for role in required_rgbd_roles(claims, record.get('provided_information'))}
    if policy:
        required = (required | (set(policy['required_roles']) & set(RGBD_ATTACHMENT_ROLES.values()))) & set(policy['allowed_roles'])
    program = execution_template_id(template) if 'operator_program' not in template else None
    correspondence = program == 'C27-T03'
    if not required and not correspondence and not native_points and program != 'C68-T01':
        return set()
    capture = Capture(record, base, receipt)
    if program == 'C68-T01':
        spec = publish_region(capture, record['parameters'], spec)
        record['question_spec'] = spec
        if not required:
            return capture.dependencies
    if (correspondence and len(media) == 2 and not assets
            and not {'media_labels', 'observation_inputs', 'image_display'}.intersection(spec)):
        spec = {**spec, 'media_labels': ['Figure 1', 'Figure 2']}
        record['question_spec'] = spec

    if correspondence and not assets and 'image_display' not in spec:
        # A resubmitted spec can retain the output references after the
        # generated images were removed. Resolve only the two derived views.
        inputs = spec.get('observation_inputs')
        if isinstance(inputs, list) and all(isinstance(ref, dict) for ref in inputs):
            markers = [ref for ref in inputs if ref.get('source') == 'assets']
            if ([ref.get('index') for ref in markers] == [0, 1]
                    and all(ref.get('role') == 'marker_image' and ref.get('representation') == 'image'
                            for ref in markers)):
                spec = {**spec, 'observation_inputs': [ref for ref in inputs if ref.get('source') != 'assets']}

    derive_marker = False
    if not assets and policy and 'marker_image' in policy['required_roles']:
        inputs = spec.get('observation_inputs')
        if isinstance(inputs, list) and all(isinstance(ref, dict) for ref in inputs):
            placeholders = [ref for ref in inputs if ref.get('source') == 'assets']
            if len(placeholders) == 1 and placeholders[0].get('role') == 'marker_image':
                marker = placeholders[0]
                if (len(media) == 1 and spec.get('marker_labels') and marker.get('representation') == 'image'
                        and type(marker.get('index')) is int and marker['index'] == 0
                        and set(marker) == {'role', 'representation', 'source', 'index', 'label'}
                        and isinstance(marker['label'], str) and marker['label'].strip()):
                    # Derive the single requested overlay from the certified view only.
                    # validate_spec still checks every primary image and its public caption.
                    derive_marker = True
                    spec = {**spec, 'observation_inputs': [ref for ref in inputs if ref is not marker]}
                else:
                    raise InvalidQuestionPresentation(
                        'No marker asset is bound. For certified static centers supply marker_labels, keep the '
                        'RGB media references and omit the unbound marker from observation_inputs and image_display. '
                        'Use identical RGB labels in both lists. Otherwise bind a real public marker image.')
    try:
        presentation = validate_spec(spec, record['parameters'], len(media), assets)
    except ValueError as error:
        raise InvalidQuestionPresentation(str(error)) from error
    references = presentation.get('observation_inputs')
    display = presentation.get('image_display')
    if references is None:
        entries = display['evaluation'] if display else [
            {'source': 'media', 'index': index, 'label': label}
            for index, label in enumerate(presentation['media_labels'])]
        references = [{**ref, 'representation': 'image'} for ref in entries]
    roles = {}
    for index, ref in enumerate(references):
        if policy:
            roles[index] = input_role(row, ref)
        elif 'role' in ref:
            roles[index] = ref['role']
        elif ref['source'] == 'media':
            roles[index] = 'rgb'
        elif (ref['representation'] == 'public_json'
              and Path(assets[ref['index']]).stem.lower().startswith('calibration')):
            roles[index] = 'calibration'
    native_depth_query = program in PIXEL_DEPTH_TEMPLATES
    public_images = {ref['index']: ref for index, ref in enumerate(references)
                     if ref['source'] == 'media' and roles.get(index) == 'rgb'}
    if native_depth_query and len(media) == 1:
        public_images.setdefault(0, {'label': 'the source view'})
    certified = {index: ref for index, ref in public_images.items()
                 if (capture.references and capture.references[index])
                 or (capture.root / (capture.media[index].stem + '.json')).resolve() in capture.approved}
    axis_pixels = None
    if program == 'C24-T03' and 'depth' in required:
        if len(media) != 1 or 0 not in certified:
            raise InvalidQuestionPresentation('Use one certified RGB-D frame for a signed axis query.')
        from capabilities.dataset_authoring.stock_calibrated_views import validate_axis_depth_observability

        axis_pixels = validate_axis_depth_observability(capture, record['parameters'])
    # The surface of a visible object and its geometric center have different
    # depths. A certified single view needs an explicit center reconstruction.
    center_query = (program in DISTANCE_PROGRAMS | {'C01-T01', 'C11-T01', 'C24-T01', 'C25-T01', 'C32-T01'}
                    and len(media) == 1 and 0 in certified and not any(capture.references or ())
                    and capture.root / 'evidence.json' in capture.approved and 'depth' in required)
    labels = ()
    if policy and 'marker_image' in policy['required_roles'] and (center_query or 'marker_image' not in roles.values()):
        labels = _center_labels(program, record['parameters'], presentation, spec.get('marker_labels'))
    center_rows = _center_projections(capture, 0, labels) if center_query else ()
    if center_query and 'marker_image' in roles.values() and not center_rows:
        raise InvalidQuestionPresentation(
            'Bind each measured entity to a distinct short name in question_spec.marker_labels. '
            'Select a view with valid depth on each object at its projected center.')
    depth_files = list(dict.fromkeys(
        (Path(base) / assets[ref['index']]).resolve()
        for index, ref in enumerate(references) if roles.get(index) == 'depth' and ref['source'] == 'assets'))
    frame_units = {}
    invalid_calibration = set()
    replace_depth = set()
    if len(certified) == 1 and (depth_files or 'calibration' in required):
        frame_index = next(iter(certified))
        view = capture.view(frame_index, camera_only=True)
        if depth_files:
            if center_rows or not (native_depth_query or axis_pixels):
                frame_units[frame_index] = _depth_unit(capture, view, depth_files, require_match=True)
            if native_depth_query or axis_pixels or center_rows:
                # The stock query uses the exact native samples, including for
                # comparisons near a tolerance boundary. Publish a lossless
                # metre raster when an alternative encoding was supplied.
                replace_depth = {index for index, role in roles.items() if role == 'depth'}
        with Image.open(capture.media[frame_index]) as image:
            frame_size = list(image.size)
        for index, role in roles.items():
            if role != 'calibration':
                continue
            if center_rows:
                invalid_calibration.add(index)
                continue
            path = (Path(base) / assets[references[index]['index']]).resolve()
            try:
                payload = _readable_calibration(path, capture.approved)
                if payload.get('schema') == CALIBRATION_SCHEMA and (
                        payload.get('image_size') != frame_size
                        or not _matches_camera_calibration(payload, view['camera'])):
                    invalid_calibration.add(index)
                    continue
            except (TypeError, ValueError):
                invalid_calibration.add(index)
                continue
            if payload.get('schema') != CALIBRATION_SCHEMA or not depth_files:
                continue
            unit = 'm' if replace_depth else frame_units[frame_index]
            if unit is not None and payload.get('depth_unit') != unit:
                invalid_calibration.add(index)
    replaced = invalid_calibration | replace_depth
    missing = required - {role for index, role in roles.items() if index not in replaced}
    overlays = {}
    if native_points:
        if template['id'] != 'C14-T01' or 0 not in certified:
            raise ValueError('Point markers require the certified RGB frame')
        overlays[0] = record['parameters']['points']
    marker_slots = {}
    outlines = {}
    axis_layout = None
    if axis_pixels or center_rows:
        previous = [i for i, role in roles.items() if role == 'marker_image']
        if previous:
            if len(previous) != 1 or references[previous[0]]['source'] != 'assets':
                raise InvalidQuestionPresentation('Omit custom center markers or provide one overlay asset.')
            marker_slots[0] = references[previous[0]]['index']
            replaced.update(previous)
    if center_rows:
        spec = publish_centers(capture, 0, dict(labels), center_rows, spec)
    if axis_pixels:
        with Image.open(capture.media[0]) as image:
            overlays[0], axis_layout, legend = _axis_marker_layout(image.size, axis_pixels)
        spec = _axis_spec(spec, legend, record['parameters']['relation'])
    if correspondence:
        from capabilities.dataset_authoring.stock_object_views import bind_match_markers, correspondence_edges, match_objects

        parameters = record['parameters']
        match_objects(capture, parameters)
        bind_match_markers(parameters, spec)
        outlines = correspondence_edges(capture, parameters)
        guide = ('In the marker images each ring identifies the whole object at its center. '
                 'Cyan outlines show visible portions only. Match by appearance and scene context.')
        if guide not in spec.get('conditions', []):
            spec = {**spec, 'conditions': [*spec.get('conditions', []), guide]}
        # Overlay filenames are local to a build. Rebuild supplied markers
        # from the current certified views, including on full-ledger revisions.
        previous = [i for i, role in roles.items() if role == 'marker_image']
        slots = [references[i]['index'] for i in previous if references[i]['source'] == 'assets']
        if len(previous) != len(set(slots)) or len(previous) > 2:
            raise InvalidQuestionPresentation('Use one distinct marker asset per view or omit the marker assets')
        replaced.update(previous)
        for name in ('viewA', 'viewB'):
            view = parameters[name]
            index = view['index']
            if index not in certified:
                raise ValueError(f'{name}.index must identify a certified RGB slot in observation_inputs')
            if any(not re.fullmatch(r'[A-Za-z0-9_.-]{1,36}', key) for key in view['markers']):
                raise InvalidQuestionPresentation('Use short alphanumeric marker IDs or provide labeled marker images')
            if slots:
                marker_slots[index] = slots.pop(0)
            overlays[index] = view['markers']
    if derive_marker and not labels:
        raise InvalidQuestionPresentation('No marker asset is bound. Supply the real public overlay for this measurement.')
    if not missing and not labels and not overlays:
        return capture.dependencies
    if missing and not certified:
        if not public_images and media:
            raise InvalidQuestionPresentation(
                'Public camera attachments require an RGB reference. For a certified RGB image use '
                'source=media, representation=image, role=rgb and the zero-based position in media. '
                'Keep the view name in label. Do not relabel other representations as RGB.')
        raise ValueError('Public ' + ', '.join(sorted(missing)) +
                         ' requires a matching certified RGB frame from the accepted collection')

    additions = []
    for index, ref in certified.items():
        image_path = capture.media[index]
        if labels or index in overlays:
            if index in overlays:
                overlay = _marker_overlay(capture, index, overlays[index], outlines.get(index), layout=axis_layout)
                key = (image_path, 'instance_markers', correspondence, tuple(
                    (label, tuple(point)) for label, point in overlays[index].items()))
                prefix = 'Projected center markers for ' if axis_pixels else 'Instance markers for '
                if overlay is None:
                    raise InvalidQuestionPresentation(
                        f'Markers in media[{index}] are too close to an edge or each other. '
                        'Select separated visible pixels or supply a legible annotated image.')
            else:
                rows = center_rows if center_query else _center_projections(capture, index, labels)
                names = dict(labels)
                markers = {names[row['object_id']]: (row['pixel']['column'], row['pixel']['row']) for row in rows}
                overlay = _marker_overlay(capture, index, markers) if markers else None
                key = (image_path, 'center_markers', tuple(markers.items()))
                prefix = 'Projected center markers for '

            if overlay is not None:
                path = published.get(key)
                if path is None:
                    output.mkdir(parents=True, exist_ok=True)
                    path = output / f'marker_view_{len(published) + 1}.png'
                    overlay.save(path, compress_level=1)
                    published[key] = path
                asset_index = marker_slots.get(index, len(assets))
                if asset_index == len(assets):
                    assets.append(str(path.resolve()))
                else:
                    assets[asset_index] = str(path.resolve())
                additions.append({'source': 'assets', 'index': asset_index, 'representation': 'image',
                                  'label': prefix + ref['label'], 'role': 'marker_image'})
        if not missing:
            continue
        view = capture.view(index, camera_only=True)
        with Image.open(image_path) as image:
            size = list(image.size)
        native_size = view.get('image_size', size)
        if isinstance(native_size, dict):
            native_size = [native_size['width'], native_size['height']]
        if list(native_size) != size:
            raise ValueError('Certified camera calibration dimensions differ from the public image')
        camera = view['camera']
        for role in sorted(missing):
            card = None
            if role == 'calibration':
                card = {'schema': CALIBRATION_SCHEMA, 'image_size': size,
                        'K': calibrated_intrinsics(camera['K']).tolist(),
                        'pixel_center_offset_px': pixel_center_offset(camera).tolist()}
                if view.get('depth_kind') == 'optical_axis_z_m':
                    unit = ('m' if 'depth' in missing else frame_units[index] if index in frame_units
                            else _depth_unit(capture, view, depth_files))
                    card['depth_convention'] = 'Positive depth along the camera optical axis.'
                    if unit:
                        card['depth_unit'] = unit
                        if unit == 'mm':
                            card['depth_convention'] += ' Multiply depth pixel values by 0.001 to obtain metres.'
                        card['depth_convention'] += ' Camera translations are in metres.'
                fields = policy.get('calibration_fields') if policy else None
                if policy and (fields is None or 'T_world_camera_usd' in fields):
                    card.update(T_world_camera_usd=transform(camera).tolist(),
                                matrix_layout=camera['matrix_layout'], convention=camera['convention'])
                elif fields and 'camera_rotation_to_world_3x3' in fields:
                    card['camera_rotation_to_world_3x3'] = optical_rotation(camera).tolist()
            key = (image_path, view['frame_id'], role, json.dumps(card, sort_keys=True))
            path = published.get(key)
            if path is None or role != 'calibration':
                # Depth dependencies must be pinned even when an earlier item
                # already published the same channel in this collection.
                filenames = {'calibration': 'calibration_{}.json', 'depth': 'depth_{}.tiff',
                             'validity_mask': 'validity_{}.png'}
                destination = path or output / filenames[role].format(len(published) + 1)
                if role == 'calibration':
                    write(destination, card)
                elif path is None:
                    _write_depth(capture, view, size, destination, role)
                else:
                    for channel in ('depth', 'valid'):
                        capture.array(view, channel)
                path = published[key] = destination
            ref.setdefault('role', 'rgb')
            role_labels = {'calibration': 'Camera calibration', 'depth': 'Depth image (metres, zero is invalid)',
                      'validity_mask': 'Depth validity mask'}
            replacement = invalid_calibration if role == 'calibration' else replace_depth if role == 'depth' else set()
            if len(replacement) == 1 and references[next(iter(replacement))]['source'] == 'assets':
                asset_index = references[next(iter(replacement))]['index']
                assets[asset_index] = str(path.resolve())
            else:
                asset_index = len(assets)
                assets.append(str(path.resolve()))
            label = (role_labels[role] if native_depth_query and role == 'depth'
                     else role_labels[role] + ' for ' + ref['label'])
            additions.append({'source': 'assets', 'index': asset_index,
                              'label': label,
                              'representation': 'public_json' if role == 'calibration' else 'image',
                              'role': role})

    if (derive_marker or center_rows) and not any(ref.get('role') == 'marker_image' for ref in additions):
        raise InvalidQuestionPresentation(
            'Center markers require all measured entities to be visible on the same certified RGB frame.')
    if not additions:
        return capture.dependencies
    references = [ref for index, ref in enumerate(references) if index not in replaced] + additions
    record['assets'] = assets
    record['question_spec'] = {**spec, 'observation_inputs': references}
    if axis_pixels or center_rows:
        preserve_axis_samples(record['question_spec'], record['question_spec'])
    if display:
        record['question_spec']['image_display'] = {**display, 'evaluation': [
            {key: ref[key] for key in ('source', 'index', 'label')}
            for ref in references if ref['representation'] == 'image']}
    return capture.dependencies


publish_claimed_calibration = publish_certified_rgbd
