"""Frozen capability contracts and deterministic projection for candidate exam inputs."""

from capabilities import legacy_input as historic

import copy
import re
from pathlib import PurePosixPath

SCHEMA = 'benchforge.assessment-input/v1'
CALIBRATION_SCHEMA = 'benchforge.camera-calibration/v1'

# These policies are versioned with the formal question templates. Input roles
# describe what a file contains, while target_roles identify the evidence that
# the item is intended to measure.
_POLICIES = {
    'C01-T01': ('rgbd_spatial_geometry',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration', 'target_reference'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'rgb', 'marker_image', 'depth', 'calibration'}, ()),
    'C03-T01': ('rgbd_metric_distance',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C04-T01': ('rgbd_nearest_object',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration', 'target_reference'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C06-T01': ('depth_ordering', {'depth', 'validity_mask'}, {'depth'}, {'depth'}, ()),
    'C09-T01': ('structured_measurement_reasoning',
                {'measurement_card'},
                {'measurement_card'}, {'measurement_card'}, ('longest_local_span_m',)),
    'C11-T01': ('rgbd_spatial_count',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C15-T01': ('temporal_rgb_motion', {'rgb'}, {'rgb'}, {'rgb'}, ()),
    'C20-T01': ('camera_calibration_geometry', {'rgb', 'calibration'}, {'calibration'}, {'calibration'}, ()),
    'C21-T01': ('camera_calibration_geometry', {'rgb', 'calibration'}, {'calibration'}, {'calibration'}, ()),
    'C24-T01': ('rgbd_world_frame_geometry',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C25-T01': ('multiview_spatial_geometry',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration', 'target_reference'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'rgb', 'depth', 'calibration'}, ()),
    'C27-T01': ('multiview_point_correspondence',
                {'rgb', 'marker_image', 'point_annotation', 'depth', 'validity_mask', 'calibration'},
                {'rgb', 'point_annotation', 'depth', 'calibration'},
                {'rgb', 'point_annotation'}, ()),
    'C28-T03': ('multiview_visibility', {'rgb', 'marker_image', 'target_reference'},
                {'rgb', 'target_reference'}, {'rgb', 'target_reference'}, ()),
    'C32-T01': ('multiview_world_axis_geometry',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C62-X-mounted-contact-window-delta-r5': ('contact_sensor_computation',
                {'rgb', 'sensor_data'}, {'rgb', 'sensor_data'}, {'sensor_data'}, ()),
    'C63-T03': ('multiview_visibility', {'rgb', 'marker_image', 'target_reference'},
                {'rgb', 'target_reference'}, {'rgb', 'target_reference'}, ()),
    'C66-X-mounted-rgbd-box-delta-r6': ('rgbd_sensor_computation',
                {'rgb', 'sensor_data', 'calibration'}, {'rgb', 'sensor_data'}, {'sensor_data'}, ()),
    'C72-T01': ('temporal_visual_target_retrieval', {'rgb', 'identity_card'},
                {'rgb', 'identity_card'}, {'rgb', 'identity_card'}, ()),
    'C73-T01': ('structured_screen_space_calculation', {'identity_card'},
                {'identity_card'}, {'identity_card'}, ()),
    'C74-T01': ('offline_visual_trace_reading', {'rgb'}, {'rgb'}, {'rgb'}, ()),
    'C76-T01': ('structured_pose_table_geometry', {'goal_card'},
                {'goal_card'}, {'goal_card'}, ()),
    'C77-T01': ('closed_loop_visual_navigation', {'rgb'},
                {'rgb'}, {'rgb'}, ()),
    'C80-T01': ('closed_loop_visual_exploration', {'rgb'},
                {'rgb'}, {'rgb'}, ()),
    'N06-X-imu-peak-delta-v4': ('imu_signal_computation', {'sensor_data'},
                {'sensor_data'}, {'sensor_data'}, ()),
    'P005-T01': ('interactive_information_request', {'rgb'},
                set(), {'structured_json'}, ()),
    'P006-T01': ('closed_loop_visual_information_search', {'rgb'},
                {'rgb'}, {'rgb'}, ()),
}

# These variants change the metric or answer form, while retaining the
# calibrated observations and identifiable targets of the base visual task.
_SHARED_VISUAL_INPUT_POLICIES = {
    'C01-T02': 'C01-T01',
    'C01-T03': 'C01-T01',
    'C04-T02': 'C04-T01',
    'C04-T03': 'C04-T01',
}

_ANSWER_BEARING_ROLES = frozenset({
    'measurement_card', 'identity_card', 'goal_card', 'sensor_data',
})

_CONTRACT_REQUIRED_TASKS = frozenset(template_id.split('-', 1)[0] for template_id in _POLICIES)


def contract_required(template_id):
    return isinstance(template_id, str) and template_id.split('-', 1)[0] in _CONTRACT_REQUIRED_TASKS


INTERACTION_FEEDBACK_FIELDS = {
    'C77-T01': ('state_version', 'physics_tick', 'budget', 'steps'),
    'C80-T01': ('state_version', 'physics_tick', 'budget', 'steps'),
    'P005-T01': ('state_version', 'physics_tick', 'budget', 'steps', 'available_requests', 'ledger'),
    'P006-T01': ('state_version', 'physics_tick', 'budget', 'steps'),
}

_MULTIVIEW_EXTRINSIC_FIELDS = {
    'C01-T01': {'T_world_camera_usd', 'camera_to_world_4x4', 'matrix_layout',
                'matrix_note', 'transform_note'},
    'C04-T01': {'T_world_camera_usd', 'camera_to_world_4x4', 'matrix_layout',
                'matrix_note', 'transform_note'},
}


_CERTIFIED_VIEW_NAME = re.compile(r'^view_\d+\.png$', re.I)

_ROLE_PATTERNS = {
    'rgb': re.compile(r'^observation(?:_\d+)?\.(?:png|jpe?g|webp|bmp|gif)$', re.I),
    'marker_image': re.compile(r'^(?:markers?|marker_view_\d+)\.(?:png|jpe?g|webp|bmp|gif)$', re.I),
    'depth': re.compile(r'^depth(?:_mm|_\d+)?\.(?:png|tif|tiff|npy|npz)$', re.I),
    'validity_mask': re.compile(r'^(?:valid|validity)(?:_\d+)?\.(?:png|npy|npz)$', re.I),
    'instance_mask': re.compile(r'^mask_.+\.(?:png|npy|npz)$', re.I),
    'target_reference': re.compile(r'^target_reference\.(?:png|jpe?g|webp|bmp|gif)$', re.I),
    'point_annotation': re.compile(r'^(?:source_point|candidate_points)\.(?:png|jpe?g|webp|bmp|gif|json)$', re.I),
}

_JSON_ROLE_SCHEMAS = {
    'calibration': {'a89r1.calibration-card/v1', CALIBRATION_SCHEMA},
    'measurement_card': {'qav200.measurement-card/v1'},
    'identity_card': {'public-object-correspondence/v1'},
    'goal_card': {'public-temporal-goal/v1'},
}

_CALIBRATION_FIELDS = {
    'C01-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame'},
    'C03-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame'},
    'C04-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame'},
    'C11-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame'},
    'C24-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame',
                'camera_rotation_to_world_3x3'},
    'C32-T01': {'image_size', 'camera_matrix', 'K', 'K_source', 'K_basis',
                'pixel_center_offset_px', 'depth_unit', 'depth_convention', 'reference_frame',
                'camera_rotation_to_world_3x3'},
}


