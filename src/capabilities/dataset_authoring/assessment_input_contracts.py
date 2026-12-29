"""Frozen capability contracts and deterministic projection for candidate exam inputs."""

from capabilities import legacy_input as historic
from capabilities.task_catalog.observation_contracts import DETECTION_VOCABULARY

import copy
import math
import re
from pathlib import PurePosixPath

SCHEMA = 'benchforge.assessment-input/v1'
CALIBRATION_SCHEMA = 'benchforge.camera-calibration/v1'
SIZE_MEASUREMENT_SCHEMA = 'benchforge.measurement-card/v1'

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
    'C09-T02': ('calibrated_thickness_ordering',
                {'rgb', 'marker_image', 'depth', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C09-T03': ('scaled_image_comparison', {'rgb', 'marker_image'}, {'rgb'}, {'rgb'}, ()),
    'C11-T02': ('regional_category_count', {'rgb', 'marker_image'}, {'rgb'}, {'rgb'}, ()),
    'C11-T03': ('multiview_unique_count', {'rgb', 'marker_image'}, {'rgb'}, {'rgb'}, ()),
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
    'C27-T02': ('multiview_part_correspondence', {'rgb', 'marker_image'},
                {'rgb', 'marker_image'}, {'rgb', 'marker_image'}, ()),
    'C27-T03': ('multiview_object_correspondence', {'rgb', 'marker_image'},
                {'rgb', 'marker_image'}, {'rgb', 'marker_image'}, ()),
    'C28-T02': ('multiview_sample_visibility', {'rgb', 'point_annotation', 'target_reference'},
                {'rgb', 'point_annotation'}, {'rgb', 'point_annotation'}, ()),
    'C28-T03': ('multiview_visibility', {'rgb', 'marker_image', 'target_reference'},
                {'rgb', 'target_reference'}, {'rgb', 'target_reference'}, ()),
    'C32-T01': ('multiview_world_axis_geometry',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'instance_mask', 'calibration'},
                {'rgb', 'marker_image', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C62-T01': ('geometric_grasp_clearance',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'calibration', 'target_reference'},
                {'rgb', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C62-T02': ('contact_stability', {'rgb', 'marker_image', 'target_reference'},
                {'rgb'}, {'rgb'}, ()),
    'C62-T03': ('obstacle_aware_grasp',
                {'rgb', 'marker_image', 'depth', 'validity_mask', 'calibration', 'target_reference'},
                {'rgb', 'depth', 'calibration'}, {'depth', 'calibration'}, ()),
    'C62-X-mounted-contact-window-delta-r5': ('contact_sensor_computation',
                {'rgb', 'sensor_data'}, {'rgb', 'sensor_data'}, {'sensor_data'}, ()),
    'C63-T03': ('multiview_visibility', {'rgb', 'marker_image', 'target_reference'},
                {'rgb', 'target_reference'}, {'rgb', 'target_reference'}, ()),
    'C63-T01': ('observer_visibility', {'rgb', 'marker_image', 'target_reference'},
                {'rgb'}, {'rgb'}, ()),
    'C63-T02': ('observer_field_of_view', {'rgb', 'marker_image', 'target_reference'},
                {'rgb'}, {'rgb'}, ()),
    'C66-T01': ('point_cloud_detection',
                {'rgb', 'sensor_data', 'calibration', 'detection_vocabulary'},
                {'sensor_data'}, {'sensor_data'}, ()),
    'C66-T02': ('multiview_oriented_detection', {'rgb', 'calibration', 'detection_vocabulary'},
                {'rgb', 'calibration'}, {'rgb', 'calibration'}, ()),
    'C66-T03': ('sparse_point_cloud_detection',
                {'sensor_data', 'calibration', 'detection_vocabulary'},
                {'sensor_data'}, {'sensor_data'}, ()),
    'C66-X-mounted-rgbd-box-delta-r6': ('rgbd_sensor_computation',
                {'rgb', 'sensor_data', 'calibration'}, {'rgb', 'sensor_data'}, {'sensor_data'}, ()),
    'C72-T01': ('temporal_visual_target_retrieval', {'rgb', 'identity_card'},
                {'rgb', 'identity_card'}, {'rgb', 'identity_card'}, ()),
    'C73-T01': ('structured_screen_space_calculation', {'identity_card'},
                {'identity_card'}, {'identity_card'}, ()),
    'C74-T01': ('offline_visual_trace_reading', {'rgb'}, {'rgb'}, {'rgb'}, ()),
    'C76-T01': ('structured_pose_table_geometry', {'goal_card'},
                {'goal_card'}, {'goal_card'}, ()),
    'C76-T02': ('temporal_event_retrieval', {'rgb', 'goal_card'},
                {'rgb', 'goal_card'}, {'rgb', 'goal_card'}, ()),
    'C76-T03': ('ordered_goal_retrieval', {'rgb', 'goal_card'},
                {'rgb', 'goal_card'}, {'rgb', 'goal_card'}, ()),
    'C77-T02': ('image_goal_navigation', {'rgb', 'target_reference'},
                {'rgb', 'target_reference'}, {'rgb', 'target_reference'}, ()),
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
    'C28-T01': 'C28-T03',
    'C77-T03': 'C77-T01',
    **{f'{task}-T{variant:02}': f'{task}-T01'
       for task in ('C03', 'C06', 'C15', 'C20', 'C21', 'C24', 'C25', 'C32',
                    'C72', 'C73', 'C74', 'C80', 'P005', 'P006')
       for variant in (2, 3)},
}

_ANSWER_BEARING_ROLES = frozenset({
    'measurement_card', 'identity_card', 'goal_card', 'sensor_data',
})

# An individually reviewed composition does not impose its policy on its anchor.
_CONTRACT_REQUIRED_TASKS = frozenset(tid.split('-', 1)[0] for tid in _POLICIES if '-X-' not in tid)
_VERSION_ID = re.compile(r'(?:[A-Z][0-9]+(?:-T[0-9]+)?)-(?:X|V)-[A-Za-z0-9][A-Za-z0-9_-]{0,79}')


def _registered_version(template_id):
    if not isinstance(template_id, str) or not _VERSION_ID.fullmatch(template_id):
        return None
    from capabilities.task_catalog.catalog_source import builtin_templates
    from capabilities.task_catalog.template_admission import approved_templates, planned_templates

    # Both registries are workspace-scoped. Never cache the result by ID across workspaces.
    planned = planned_templates().get(template_id)
    if planned is not None:
        return planned
    return next(iter(approved_templates(builtin_templates(), template_id)), None)


def contract_required(template_id):
    if not isinstance(template_id, str):
        return False
    if template_id in _POLICIES:
        return True
    if template_id.split('-', 1)[0] not in _CONTRACT_REQUIRED_TASKS:
        return False
    version = _registered_version(template_id)
    # Composed programs without a fixed file policy still undergo their own
    # registered evidence, program and public-observation checks.
    return not version or 'operator_program' not in version or _version_policy(version) is not None


INTERACTION_FEEDBACK_FIELDS = {
    **{tid: ('position', 'steps', 'budget', 'feedback', 'facts', 'observation_index', 'cost', 'opened')
       for tid in ('C77-T03', 'C80-T02', 'P006-T02', 'P006-T03')},
    **{tid: ('position', 'steps', 'budget', 'ledger', 'closed_regions', 'proposals', 'available_requests',
             'feedback', 'new_fact', 'facts') for tid in ('P005-T02', 'P005-T03')},
    'C80-T03': ('steps', 'budget', 'feedback', 'observation_index'),
    'C77-T02': ('position', 'feedback', 'state_version', 'physics_tick', 'budget', 'steps'),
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
    'detection_vocabulary': {DETECTION_VOCABULARY},
    'measurement_card': {'qav200.measurement-card/v1', SIZE_MEASUREMENT_SCHEMA},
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


def _version_policy(version):
    template_id = version['id']
    if 'operator_program' not in version:
        # A wording-only revision keeps the exact parent's input contract.
        parent = version['base_template_id']
        policy = contract_for_template(parent)
        return {**policy, 'template_id': template_id, 'policy_parent': parent} if policy else None

    # A composed program owns its evidence. Its optional lineage parent may
    # measure a different capability. Live feedback belongs to the controller.
    if version['protocol']['interaction_required']:
        controller = version.get('controller_id') or version.get('base_template_id')
        policy = contract_for_template(controller)
        return {**policy, 'template_id': template_id, 'policy_parent': controller} if policy else None

    from capabilities.task_catalog.observation_contracts import SENSOR_CHANNELS, observation_channels

    channels = observation_channels(version.get('observation_requirements', {}).get('channels', ()))
    if not channels:
        return None
    roles = channels & {'rgb', 'depth', 'calibration', 'marker_image', 'instance_mask', 'validity_mask'}
    sensors = channels & SENSOR_CHANNELS
    if sensors:
        roles.add('sensor_data')
    if not roles:
        return None
    allowed = set(roles)
    if 'rgb' in roles:
        allowed.update({'marker_image', 'target_reference', 'point_annotation'})
    operations = {step['op'] for step in version['operator_program']['steps']}
    if operations & {'view_camera_center_m', 'view_camera_baseline_m'}:
        allowed.update({'camera_pose', 'calibration'})
    if 'rgbd_point_cloud' in sensors:
        # A registered point cloud includes its calibration. It need not be
        # duplicated in a separate JSON asset.
        allowed.add('calibration')
        roles.discard('calibration')
    return {
        'schema': SCHEMA, 'template_id': template_id,
        'target_capability': 'composed_observation',
        'allowed_roles': sorted(allowed), 'required_roles': sorted(roles), 'target_roles': sorted(roles),
        'forbidden_json_fields': [], 'calibration_fields': None, 'feedback_fields': [],
        'sensor_channels': sorted(sensors),
    }


def contract_for_template(template_id):
    policy_template = _SHARED_VISUAL_INPUT_POLICIES.get(template_id, template_id)
    policy = _POLICIES.get(policy_template)
    if policy is None:
        if not isinstance(template_id, str) or template_id.split('-', 1)[0] not in _CONTRACT_REQUIRED_TASKS:
            return None
        version = _registered_version(template_id)
        return _version_policy(version) if version else None
    target, allowed, required, target_roles, forbidden = policy
    fields = _CALIBRATION_FIELDS.get(policy_template)
    if template_id == 'C21-T01':
        fields = {'K', 'camera_matrix', 'camera_rotation_to_world_3x3', 'image_size', 'pixel_center_offset_px'}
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
        'calibration_fields': sorted(fields) if fields else None,
        'feedback_fields': list(INTERACTION_FEEDBACK_FIELDS.get(template_id, INTERACTION_FEEDBACK_FIELDS.get(policy_template, ()))),
    }


ORTHOGRAPHIC_PROFILE = 'benchforge.orthographic-sphere-views/v1'
_ORTHOGRAPHIC_TEMPLATES = frozenset(
    f'{task}-T{variant:02}' for task in ('C01', 'C04') for variant in (1, 2, 3))


def _presentation_policy(template_id, supplied, *, generated=False):
    policy = contract_for_template(template_id)
    if template_id in _ORTHOGRAPHIC_TEMPLATES and (
            generated or isinstance(supplied, dict) and supplied.get('profile') == ORTHOGRAPHIC_PROFILE):
        policy = {**policy, 'profile': ORTHOGRAPHIC_PROFILE,
                  'target_capability': 'metric_orthographic_geometry',
                  'allowed_roles': ['rgb'], 'required_roles': ['rgb'], 'target_roles': ['rgb'],
                  'calibration_fields': None}
    if supplied is not None and supplied != policy:
        # A historic full-transform contract may be tightened to the rotation-only projection.
        if template_id != 'C21-T01' or supplied != {**policy, 'calibration_fields': None}:
            raise ValueError('Question input contract differs from its frozen template policy')
    return policy


def _forward_axis_presentation(presentation):
    """Describe the measured directions without exposing camera centers or inline poses."""
    result = dict(presentation)
    if 'observation_inputs' in result:
        if not isinstance(result['observation_inputs'], list) or any(
                not isinstance(ref, dict) for ref in result['observation_inputs']):
            raise ValueError('Declare the calibrated views as an ordered observation list')
        result['observation_inputs'] = [
            {key: value for key, value in ref.items() if key != 'camera_pose'}
            for ref in result['observation_inputs']]
    if 'stem' in result:
        result['stem'] = re.sub(
            r'\bforward axes of (?:the )?(?:two )?camera orientations\b',
            'viewing directions', result['stem'], flags=re.I)
    if re.fullmatch(r'\s*(?:submit|return|provide)(?: your answer)?(?: as JSON)?\s*:?\s*'
                    r'\{\s*"value"\s*:\s*<number>\s*,\s*"unit"\s*:\s*"degrees"\s*\}\s*\.?\s*',
                    result.get('response', ''), re.I):
        result['response'] = 'Return a JSON object with the numeric field "degrees".'
    pose_terms = _role_terms()['camera_pose']
    for name in ('context', 'conditions'):
        if name in result:
            result[name] = [line for line in result[name] if not pose_terms.search(line)]
    if 'conditions' in result:
        convention = ('Use the third column of each supplied camera_rotation_to_world_3x3 as the '
                      'viewing direction in the common world frame. Measure the smaller angle in degrees.')
        if convention not in result['conditions']:
            result['conditions'] = [*result['conditions'], convention]
    return result


def bind_presentation(presentation, template_id, *, generated=False):
    expected = _presentation_policy(template_id, presentation.get('assessment_input_contract'), generated=generated)
    supplied = presentation.get('assessment_input_contract')
    if expected is None:
        if supplied is not None or contract_required(template_id):
            raise ValueError(f'No registered assessment input policy for {template_id}')
        return presentation
    if template_id == 'C21-T01':
        presentation = _forward_axis_presentation(presentation)
    return {**presentation, 'assessment_input_contract': expected}


def contract_for_row(row):
    presentation = row.get('question_presentation') or {}
    supplied = presentation.get('assessment_input_contract')
    template_id = row.get('template_id') or (supplied or {}).get('template_id')
    expected = _presentation_policy(template_id, supplied)
    if expected is not None:
        if expected.get('profile') == ORTHOGRAPHIC_PROFILE:
            # Only the program generator issues this profile. A native frame
            # triplet cannot substitute for the three labelled metric grids.
            media = _row_files(row, 'media')
            group = f"program-v1:{template_id.split('-')[0]}:"
            if (not str(row.get('scene_group_id', '')).startswith(group)
                    or row.get('reference_frame') != 'three calibrated orthographic views'
                    or row.get('provided_information') != [
                        'projection', 'grid_spacing_m', 'object_identity', 'sphere_shape', 'axis_labels']
                    or len(media) != 3 or len(set(media)) != 3 or row.get('assets')):
                raise ValueError('Orthographic assessment requires three generated labelled metric grids')
            return expected
        parent = expected.get('policy_parent', template_id)
        policy_template = _SHARED_VISUAL_INPUT_POLICIES.get(parent, parent)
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
        elif lower in ('detection_vocabulary.json', 'class_vocabulary.json'):
            inferred = 'detection_vocabulary'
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
        'structured_json': {'public_json'}, 'detection_vocabulary': {'public_json'},
    }
    if role is not None:
        if not isinstance(role, str) or role not in role_representations:
            policy = contract_for_row(row)
            if inferred is None and source == 'media' and representation == 'image' and _CERTIFIED_VIEW_NAME.fullmatch(filename):
                inferred = 'rgb'
            allowed = policy['allowed_roles'] if policy else role_representations
            choices = [name for name in allowed if representation in role_representations.get(name, ())]
            if inferred in choices and inferred != 'structured_json':
                hint = f'Omit role to infer {inferred} from the file or set role="{inferred}".'
            elif choices:
                hint = 'Select a role matching the file and template: ' + ', '.join(sorted(choices)) + '.'
            else:
                hint = 'Check the representation and the allowed_roles of the frozen template.'
            raise ValueError(f'Unknown assessment input role: {str(role)[:64]}. {hint}')
        if representation not in role_representations[role]:
            raise ValueError(f'Assessment input role {role} conflicts with representation {representation}')
        # Historical filenames can imply a specific role. For other JSON
        # names, defer to the declared role and the existing payload validator.
        generic_json = inferred == 'structured_json' and role in _JSON_ROLE_SCHEMAS
        if inferred is not None and inferred != role and not generic_json:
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
            elif contract['target_capability'] == 'composed_observation' and value.get('camera_pose'):
                value['camera_pose'] = {'position_world_m': value['camera_pose']['position_world_m']}
            projected.append(value)
    roles = {entry['role'] for entry in projected}
    missing = sorted(set(contract['required_roles']) - roles)
    if missing:
        missing_roles = ', '.join(missing)
        raise ValueError(
            f'Assessment input contract is missing required target evidence: {missing_roles}. '
            'Attach the required public file and set its role in question_spec.observation_inputs. '
            'Use the zero-based index within media or assets. Put new overlays in question_assets '
            'after existing assets. Reuse the accepted frame and leave the original media intact.')
    if contract['template_id'] == 'C21-T01' and len({
            (entry['source'], entry['index']) for entry in projected if entry['role'] == 'calibration'}) < 2:
        raise ValueError('Supply a distinct calibration for each of the two viewing directions')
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


def validate_reference_payload(reference, data, *, template_id=None):
    if (template_id in ('C66-T01', 'C66-T03') and reference.get('role') == 'sensor_data'
            and data.get('sensor') != 'rgbd_point_cloud'):
        raise ValueError('Point cloud detection requires a public rgbd_point_cloud observation')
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
    elif (template_id == 'C72-T01' and role == 'identity_card' and isinstance(data, dict)
          and data.get('schema') == SCHEMA):
        from capabilities.dataset_authoring.history_sequence import card_locations

        valid = (set(data) == {'schema', 'role', 'object_id', 'positions'} and data.get('role') == role
                 and bool(card_locations(data)))
    elif role == 'detection_vocabulary':
        classes = data.get('allowed_classes') if isinstance(data, dict) else None
        valid = (isinstance(classes, list) and classes
                 and data.get('schema') == DETECTION_VOCABULARY
                 and set(data) <= {'schema', 'allowed_classes', 'class_labels'}
                 and all(isinstance(code, str) and code.strip() for code in classes)
                 and len(set(classes)) == len(classes))
        if valid and 'class_labels' in data:
            labels = data['class_labels']
            valid = (isinstance(labels, dict) and set(labels) == set(classes)
                     and all(isinstance(label, str) and label.strip() for label in labels.values()))
    elif role == 'measurement_card' and isinstance(data, dict) and data.get('schema') == SIZE_MEASUREMENT_SCHEMA:
        rows, epsilon = data.get('measurements'), data.get('epsilon_m')
        valid = (set(data) == {'schema', 'dimension', 'epsilon_m', 'measurements'}
                 and data['dimension'] == 'longest_local_span'
                 and type(epsilon) in (int, float) and math.isfinite(epsilon) and epsilon >= 0
                 and isinstance(rows, list) and len(rows) == 2 and all(
                     isinstance(row, dict) and set(row) == {'object_id', 'label', 'local_axis_spans_m'}
                     and all(isinstance(row[key], str) and row[key].strip() for key in ('object_id', 'label'))
                     and isinstance(row['local_axis_spans_m'], list) and len(row['local_axis_spans_m']) == 3
                     and all(type(span) in (int, float) and math.isfinite(span) and span >= 0
                             for span in row['local_axis_spans_m'])
                     for row in rows)
                 and rows[0]['object_id'] != rows[1]['object_id']
                 and abs(max(rows[0]['local_axis_spans_m']) - max(rows[1]['local_axis_spans_m'])) > epsilon)
    else:
        expected = _JSON_ROLE_SCHEMAS.get(role)
        valid = expected is None or isinstance(data, dict) and data.get('schema') in expected
    if not valid:
        message = f'Public JSON payload does not match declared assessment role {role}'
        if role == 'calibration':
            message += ('. Supply benchforge.camera-calibration/v1 with K, image_size and pixel_center_offset_px. '
                        'For certified RGB, omit the authored calibration reference so S4 can publish native calibration.')
        raise ValueError(message)


def project_public_json(value, role, contract):
    projected = copy.deepcopy(value)
    removed = []
    if role == 'calibration' and (contract or {}).get('calibration_fields'):
        allowed = set(contract['calibration_fields'])
        removed.extend(key for key in projected if key not in allowed)
        if 'camera_rotation_to_world_3x3' in allowed:
            rotation = None
            if isinstance(projected.get('camera_to_world_4x4'), list):
                matrix = projected['camera_to_world_4x4']
                if len(matrix) != 4 or any(not isinstance(row, list) or len(row) != 4 for row in matrix):
                    raise ValueError('Expected a 4 by 4 camera-to-world calibration matrix')
                rotation = [row[:3] for row in matrix[:3]]
            elif isinstance(projected.get('T_world_camera_usd'), list):
                from capabilities.dataset_authoring.fixed_native import optical_rotation

                rotation = optical_rotation({'matrix_layout': 'usd_row_vectors', **projected}).tolist()
            if rotation is not None:
                projected['camera_rotation_to_world_3x3'] = rotation
        if contract.get('template_id') == 'C21-T01':
            import numpy as np

            try:
                rotation = np.asarray(projected.get('camera_rotation_to_world_3x3'), dtype=float)
            except (ValueError, TypeError) as error:
                raise ValueError('Each viewing direction requires a calibrated rotation') from error
            if (rotation.shape != (3, 3) or not np.isfinite(rotation).all()
                    or not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-6, rtol=0)
                    or np.linalg.det(rotation) <= 0):
                raise ValueError('Each viewing direction requires a proper calibrated rotation')
            projected['camera_rotation_to_world_3x3'] = rotation.tolist()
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
        'camera_pose': re.compile(
            rf'camera position|camera forward|camera pose|camera orientation|'
            rf'\bworld(?:[- ](?:frame|space))?[- ]cent(?:er|re)s?\b|'
            rf'\b(?:entity|object)[- ]cent(?:er|re)s?[- ]world[- ]coordinates\b|'
            rf'camera_to_world_4x4|T_world_camera_usd|position_world_m|'
            rf'{historic.camera_position}|{historic.camera_pose}|{historic.camera_forward}|'
            rf'{historic.camera_heading}|{historic.center_world_coordinates}', re.I),
    }


