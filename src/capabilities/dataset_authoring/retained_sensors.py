"""Bind native action and camera readbacks to a retained decision checkpoint."""
import math
import re

from capabilities.dataset_authoring.public_sensors import _calibration, _label, validate_sensor_mount
from capabilities.dataset_authoring.retained_control import number


PRIM = re.compile(r'/World/Scene(?:/[A-Za-z_][A-Za-z0-9_]*)+')
ROLE_CHANNELS = {'imu': 'imu', 'contacts': 'contact', 'rgbd': 'rgbd_point_cloud'}
IMU_FIELDS = ('specific_force_body_m_s2', 'angular_velocity_body_rad_s', 'orientation_world_xyzw')


def validate_profile(profile, declaration):
    if not isinstance(profile, dict) or not {'carrier_path', 'channels'} <= profile.keys():
        raise ValueError('Retained sensing needs a carrier path and specified channels')
    channels = profile['channels']
    if (not isinstance(channels, list) or not channels
            or any(channel not in ROLE_CHANNELS.values() for channel in channels)
            or len(set(channels)) != len(channels)):
        raise ValueError('Retained sensor channels must be distinct supported channels')
    fields = {'carrier_path', 'channels'} | ({'contact_labels'} if 'contact' in channels else set())
    path = profile['carrier_path']
    if set(profile) != fields or not isinstance(path, str) or not PRIM.fullmatch(path):
        raise ValueError('Retained sensing requires an authored carrier and the matching sensor fields')
    cameras = [declaration['camera_path']]
    cameras.extend(room['camera_path'] for room in declaration.get('controller', {}).get('rooms', {}).values())
    if any(not camera.startswith(path + '/') for camera in cameras):
        raise ValueError('Every retained decision camera must be mounted under the same sensor carrier')
    if 'contact_labels' in profile:
        labels = profile['contact_labels']
        if (not isinstance(labels, dict) or not 2 <= len(labels) <= 128 or path not in labels
                or any(not isinstance(body, str) or not PRIM.fullmatch(body) or not _label(label)
                       for body, label in labels.items()) or len(set(labels.values())) != len(labels)):
            raise ValueError('Retained contacts require distinct public labels for the carrier and native counterpart bodies')
    return profile


def validate_binding(declaration, template):
    roles = {ROLE_CHANNELS[role['kind']] for role in (template.get('evidence_roles') or {}).values()
             if role['kind'] in ROLE_CHANNELS}
    planned = (template.get('observation_requirements') or {}).get('retained_sensor_channels', [])
    declared = declaration.get('sensor_observation', {}).get('channels', [])
    if set(planned) != roles or set(declared) != roles:
        raise ValueError('Retained sensor declaration must match the published episode roles and planned channels')


def _vector(value, count):
    return isinstance(value, list) and len(value) == count and all(map(number, value))


def validate_imu_sample(sample):
    if (not isinstance(sample, dict)
            or any(not _vector(sample.get(key), 4 if key == 'orientation_world_xyzw' else 3)
                   for key in IMU_FIELDS)
            or not math.isclose(math.hypot(*sample['orientation_world_xyzw']), 1, abs_tol=1e-3)):
        raise ValueError('The retained IMU needs finite vectors and a unit orientation quaternion')


def _timestamp(tick, dt):
    if type(tick) is not int or tick < 0 or not number(dt) or dt <= 0:
        raise ValueError('Invalid retained sensor tick or time step')
    elapsed = tick * dt
    if not number(elapsed):
        raise ValueError('Invalid retained sensor timestamp')
    return elapsed


def validate_checkpoint(profile, record, *, steps, physics_steps):
    tick = record.get('physics_tick')
    dt = record.get('dt')
    if (record.get('steps') != steps or record.get('state_version') != steps + 1
            or tick != steps * physics_steps or record.get('timestamp_s') != _timestamp(tick, dt)):
        raise ValueError('Cached sensor observation does not match its retained checkpoint')
    if 'imu' in profile['channels']:
        samples = record.get('sensors')
        if not isinstance(samples, dict) or ('imu' in samples) != bool(tick):
            raise ValueError('Cached IMU presence does not match its retained checkpoint')
        if tick:
            validate_imu_sample(samples['imu'])


def _imu(result, path):
    sample = result.get('imu')
    if result.get('imu_body') != path or result.get('imu_model') != 'ideal_body_frame_specific_force':
        raise ValueError('The native action lacks its mounted final-tick IMU reading')
    validate_imu_sample(sample)
    return {key: sample[key] for key in IMU_FIELDS}