def contract_for_template(template_id):
    policy_template = _SHARED_VISUAL_INPUT_POLICIES.get(template_id, template_id)
    policy = _POLICIES.get(policy_template)
    if policy is None:
        return None
    target, allowed, required, target_roles, forbidden = policy
    unclassified_answers = sorted((_ANSWER_BEARING_ROLES & set(allowed)) - set(target_roles))
    if unclassified_answers:
        raise ValueError(
            f'{template_id} exposes answer-bearing roles outside its target capability: '
            + ', '.join(unclassified_answers))
    return {
        'schema': SCHEMA,
        'template_id': template_id,
        'target_capability': target,
        'allowed_roles': sorted(allowed),
        'required_roles': sorted(required),
        'target_roles': sorted(target_roles),
        'forbidden_json_fields': list(forbidden),
        'calibration_fields': sorted(_CALIBRATION_FIELDS[policy_template])
                              if policy_template in _CALIBRATION_FIELDS else None,
        'feedback_fields': list(INTERACTION_FEEDBACK_FIELDS.get(template_id, ())),
    }


def bind_presentation(presentation, template_id):
    expected = contract_for_template(template_id)
    supplied = presentation.get('assessment_input_contract')
    if expected is None:
        if supplied is not None or contract_required(template_id):
            raise ValueError(f'No registered assessment input policy for {template_id}')
        return presentation
    if supplied is not None and supplied != expected:
        raise ValueError('Question input contract differs from its frozen template policy')
    return {**presentation, 'assessment_input_contract': expected}