_PUBLIC_INFORMATION_ROLES = {
    'rgb_view': 'rgb', 'rgb_image': 'rgb', 'marker_image': 'marker_image',
    'camera_calibration': 'calibration', 'calibration_card': 'calibration',
    'camera_pose': 'camera_pose', 'depth_map': 'depth', 'depth_image': 'depth',
    'validity_mask': 'validity_mask', 'instance_mask': 'instance_mask',
    'measurement_card': 'measurement_card', 'identity_card': 'identity_card',
    'goal_card': 'goal_card', 'target_reference': 'target_reference',
}


def project_provided_information(template_id, value):
    """Keep structured public-availability declarations consistent with the packet."""
    contract = contract_for_template(template_id)
    if not contract:
        return value
    allowed = set(contract['allowed_roles'])
    if isinstance(value, list):
        return [item for item in value if not isinstance(item, str) or
                _PUBLIC_INFORMATION_ROLES.get(item.removeprefix('public_'), '') in allowed or
                item.removeprefix('public_') not in _PUBLIC_INFORMATION_ROLES]
    if not isinstance(value, dict):
        return value
    excluded = [pattern for role, pattern in _role_terms().items() if role not in allowed]
    return {key: item for key, item in value.items()
            if not (type(item) is bool and key.startswith('public_')
                    and any(pattern.search(key.replace('_', ' ')) for pattern in excluded))}


