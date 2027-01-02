"""Reconstruct temporal state and camera observations from native jobs and their private requests."""
import math
from pathlib import Path
import re

import numpy as np

from capabilities.isaac_sim.grpc.unified_transport import document
from capabilities.isaac_sim.retained_delivery import _projection
from capabilities.isaac_sim.retained_view_output import frame_output


ROLES = {'camera_edit': 'scene.edit', 'physics_step': 'physics.step',
         'state_observation': 'world.observe', 'sensor_capture': 'scene.capture'}


def _finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def _vector(value, size):
    return isinstance(value, list) and len(value) == size and all(_finite(n) for n in value)



def _unit_quaternion(value):
    return _vector(value, 4) and math.isclose(math.fsum(n * n for n in value), 1.,
                                            rel_tol=0., abs_tol=1e-5)


def _ideal_imu_consistency(reading, body):
    """Validate the declared ideal sensor using the body's same-tick world state."""
    orientation = body['orientation_xyzw']
    measured = reading['orientation_world_xyzw']
    norm = math.sqrt(math.fsum(n * n for n in orientation))
    measured_norm = math.sqrt(math.fsum(n * n for n in measured))
    alignment = abs(math.fsum(a * b for a, b in zip(orientation, measured))) / (norm * measured_norm)
    if not math.isclose(alignment, 1., rel_tol=0., abs_tol=1e-5):
        raise ValueError('Native ideal IMU orientation disagrees with the target body')
    x, y, z, w = orientation
    x, y, z, w = (n / norm for n in orientation)
    # Columns are the body axes expressed in world coordinates.
    axes = ((1 - 2 * (y*y + z*z), 2 * (x*y + z*w), 2 * (x*z - y*w)),
            (2 * (x*y - z*w), 1 - 2 * (x*x + z*z), 2 * (y*z + x*w)),
            (2 * (x*z + y*w), 2 * (y*z - x*w), 1 - 2 * (x*x + y*y)))
    expected = [math.fsum(a * b for a, b in zip(axis, body['angular_velocity_world_rad_s']))
                for axis in axes]
    if any(not math.isclose(actual, wanted, rel_tol=1e-5, abs_tol=1e-6)
           for actual, wanted in zip(reading['angular_velocity_body_rad_s'], expected)):
        raise ValueError('Native ideal IMU angular velocity disagrees with the target body')


def _matrix4(value):
    return isinstance(value, list) and len(value) == 4 and all(_vector(row, 4) for row in value)


def _matching_body(stepped, observed, body_path):
    """Match the same native body at one tick even for scoped observations."""
    def select(bodies):
        if not isinstance(bodies, list):
            raise ValueError('Native rigid body states are missing')
        matches = [body for body in bodies if isinstance(body, dict) and body.get('prim_path') == body_path]
        if len(matches) != 1:
            raise ValueError('Expected exactly one native state for the target body: ' + body_path)
        return matches[0]

    before, after = select(stepped.get('bodies')), select(observed.get('bodies'))
    if before != after:
        raise ValueError('Native step and observer disagree on the target rigid body')
    return [after]


def _selected_camera(frames, changes, edit_result, cameras, camera_path, body_path):
    if (not isinstance(frames, list) or not isinstance(changes, list)
            or not isinstance(cameras, list) or edit_result.get('changes_applied') != len(changes)
            or any(not isinstance(frame, dict) for frame in frames)
            or any(not isinstance(change, dict) for change in changes)):
        raise ValueError('Invalid native camera transform or frame batch')
    if camera_path is None:
        if len(frames) != 1 or len(changes) != 1:
            raise ValueError('Each trajectory sample requires exactly one camera transform and one original frame')
        return frames[0], changes[0]
    if (any(not isinstance(camera, str) for camera in cameras) or len(set(cameras)) != len(cameras)
            or [frame.get('camera') for frame in frames] != cameras):
        raise ValueError('Captured camera identities differ from the native request')
    paths = [change.get('path') for change in changes]
    if (any(not isinstance(path, str) for path in paths) or len(set(paths)) != len(paths)
            or camera_path not in paths or body_path in cameras):
        raise ValueError('Batched camera transforms must uniquely cover the captured cameras')
    if camera_path not in cameras:
        raise ValueError('Selected native camera is missing from the capture: ' + camera_path)
    return frames[cameras.index(camera_path)], changes[paths.index(camera_path)]