def contract_for_row(row):
    presentation = row.get('question_presentation') or {}
    supplied = presentation.get('assessment_input_contract')
    template_id = row.get('template_id') or (supplied or {}).get('template_id')
    expected = contract_for_template(template_id)
    if supplied is not None and supplied != expected:
        raise ValueError('Question input contract differs from its frozen template policy')
    if expected is not None:
        policy_template = _SHARED_VISUAL_INPUT_POLICIES.get(template_id, template_id)
        if policy_template in _MULTIVIEW_EXTRINSIC_FIELDS:
            media = row.get('media', ())
            if isinstance(media, str):
                media = [media]
            names = [PurePosixPath(str(value).replace('\\', '/')).name for value in media]
            view_count = sum(bool(_ROLE_PATTERNS['rgb'].fullmatch(name) or _CERTIFIED_VIEW_NAME.fullmatch(name))
                             for name in names)
            if view_count > 1:
                fields = set(expected.get('calibration_fields') or ())
                fields.update(_MULTIVIEW_EXTRINSIC_FIELDS[policy_template])
                expected = {**expected, 'calibration_fields': sorted(fields)}
        return expected
    if supplied is not None or contract_required(template_id):
        raise ValueError(f'No registered assessment input policy for {template_id}')
    return None


def _row_files(row, source):
    value = row.get(source, [])
    return [value] if isinstance(value, str) else value


def input_role(row, reference):
    role = reference.get('role')
    source = reference.get('source')
    files = _row_files(row, source)
    index = reference.get('index', -1)
    if type(index) is not int or index < 0 or index >= len(files):
        raise ValueError('Assessment input reference is outside its declared source list')
    filename = PurePosixPath(str(files[index]).replace('\\\\', '/')).name
    representation = reference.get('representation')
    inferred = None
    if representation in ('sensor_table', 'sensor_files'):
        inferred = 'sensor_data'
    elif representation == 'public_json':
        lower = filename.lower()
        if re.fullmatch(r'calibration(?:_\d+)?\.json', lower):
            inferred = 'calibration'
        elif re.fullmatch(r'measurement_card\.json', lower):
            inferred = 'measurement_card'
        elif re.fullmatch(r'identity_card_\d+\.json', lower):
            inferred = 'identity_card'
        elif re.fullmatch(r'goal_card_\d+\.json', lower):
            inferred = 'goal_card'
        else:
            inferred = 'structured_json'
    elif representation == 'image':
        inferred = next((name for name, pattern in _ROLE_PATTERNS.items()
                         if pattern.fullmatch(filename)), None)
        if role is None and inferred is None and source == 'media' and _CERTIFIED_VIEW_NAME.fullmatch(filename):
            inferred = 'rgb'

    role_representations = {
        'rgb': {'image'}, 'marker_image': {'image'}, 'depth': {'image'},
        'validity_mask': {'image'}, 'instance_mask': {'image'},
        'target_reference': {'image'}, 'point_annotation': {'image', 'public_json'},
        'calibration': {'public_json'}, 'measurement_card': {'public_json'},
        'identity_card': {'public_json'}, 'goal_card': {'public_json'},
        'sensor_data': {'sensor_table', 'sensor_files'},
        'structured_json': {'public_json'},
    }
    if role is not None:
        if role not in role_representations:
            raise ValueError(f'Unknown assessment input role: {role}')
        if representation not in role_representations[role]:
            raise ValueError(f'Assessment input role {role} conflicts with representation {representation}')
        if inferred is not None and inferred != role:
            raise ValueError(f'Assessment input role {role} conflicts with file type {filename}')
        return role
    if inferred is not None:
        return inferred
    raise ValueError(f'Cannot classify undeclared assessment input {filename!r}; attach an explicit role')