def _contacts(result, path, labels, tick):
    names = sorted(labels.values())
    if not tick:
        return {'status': 'unavailable', 'object_labels': names, 'points': []}
    reports = result.get('contacts')
    original = reports.get(path) if isinstance(reports, dict) else None
    if not isinstance(original, list):
        raise ValueError('The native action lacks a final-tick report for the contact carrier')
    points = []
    for point in original:
        other = point.get('other_prim_path')
        if other not in labels:
            raise ValueError('A native contact counterpart has no bound public object label')
        normal = point.get('normal_world')
        force = point.get('normal_force_n')
        separation = point.get('separation_m')
        position = point.get('position_world_m')
        if (not _vector(position, 3) or not _vector(normal, 3)
                or not math.isclose(math.hypot(*normal), 1.0, abs_tol=1e-3)
                or not number(force) or not number(separation)):
            raise ValueError('The native action reported malformed contact geometry or force')
        # The native sensor may report signed normal force. The public operator
        # compares magnitudes, and the original signed reading remains in the action receipt.
        points.append({'body': labels[path], 'other_body': labels[other], 'position_world_m': position,
                       'normal_world': normal, 'normal_force_n': abs(force), 'separation_m': separation})
    return {'status': 'reported' if points else 'empty', 'object_labels': names, 'points': points}


def _rgbd(frame, files):
    import numpy as np
    from capabilities.data_acquisition.measurements.public_measurements import backproject_rgbd
    from capabilities.isaac_sim.evidence import resolve_artifact
    from storage.capture_arrays import load_capture_array

    width, height = map(int, frame['resolution'])
    fov = frame.get('fov_degrees')
    if not number(fov) or not 0 < fov < 180:
        raise ValueError('The native RGB-D frame lacks its perspective field of view')
    focal = width / (2 * math.tan(math.radians(fov) / 2))
    transform = np.asarray(frame['camera_world'], dtype=float) @ np.diag([1, -1, -1, 1])
    calibration = {'K': [[focal, 0, width / 2], [0, focal, height / 2], [0, 0, 1]],
                   'image_size_px': [width, height], 'pixel_center_offset_px': [.5, .5],
                   'T_reference_camera_optical': transform.tolist(), 'depth_kind': 'axial_depth'}
    _calibration(calibration)
    arrays = resolve_artifact(frame.get('annotations', {}).get('arrays'), files)
    with load_capture_array(arrays) as native:
        depth, valid = native['depth_m'], native['valid']
    if depth.shape != (height, width) or valid.shape != depth.shape:
        raise ValueError('Native depth geometry does not match the decision RGB frame')
    points, (y, x) = backproject_rgbd(depth, valid, calibration, reference=False)
    if not len(points):
        raise ValueError('The native decision frame has no valid RGB-D depth pixels')
    # Publish one measured point per 16-pixel cell to bound per-decision model context.
    cells = (y // 16) * ((width + 15) // 16) + x // 16
    _, selected = np.unique(cells, return_index=True)
    return {'calibration': calibration, 'point_sampling': 'first_valid_pixel_per_16px_cell',
            'points_camera_optical_m': points[selected].tolist(),
            'pixels_xy': np.column_stack((x[selected], y[selected])).tolist()}, arrays


def observe(profile, result, frame, files, *, camera, root, previous):
    path = profile['carrier_path']
    channels = profile['channels']
    native_mount = frame.get('sensor_mount')
    if frame.get('camera') != camera or not isinstance(native_mount, dict) or native_mount.get('carrier_path') != path:
        raise ValueError('The decision RGB camera was not certified on the declared native carrier')
    mount = {key: native_mount.get(key) for key in ('carrier_motion', 'T_body_camera_usd')}
    mount['kind'] = 'rigid_camera_carrier'
    validate_sensor_mount(mount, require_movable=True)
    mounts = {} if previous is None else dict(previous['sensor_evidence']['camera_mounts'])
    if camera in mounts and mounts[camera] != mount:
        raise ValueError('The retained camera-to-carrier calibration changed during execution')
    mounts[camera] = mount
    tick = result['physics_tick']
    timestamp = _timestamp(tick, result['dt'])
    if previous is not None and (timestamp <= previous['timestamp_s']
                                 or result['dt'] != previous.get('dt', result['dt'])):
        raise ValueError('The native sensor timestamp must advance with the retained time step')
    sensors = {}
    evidence = {'schema': 'benchforge.retained-sensor-evidence/v1', 'camera': camera,
                'camera_mounts': mounts, 'sources': {}}
    if 'imu' in channels:
        evidence['sources']['imu'] = 'ideal_physx_derived'
        if tick:
            sensors['imu'] = _imu(result, path)
    if 'contact' in channels:
        sensors['contacts'] = _contacts(result, path, profile['contact_labels'], tick)
        evidence['sources']['contacts'] = 'physx_contact_report'
    if 'rgbd_point_cloud' in channels:
        sensors['rgbd'], arrays = _rgbd(frame, files)
        evidence['sources']['rgbd'] = 'rgbd_backprojection'
        evidence['depth_artifact'] = arrays.relative_to(root).as_posix()
    return {'sensors': sensors, 'timestamp_s': timestamp, 'sensor_evidence': evidence}