def _edited_body(job_and_args, session, import_path, previous, step, body_path):
    job, args = job_and_args
    result = document(job)['result']
    if args.get('session_id') != session or result.get('session_id') != session:
        raise ValueError('Native body edit must refer to the same imported session')
    created = job.created_at_unix
    if not _finite(created) or not previous['created'] < created <= step.created_at_unix:
        raise ValueError('Native body edit must precede the measured physics step in the same sample')
    changes = args.get('changes')
    if not isinstance(changes, list) or not changes or result.get('changes_applied') != len(changes):
        raise ValueError('Native body edit must report every applied transform')
    paths = []
    for change in changes:
        if (not isinstance(change, dict) or set(change) - {'op', 'path', 'translation', 'rotation_deg'}
                or change.get('op') != 'transform' or not _vector(change.get('translation'), 3)
                or ('rotation_deg' in change and not _vector(change['rotation_deg'], 3))):
            raise ValueError('Native body edit must apply a finite rigid body transform')
        path = change.get('path')
        if not isinstance(path, str) or not path.startswith(import_path + '/'):
            raise ValueError('Native body edit must target the measured rigid body below the imported prim')
        paths.append(path)
    if len(set(paths)) != len(paths) or body_path is not None and body_path not in paths:
        raise ValueError('Native body edit must target the measured rigid body below the imported prim')
    if body_path is None and len(paths) != 1:
        raise ValueError('Specify body_path to select the measured body in a batched native edit')
    return body_path or paths[0]


def _selected_sensors(stepped, observed, body_path, *, require_imu):
    sensors = {}
    if body_path is not None and (require_imu or body_path in (stepped.get('imu') or {})):
        readings = stepped.get('imu')
        reading = readings.get(body_path) if isinstance(readings, dict) else None
        if (not isinstance(reading, dict) or not stepped.get('imu_model')
                or not _vector(reading.get('specific_force_body_m_s2'), 3)
                or not _vector(reading.get('angular_velocity_body_rad_s'), 3)
                or not _unit_quaternion(reading.get('orientation_world_xyzw'))):
            raise ValueError('Native IMU reading is missing for the target body: ' + body_path)
        if 'imu' in observed:
            observed_imu = observed['imu']
            if (not isinstance(observed_imu, dict) or observed_imu.get(body_path) != reading
                    or observed.get('imu_model') != stepped['imu_model']):
                raise ValueError('Native step and observer disagree on the target IMU')
        if stepped['imu_model'] == 'ideal_body_frame_specific_force':
            body, = _matching_body(stepped, observed, body_path)
            _ideal_imu_consistency(reading, body)
        sensors.update(imu={body_path: reading}, imu_model=stepped['imu_model'])
    for name, model in (('contacts', 'contact_model'), ('imu', 'imu_model')):
        if name in sensors or name not in observed:
            continue
        source = stepped.get(name)
        if isinstance(source, dict) and isinstance(observed[name], dict):
            source = {path: source[path] for path in observed[name] if path in source}
        if observed[name] != source or observed.get(model) != stepped.get(model):
            raise ValueError('Native step and observer report different sensor data: ' + name)
        sensors.update({name: observed[name], model: observed.get(model)})
    return sensors


def _mounted_pose(frame, bodies, body_path):
    mount = frame.get('sensor_mount')
    if not isinstance(mount, dict) or mount.get('carrier_path') != body_path or not body_path:
        return None
    body = next((body for body in bodies if body['prim_path'] == body_path), None)
    relative = mount.get('T_body_camera_usd')
    if body is None or not _matrix4(relative):
        raise ValueError('Native mounted camera has no matching body pose and installation transform')
    x, y, z, w = body['orientation_xyzw']
    pose = np.eye(4)
    pose[:3, :3] = (
        (1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w)),
        (2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w)),
        (2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y)),
    )
    pose[:3, 3] = body['position_world_m']
    return pose @ np.asarray(relative)