def raw_references(row):
    presentation = row.get('question_presentation') or {}
    media = _row_files(row, 'media')
    declared = presentation.get('observation_inputs')
    if declared is not None:
        return list(declared)
    display = presentation.get('image_display')
    if display is not None:
        return [{**reference, 'representation': 'image'} for reference in display.get('evaluation', ())]
    labels = presentation.get('media_labels', ())
    return [{'source': 'media', 'index': index, 'representation': 'image',
             'label': labels[index] if index < len(labels) else f'Image {index + 1}'}
            for index in range(len(media))]


def _valid_reference(row, reference):
    if not isinstance(reference, dict) or reference.get('source') not in ('media', 'assets'):
        raise ValueError('Assessment input references must name media or assets')
    files = _row_files(row, reference['source'])
    index = reference.get('index')
    if type(index) is not int or index < 0 or index >= len(files):
        raise ValueError('Assessment input reference is outside its declared source list')
    if not isinstance(reference.get('label'), str) or not reference['label'].strip():
        raise ValueError('Assessment input reference needs a user-visible label')
    if reference.get('representation') not in ('image', 'public_json', 'sensor_table', 'sensor_files'):
        raise ValueError('Unsupported assessment input representation')


def project_references(row, references):
    contract = contract_for_row(row)
    if contract is None:
        return list(references), []
    allowed = set(contract['allowed_roles'])
    projected, decisions = [], []
    for reference in references:
        _valid_reference(row, reference)
        role = input_role(row, reference)
        keep = role in allowed
        decisions.append({'source': reference['source'], 'index': reference['index'],
                          'role': role, 'visible': keep})
        if keep:
            value = {**reference, 'role': role}
            if 'camera_pose' not in contract['allowed_roles']:
                value.pop('camera_pose', None)
            projected.append(value)
    roles = {entry['role'] for entry in projected}
    missing = sorted(set(contract['required_roles']) - roles)
    if missing:
        raise ValueError('Assessment input contract is missing required target evidence: '
                         + ', '.join(missing))
    return projected, decisions


def _forbidden_json_fields(value, forbidden, path=''):
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            location = f'{path}.{key}' if path else str(key)
            if str(key) in forbidden:
                found.append(location)
            found.extend(_forbidden_json_fields(child, forbidden, location))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(_forbidden_json_fields(child, forbidden, f'{path}[{index}]'))
    return found


def validate_reference_payload(reference, data):
    if reference.get('representation') != 'public_json':
        return
    role = reference.get('role')
    if role == 'calibration':
        valid = (isinstance(data, dict) and
                 (('camera_matrix' in data or 'K' in data) and
                  ('camera_to_world_4x4' in data or 'T_world_camera_usd' in data)))
        if isinstance(data, dict) and data.get('schema') == CALIBRATION_SCHEMA:
            from capabilities.data_acquisition.measurements.public_measurements import (
                calibrated_intrinsics, pixel_center_offset,
            )

            calibrated_intrinsics(data.get('K'))
            pixel_center_offset(data)
            size = data.get('image_size')
            valid = isinstance(size, list) and len(size) == 2 and all(type(v) is int and v > 0 for v in size)
    else:
        expected = {
            'measurement_card': 'qav200.measurement-card/v1',
            'identity_card': 'public-object-correspondence/v1',
            'goal_card': 'public-temporal-goal/v1',
        }.get(role)
        valid = expected is None or isinstance(data, dict) and data.get('schema') == expected
    if not valid:
        raise ValueError(f'Public JSON payload does not match declared assessment role {role}')


