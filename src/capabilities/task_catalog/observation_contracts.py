"""Public observation channels shared by template planning and authoring."""

CHANNEL_ALIASES = {'rgb_marked': 'rgb', 'contact_records': 'contact', 'contacts': 'contact',
                   'point_cloud': 'rgbd_point_cloud'}
MULTI_ROOM_CONTROLLER_VERSION = 'ovphysx-multi-room-gripper/v1'
DETECTION_VOCABULARY = 'benchforge.public-detection-vocabulary/v1'
SENSOR_CHANNELS = frozenset({'imu', 'contact', 'rgbd_point_cloud'})


# Minimum physical views per item for fixed answer programs using separate cameras.
# A variant inherits the physical minimum of its executable base.
_FIXED_PUBLIC_VIEWS = {
    'C11-T03': 2, 'C19-T02': 2,
    'C20-T01': 2, 'C20-T02': 2, 'C20-T03': 3,
    'C21-T01': 2, 'C21-T02': 2, 'C21-T03': 2,
    'C22-T01': 2, 'C22-T02': 2, 'C22-T03': 3,
    'C23-T01': 2, 'C23-T02': 2, 'C23-T03': 3,
    'C27-T01': 2, 'C27-T02': 2, 'C27-T03': 2,
    'C28-T01': 2, 'C28-T02': 2, 'C28-T03': 2,
    'C29-T02': 2, 'C29-T03': 2,
    'C32-T02': 2, 'C32-T03': 2, 'C60-T03': 2,
    'C65-T02': 2, 'C66-T02': 2, 'C68-T03': 2, 'C69-T02': 2, 'P003-T03': 2,
}


def execution_template_id(template):
    """V3 parents describe lineage. Parameter variants inherit their parent's execution rules."""
    if 'composition_anchor' in template:
        return template['id']
    return template.get('base_template_id', template['id'])


def minimum_public_views(template):
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import distinct_view_groups

        return max(map(len, distinct_view_groups(template['operator_program'])), default=1)
    return _FIXED_PUBLIC_VIEWS.get(execution_template_id(template), 1)


def observation_channels(channels):
    if not isinstance(channels, (tuple, list)) or any(not isinstance(name, str) for name in channels):
        raise ValueError('observation_requirements.channels must be a list of channel names')
    return {CHANNEL_ALIASES.get(name, name) for name in channels}


def sensor_channels(channels):
    return observation_channels(channels) & SENSOR_CHANNELS


def default_observation_requirements(template_id, requirements=None):
    channels = {
        'C62-T01': ('rgb', 'depth', 'calibration'),
        'C66-T01': ('rgbd_point_cloud',),
        'C66-T03': ('rgbd_point_cloud',),
    }.get(template_id)
    if channels is None:
        return requirements
    requirements = dict(requirements or {})
    current = requirements.get('channels', ())
    observation_channels(current)  # Validate the raw structure before merging.
    requirements['channels'] = list(dict.fromkeys((*current, *channels)))
    return requirements