def _inventory(jobs, native, previous, import_path, step_time, *, body_path=None):
    current = native['state_observation'].get('object_inventory')
    prior = previous.get('object_inventory')
    edit = jobs.get('lifecycle_edit')
    if current is None and edit is None:
        # A body-scoped native observer returns the requested rigid-body state
        # without a global inventory. Do not invent an inventory for this tick;
        # lifecycle replay still requires every original full inventory.
        scoped = jobs['state_observation'][1].get('bodies')
        if prior is None or (body_path is not None and isinstance(scoped, list) and body_path in scoped):
            return {}
    if (not isinstance(current, list) or any(not isinstance(path, str)
            or not path.startswith(import_path + '/')
            or path.rsplit('/', 2)[-2] != 'Objects' for path in current)
            or len(current) != len(set(current))):
        raise ValueError('Expected a complete native object inventory at each measured tick')
    changes = [] if not edit else edit[1].get('changes')
    if edit and (prior is None or not previous['created'] < edit[0].created_at_unix <= step_time
                 or not isinstance(changes, list) or not changes
                 or native['lifecycle_edit'].get('changes_applied') != len(changes)):
        raise ValueError('Object presence edits require a preceding inventory and completed pre-step receipt')
    if prior is not None:
        expected = set(prior)
        for change in changes:
            if (not isinstance(change, dict) or set(change) != {'op', 'path', 'present'}
                    or change['op'] != 'object_presence' or not isinstance(change['path'], str)
                    or type(change['present']) is not bool):
                raise ValueError('Expected a native object_presence edit')
            if change['present']:
                expected.add(change['path'])
            else:
                expected.discard(change['path'])
        if expected != set(current):
            raise ValueError('Native object inventory change disagrees with the applied lifecycle edits')
    return {'object_inventory': current, **({'lifecycle_changes': changes} if changes else {})}