def project_public_json(value, role, contract):
    projected = copy.deepcopy(value)
    removed = []
    if role == 'calibration' and (contract or {}).get('calibration_fields'):
        allowed = set(contract['calibration_fields'])
        removed.extend(key for key in projected if key not in allowed)
        if 'camera_rotation_to_world_3x3' in allowed:
            rotation = None
            if isinstance(projected.get('camera_to_world_4x4'), list):
                rotation = [row[:3] for row in projected['camera_to_world_4x4'][:3]]
            elif isinstance(projected.get('T_world_camera_usd'), list):
                rotation = [row[:3] for row in projected['T_world_camera_usd'][:3]]
            if rotation is not None:
                projected['camera_rotation_to_world_3x3'] = rotation
        projected = {key: child for key, child in projected.items() if key in allowed}
        removed.extend(_forbidden_json_fields(
            value, set((contract or {}).get('forbidden_json_fields', ()))))
        return projected, removed

    forbidden = set((contract or {}).get('forbidden_json_fields', ()))
    removed.extend(_forbidden_json_fields(projected, forbidden))
    if forbidden:
        def strip(item):
            if isinstance(item, dict):
                return {key: strip(child) for key, child in item.items() if key not in forbidden}
            if isinstance(item, list):
                return [strip(child) for child in item]
            return item
        projected = strip(projected)
    return projected, removed


def _role_terms():
    return {
        'depth': re.compile(rf'{historic.depth}|\bdepth(?=$|[_\s.,;:?!-])', re.I),
        'validity_mask': re.compile(rf'{historic.valid}(?:{historic.bit}|{historic.quality})?{historic.mask}|valid(?:ity)?[_\s-]*mask', re.I),
        'instance_mask': re.compile(rf'{historic.instance_mask}|{historic.object_mask}|(?:instance|object)[_\s-]*mask', re.I),
        'calibration': re.compile(rf'{historic.calibration}(?:{historic.card}|{historic.file})?|calibration|camera[_\s-](?:matrix|intrinsics|to_world)|{historic.camera_intrinsics}|camera position|camera forward', re.I),
        'measurement_card': re.compile(rf'{historic.measurement}(?:{historic.instructions})?{historic.card}|measurement(?:[_\s-]*instruction)?[_\s-]*card', re.I),
        'identity_card': re.compile(rf'{historic.identity_card}|identity[_\s-]*card|object correspondence card', re.I),
        'goal_card': re.compile(rf'{historic.pose_table}|{historic.target_coordinates}|goal[_\s-]*card|pose table|target point coordinates', re.I),
        'target_reference': re.compile(rf'{historic.target_reference}|target[_\s-]*reference', re.I),
        'point_annotation': re.compile(rf'{historic.candidate_point}|{historic.annotated_point}|point annotation|candidate points?|annotated points?', re.I),
        'rgb': re.compile(rf'{historic.image}|{historic.picture}|{historic.photograph}|{historic.observation_frame}|\b(?:RGB|photos?|photographs?|observation frames?)\b|'
                          r'(?<!depth )(?<!mask )(?<!reference )(?<!marker )(?<!marked )(?<!annotated )\bimages?\b', re.I),
        'marker_image': re.compile(rf'{historic.marked_image}|{historic.center_marked_image}|(?:marked|marker|annotated) (?:image|view|diagram)', re.I),
        'camera_pose': re.compile(rf'camera position|camera forward|camera pose|camera orientation|entity center world coordinates|camera_to_world_4x4|T_world_camera_usd|position_world_m|{historic.camera_position}|{historic.camera_pose}|{historic.camera_forward}|{historic.camera_heading}|{historic.center_world_coordinates}', re.I),
    }


