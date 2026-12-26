"""Public observation channels shared by template planning and authoring."""

CHANNEL_ALIASES = {'rgb_marked': 'rgb', 'contact_records': 'contact', 'contacts': 'contact',
                   'point_cloud': 'rgbd_point_cloud'}
MULTI_ROOM_CONTROLLER_VERSION = 'ovphysx-multi-room-gripper/v1'
SENSOR_CHANNELS = frozenset({'imu', 'contact', 'rgbd_point_cloud'})


def observation_channels(channels):
    if not isinstance(channels, (tuple, list)) or any(not isinstance(name, str) for name in channels):
        raise ValueError('observation_requirements.channels must be a list of channel names')
    return {CHANNEL_ALIASES.get(name, name) for name in channels}


def sensor_channels(channels):
    return observation_channels(channels) & SENSOR_CHANNELS