def _project_stem(template_id, stem):
    """Remove references to withheld channels without changing the measurement."""
    # Only strip registered prefixes. The final role audit rejects unknown evidence claims.
    if template_id == 'C11-T01':
        stem = re.sub(r'using the radius (?:provided|given|specified) (?:on|in|by) the (?:public )?measurement card',
                      'using the given radius', stem, flags=re.I)
    elif template_id == 'C06-T01':
        stem = re.sub(r'^(?:look at|observe|examine) the (?:attached |provided )?pixel marker image'
                      r'(?: \([^)]*\))?:\s*', '', stem, flags=re.I)
        stem = re.sub(r'^In Figure \d+, the marked points are\b',
                      'The marked points are', stem, flags=re.I)
    elif template_id == 'C09-T01':
        stem = re.sub(r'^Figure \d+ shows a calibrated view of [^.!?]+\.\s+', '', stem, flags=re.I)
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
    if template_id == 'C06-T01' and 'calibration' in excluded:
        # Ordering uses the raster on a common scale. The removed calibration
        # prose may have contained the only explanation of that scale.
        condition = ('Read the published depth raster at the stated zero-based pixel coordinates. '
                     'Compare its raw values on the same scale, with larger values indicating greater depth.')
        if condition not in result['conditions']:
            result['conditions'].append(condition)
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
    if contract.get('profile') == ORTHOGRAPHIC_PROFILE:
        if [(ref['source'], ref['index']) for ref in references] != [('media', i) for i in range(3)]:
            raise ValueError('Orthographic assessment requires all three ordered projections')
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