def _project_stem(template_id, stem):
    """Remove references to withheld channels without changing the measurement."""
    # Only strip registered prefixes. The final role audit rejects unknown evidence claims.
    if template_id == 'C11-T01':
        stem = re.sub(r'using the radius (?:provided|given|specified) (?:on|in|by) the (?:public )?measurement card',
                      'using the given radius', stem, flags=re.I)
    elif template_id == 'C06-T01':
        stem = re.sub(r'^(?:look at|observe|examine) the (?:attached |provided )?pixel marker image'
                      r'(?: \([^)]*\))?:\s*', '', stem, flags=re.I)
    elif template_id == 'C09-T01':
        stem = re.sub(r'^(?:look at|observe|examine) the (?:attached |provided )?(?:center|centre) marker image'
                      r'[^:]*:\s*(?:the red circle A marks .+? and the cyan circle B marks .+?\. )?',
                      '', stem, flags=re.I)
    elif template_id == 'C73-T01':
        stem = re.sub(r'^(?:review|look back at) the (?:historical|history) images in chronological order\.\s*'
                      r'In (.+?), (?:using|based on) the (?:supplied |provided )?identity card',
                      r'Using the identity card for \1', stem, flags=re.I)
    elif template_id == 'C76-T01':
        stem = re.sub(r'^(?:view|look at|examine) (?:the )?\d+ (?:historical|history) images '
                      r'and the synchronized pose table\.\s*(Which\b)?',
                      lambda match: 'Using the synchronized pose table, ' + (match[1] or '').lower(),
                      stem, flags=re.I)
    return stem


def _legacy_stem(template_id, stem):
    """Replay historical candidate wording only for already localized sources."""
    if template_id == 'C11-T01':
        stem = stem.replace(
            historic.public_radius, historic.given_radius)
    elif template_id == 'C06-T01':
        stem = re.sub(
            rf'^{historic.inspect_pixel_markers}{historic.open_paren}{historic.photo_background}{historic.close_paren}{historic.colon}',
            '', stem)
    elif template_id == 'C09-T01':
        stem = re.sub(
            rf'^{historic.inspect_center_markers}{historic.open_paren}{historic.photo_background}{historic.close_paren}{historic.colon}{historic.red_circle} A {historic.denotes_object} (.+?){historic.comma}{historic.cyan_circle} B {historic.denotes_object} (.+?){historic.period}{historic.using}',
            historic.using, stem)
        stem = re.sub(rf'^{historic.inspect_center_markers}[^{historic.colon}]*{historic.colon}', '', stem)
        stem = stem.replace(f'{historic.compare_local_bounds}{historic.comma}{historic.which_larger}{historic.question_mark}',
                            f'{historic.compare_local_spans}{historic.comma}{historic.which_larger}{historic.question_mark}')
    elif template_id == 'C73-T01':
        stem = re.sub(
            rf'^{historic.review_history}{historic.period}{historic.at}(.+?){historic.in_middle}{historic.comma}{historic.per_identity_card}',
            historic.within_identity_card + r'\1', stem)
    elif template_id == 'C76-T01':
        stem = re.sub(rf'^{historic.view}\d+{historic.frames_and_pose_table}{historic.period}', f'{historic.per_pose_table}{historic.comma}',
                      stem)
    return stem