def sample_evidence(jobs, session, import_path, previous, *, camera_path=None, body_path=None,
                    event_subject=None, reference_body_paths=(), require_imu=True):
    edit, capture = jobs.get('camera_edit'), jobs.get('sensor_capture')
    step, observation = jobs['physics_step'], jobs['state_observation']
    ordered = [pair for pair in (edit, step, observation, capture) if pair is not None]
    times = [job[0].created_at_unix for job in ordered]
    step_time = step[0].created_at_unix
    if (not all(_finite(t) for t in times) or not previous['created'] < min(times)
            or (edit and edit[0].created_at_unix > step_time)
            or observation[0].created_at_unix < step_time
            or (capture and capture[0].created_at_unix < step_time)):
        raise ValueError('Native edits and physics steps must precede measured state and capture')
    native = {}
    for name, (job, args) in jobs.items():
        value = document(job)['result']
        if args.get('session_id') != session or value.get('session_id') != session:
            raise ValueError(f'Native trajectory jobs must refer to the same imported session: {name} '
                             f'job {job.job_id} differs from the import. Use its original import_job_id '
                             'and all sample jobs from that world, or collect a fresh registered trajectory.')
        native[name] = value
    inventory = _inventory(jobs, native, previous, import_path, step_time, body_path=body_path)
    edit_result, captured = native.get('camera_edit'), native.get('sensor_capture')
    stepped, observed = native['physics_step'], native['state_observation']
    tick, dt, steps = stepped.get('physics_tick'), stepped.get('dt'), stepped.get('steps')
    if (not _finite(tick) or int(tick) != tick or not _finite(dt) or dt <= 0
            or not _finite(steps) or steps <= 0 or int(steps) != steps
            or tick <= previous['tick'] or (previous['dt'] is not None and tick - previous['tick'] != steps)
            or observed.get('physics_tick') != tick or (captured and captured.get('physics_tick') != tick)
            or observed.get('dt') != dt or previous['dt'] not in (None, dt)):
        raise ValueError('Step, observation and capture must share one strictly advancing native physics clock')
    if step[1].get('steps') != steps or step[1].get('dt', dt) != dt:
        raise ValueError('Native physics clock disagrees with its submitted step')
    if 'body_edit' in jobs:
        body_path = _edited_body(jobs['body_edit'], session, import_path, previous, step[0], body_path)
    bodies = observed.get('bodies')
    if body_path is not None:
        bodies = _matching_body(stepped, observed, body_path)
    elif not isinstance(bodies, list) or (not bodies and camera_path is None and not capture) or stepped.get('bodies') != bodies:
        raise ValueError('Native step and observer must report the same rigid body state')
    if event_subject and event_subject != body_path and not any(body.get('prim_path') == event_subject for body in bodies):
        bodies = [*bodies, *_matching_body(stepped, observed, event_subject)]
    # Historical relations need both measured entities at the same native tick.
    # Keep the primary selected body first for existing trajectory consumers.
    for reference_path in reference_body_paths:
        if not any(body.get('prim_path') == reference_path for body in bodies):
            bodies.extend(_matching_body(stepped, observed, reference_path))
    for body in bodies:
        if (not isinstance(body, dict) or not str(body.get('prim_path', '')).startswith(import_path + '/')
                or not all(_vector(body.get(key), size) for key, size in (
                    ('position_world_m', 3), ('orientation_xyzw', 4),
                    ('linear_velocity_world_m_s', 3), ('angular_velocity_world_rad_s', 3)))):
            raise ValueError('Native rigid body pose or velocity is missing')
        if not _unit_quaternion(body['orientation_xyzw']):
            raise ValueError('Native rigid body orientation is not a unit quaternion')
    frame, change = None, None
    camera = camera_path or previous.get('camera')
    camera_pose = previous.get('camera_pose')
    camera_changed = edit and camera is not None and any(
        row.get('path') == camera for row in edit[1].get('changes', []))
    if camera_changed:
        applied = edit_result.get('camera_world')
        # Legacy captured samples can certify their translation directly.
        if applied is not None or captured is None:
            if not isinstance(applied, dict) or not _matrix4(applied.get(camera)):
                raise ValueError('Native camera edit did not return a finite matrix')
            camera_pose = applied[camera]
    if captured is None:
        sensors = _selected_sensors(stepped, observed, body_path, require_imu=require_imu)
        return {'step': int(tick), 'timestamp_sim': tick * dt, 'timestamp_source': 'step_dt',
                'dt': dt, 'steps': int(steps), 'created': max(times), 'sensors': sensors,
                'camera': camera, 'camera_pose': camera_pose, 'bodies': bodies,
                'jobs': {key: pair[0].job_id for key, pair in jobs.items()}, **inventory}
    edits_camera = edit and (camera is None or camera_changed)
    if edits_camera:
        frame, change = _selected_camera(captured.get('frames'), edit[1].get('changes'),
                                         edit_result, capture[1].get('cameras'), camera_path, body_path)
        camera = frame.get('camera')
        if (not isinstance(camera, str) or not camera.startswith(import_path + '/')
                or set(change) - {'op', 'path', 'translation', 'rotation_deg'} or change.get('op') != 'transform'
                or change.get('path') != camera or camera == body_path or not _vector(change.get('translation'), 3)
                or (camera_path is None and capture[1].get('cameras') != [camera])):
            raise ValueError('Trajectory must contain a native camera transform on the captured camera')
    else:
        requested = capture[1].get('cameras') or []
        frames = captured.get('frames') or []
        if not camera or camera not in requested or [row.get('camera') for row in frames] != requested:
            raise ValueError('Inherited or fixed camera is absent from the native capture')
        frame = frames[requested.index(camera)]
    if not isinstance(camera, str) or not camera.startswith(import_path + '/'):
        raise ValueError('Captured camera is outside the imported scene')
    if capture[1].get('annotations') is False:
        raise ValueError('Original capture explicitly omitted required geometric annotations: ' + camera)
    if capture[1].get('annotations') is True or camera_path is not None or 'body_edit' in jobs:
        annotations = frame.get('annotations') or {}
        if not frame.get('image') or not annotations.get('arrays') or not annotations.get('labels'):
            raise ValueError('Selected native frame lacks RGB or required annotation artifacts: ' + camera)
    matrix = frame.get('camera_world')
    if not _matrix4(matrix):
        raise ValueError('Native capture has no valid camera-to-world matrix')
    applied = edit_result.get('camera_world') if edit and change else None
    mounted = _mounted_pose(frame, bodies, body_path)
    if mounted is not None:
        matches = bool(np.allclose(matrix, mounted, rtol=0, atol=1e-4))
    elif change is None:
        matches = camera_pose is None or all(
            math.isclose(actual, wanted, abs_tol=1e-4)
            for actual_row, expected_row in zip(matrix, camera_pose)
            for actual, wanted in zip(actual_row, expected_row))
    elif applied is None:
        # Legacy receipts have only the local translation from the frozen request.
        matches = all(math.isclose(matrix[i][3], n, abs_tol=1e-4)
                      for i, n in enumerate(change['translation']))
    else:
        expected = applied.get(camera) if isinstance(applied, dict) else None
        matches = _matrix4(expected) and all(
            math.isclose(actual, wanted, abs_tol=1e-4)
            for actual_row, expected_row in zip(matrix, expected)
            for actual, wanted in zip(actual_row, expected_row))
    if not matches:
        raise ValueError('Native camera readout differs from the applied transform')
    if previous.get('camera') not in (None, camera):
        raise ValueError('An observation trajectory must follow one native camera')
    sensors = _selected_sensors(stepped, observed, body_path, require_imu=require_imu)
    return {'step': int(tick), 'timestamp_sim': tick * dt, 'timestamp_source': 'step_dt',
            'dt': dt, 'steps': int(steps), 'created': max(times), 'sensors': sensors,
            'camera': camera, 'camera_pose': matrix, 'bodies': bodies, 'frame': frame,
            'jobs': {key: pair[0].job_id for key, pair in jobs.items()}, **inventory}