def project_presentation(presentation, template_id, row):
    contract = contract_for_template(template_id)
    if contract is None:
        return presentation, []
    bound = bind_presentation(presentation, template_id)
    contract = contract_for_row({**row, 'question_presentation': bound})
    references = raw_references({**row, 'question_presentation': bound})
    projected, decisions = project_references({**row, 'question_presentation': bound}, references)
    allowed = set(contract['allowed_roles'])
    terms = _role_terms()
    excluded = {role for role, pattern in terms.items()
                if role not in allowed and any(pattern.search(text or '')
                                               for text in [bound.get('stem', ''),
                                                            *bound.get('context', ()),
                                                            *bound.get('conditions', ())])}
    excluded_filenames = {
        PurePosixPath(str(_row_files(row, entry['source'])[entry['index']]).replace('\\\\', '/')).name
        for entry in decisions if not entry['visible']
    }
    def keep_line(text):
        return not any(pattern.search(text) for role, pattern in terms.items() if role in excluded) and not any(
            filename and filename in text for filename in excluded_filenames)

    result = {**bound,
              'context': [line for line in bound.get('context', ()) if keep_line(line)],
              'conditions': [line for line in bound.get('conditions', ()) if keep_line(line)],
              'observation_inputs': projected,
              'image_display': {'evaluation': [
                  {'source': entry['source'], 'index': entry['index'], 'label': entry['label']}
                  for entry in projected if entry['representation'] == 'image'
              ], 'related': []}}
    options = list(result.get('options', ()))
    if any(not keep_line(str(option)) for option in options):
        raise ValueError(f'{template_id} question options name an excluded evidence channel')
    response = str(result.get('response', ''))
    if not keep_line(response):
        raise ValueError(f'{template_id} response instructions name an excluded evidence channel')
    stem = result.get('stem', '')
    result['stem'] = _project_stem(template_id, _legacy_stem(template_id, stem))
    packet_text = [
        result.get('stem', ''), *result.get('context', ()),
        *result.get('conditions', ()), *options, response,
    ]
    leaked_roles = sorted(
        role for role, pattern in terms.items()
        if role not in allowed and any(pattern.search(value or '') for value in packet_text))
    if leaked_roles:
        raise ValueError(
            f'{template_id} candidate question still mentions excluded evidence roles: '
            + ', '.join(leaked_roles))
    if not keep_line(result.get('stem', '')):
        raise ValueError(f'{template_id} question stem names an excluded evidence channel')
    return result, decisions


def project_interaction_observation(observation, template_id):
    contract = contract_for_template(template_id)
    if contract is None:
        return observation
    allowed = set(contract.get('feedback_fields', ()))
    return {field: value for field, value in observation.items()
            if field in allowed or field == 'image_png_base64'}


def audit_wire_references(row, references):
    contract = contract_for_row(row)
    if contract is None:
        return None
    allowed = set(contract['allowed_roles'])
    visible_roles = []
    for reference in references:
        _valid_reference(row, reference)
        role = input_role(row, reference)
        if reference.get('role') != role:
            raise ValueError('Model-visible assessment input must carry its validated role')
        if role not in allowed:
            raise ValueError(f'Model-visible role {role} is outside the frozen capability contract')
        visible_roles.append(role)
    visible = set(visible_roles)
    missing_roles = sorted(set(contract['required_roles']) - visible)
    missing_targets = sorted((set(contract['target_roles']) & allowed) - visible)
    return {
        'visible_roles': sorted(visible),
        'missing_roles': missing_roles,
        'missing_target_roles': missing_targets,
        'support_roles': sorted(allowed - set(contract['target_roles'])),
        'answer_bearing_roles': sorted(_ANSWER_BEARING_ROLES & allowed),
        'passed': not missing_roles and not missing_targets,
    }


def audit_packet(row, references):
    contract = contract_for_row(row)
    if contract is None:
        return None
    projected, decisions = project_references(row, references)
    wire = audit_wire_references(row, projected)
    return {
        'schema': contract['schema'],
        'template_id': contract['template_id'],
        'target_capability': contract['target_capability'],
        'target_roles': contract['target_roles'],
        'allowed_roles': contract['allowed_roles'],
        'required_roles': contract['required_roles'],
        'visible_roles': wire['visible_roles'],
        'support_roles': wire['support_roles'],
        'answer_bearing_roles': wire['answer_bearing_roles'],
        'excluded_inputs': [entry for entry in decisions if not entry['visible']],
        'missing_roles': wire['missing_roles'],
        'missing_target_roles': wire['missing_target_roles'],
        'passed': wire['passed'],
    }


def allows_camera_pose(presentation):
    contract = presentation.get('assessment_input_contract') or {}
    return 'camera_pose' in contract.get('allowed_roles', ())