def deliver_frame(client, job, frame, root, identity):
    annotations = frame.get('annotations') or {}
    if not frame.get('image') or not annotations.get('arrays') or not annotations.get('labels'):
        raise ValueError('Native frame does not have the required original RGB and geometric annotations')
    current_job = client.get(job.job_id)
    if (current_job.request_id, current_job.revision, current_job.state) != (job.request_id, job.revision, job.state):
        raise ValueError('Native capture changed before delivery: ' + job.job_id)
    projection = _projection(current_job, frame)
    expected = client.artifact_checksums(projection, required=False)
    # Different cameras in the same native job have disjoint immutable manifests.
    files = client.download(projection, root / job.job_id / projection.artifacts[0].artifact_id)
    by_id = {item['artifact_id']: item for item in files}
    for artifact, checksum in expected.items():
        if by_id[artifact]['sha256'] != checksum:
            raise ValueError('Downloaded native trajectory frame differs from its transport digest')
    keys = {'rgb': frame['image'], 'annotations.npz': frame['annotations']['arrays'],
            'labels.json': frame['annotations']['labels']}
    delivered = {}
    for key, reference in keys.items():
        item = by_id[reference.removeprefix('artifact://')]
        source = Path(item['source_path'])
        stat = source.stat()
        delivered[key] = {'artifact_id': item['artifact_id'], 'path': str(source), 'size': stat.st_size,
                          'sha256': item['sha256'], 'version': [stat.st_size, stat.st_mtime_ns]}
    rgb = delivered.pop('rgb')
    name = by_id[rgb['artifact_id']]['name']
    view = frame.get('view_id')
    if view is None and name == 'render.png':
        # sample_evidence already matched the only frame to the requested camera.
        # The native RGB artifact and job ID identify this frame across samples.
        view = 'view_0'
    else:
        if view is None:
            view = Path(name).stem
        if not isinstance(view, str) or not re.fullmatch(r'view_[0-9]+', view) or name != view + '.png':
            raise ValueError('Captured RGB has no unambiguous native view ID')
    # The rendered optical readout supplies the target direction and FOV for
    # the same artifact/array/calibration validator as retained view delivery.
    matrix, fov = frame['camera_world'], frame.get('fov_degrees')
    if not _finite(fov) or not 0 < fov < 180:
        raise ValueError('Native trajectory has no valid horizontal field of view')
    position = [row[3] for row in matrix[:3]]
    camera = {'position': position, 'target': [p - row[2] for p, row in zip(position, matrix)],
              'focal_length_mm': 1., 'horizontal_aperture_mm': 2 * math.tan(math.radians(fov) / 2)}
    resolution = frame.get('resolution')
    if (not _vector(resolution, 2) or resolution[0] != resolution[1] or resolution[0] < 1
            or int(resolution[0]) != resolution[0]):
        raise ValueError('Native observation requires the recorded square image resolution')
    metadata = frame_output(root, files, {**frame, 'view_id': view}, {'camera': camera, 'request_id': job.request_id},
                            {**identity, 'size': int(resolution[0]), 'spp': frame.get('spp', frame.get('rt_subframes'))})['frame']
    metadata.pop('requested_camera')
    return {'batch_id': identity['batch_id'], 'job_id': job.job_id, 'view_id': view, 'frame': metadata,
            'physics_tick': identity['physics_tick'], 'rgb_path': rgb['path'], 'size': rgb['size'],
            'sha256': rgb['sha256'], 'rgb': rgb, 'private_inputs': delivered}
