"""Reconstruct temporal state and camera observations from native jobs and their private requests."""
import math
from pathlib import Path
import re

from capabilities.isaac_sim.grpc.unified_transport import document
from capabilities.isaac_sim.retained_delivery import _projection
from capabilities.isaac_sim.retained_view_output import frame_output


ROLES = {'camera_edit': 'scene.edit', 'physics_step': 'physics.step',
         'state_observation': 'world.observe', 'sensor_capture': 'scene.capture'}


def _finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def _vector(value, size):
    return isinstance(value, list) and len(value) == size and all(_finite(n) for n in value)


def sample_evidence(jobs, session, import_path, previous):
    edit, step, observation, capture = [jobs[key] for key in ROLES]
    times = [job[0].created_at_unix for job in (edit, step, observation, capture)]
    if (not all(_finite(t) for t in times) or not previous['created'] < times[0] <= times[1]
            or times[1] > min(times[2:])):
        raise ValueError('Native camera edit and physics step must precede the measured state and capture')
    native = [document(job[0])['result'] for job in (edit, step, observation, capture)]
    for (_, args), value in zip((edit, step, observation, capture), native):
        if args.get('session_id') != session or value.get('session_id') != session:
            raise ValueError('Native trajectory jobs must refer to the same imported session')
    edit_result, stepped, observed, captured = native
    tick, dt, steps = stepped.get('physics_tick'), stepped.get('dt'), stepped.get('steps')
    if (not _finite(tick) or int(tick) != tick or not _finite(dt) or dt <= 0
            or not _finite(steps) or steps <= 0 or int(steps) != steps
            or tick <= previous['tick'] or (previous['dt'] is not None and tick - previous['tick'] != steps)
            or observed.get('physics_tick') != tick or captured.get('physics_tick') != tick
            or observed.get('dt') != dt or previous['dt'] not in (None, dt)):
        raise ValueError('Step, observation and capture must share one strictly advancing native physics clock')
    if step[1].get('steps') != steps or step[1].get('dt', dt) != dt:
        raise ValueError('Native physics clock disagrees with its submitted step')
    bodies = observed.get('bodies')
    if not isinstance(bodies, list) or not bodies or stepped.get('bodies') != bodies:
        raise ValueError('Native step and observer must report the same rigid body state')
    for body in bodies:
        if (not isinstance(body, dict) or not str(body.get('prim_path', '')).startswith(import_path + '/')
                or not all(_vector(body.get(key), size) for key, size in (
                    ('position_world_m', 3), ('orientation_xyzw', 4),
                    ('linear_velocity_world_m_s', 3), ('angular_velocity_world_rad_s', 3)))):
            raise ValueError('Native rigid body pose or velocity is missing')
    frames, changes = captured.get('frames'), edit[1].get('changes')
    if not isinstance(frames, list) or len(frames) != 1 or not isinstance(changes, list) or len(changes) != 1:
        raise ValueError('Each trajectory sample requires exactly one camera transform and one original frame')
    frame, change = frames[0], changes[0]
    camera = frame.get('camera')
    if (not isinstance(camera, str) or not camera.startswith(import_path + '/') or not isinstance(change, dict)
            or set(change) - {'op', 'path', 'translation', 'rotation_deg'} or change.get('op') != 'transform'
            or change.get('path') != camera or not _vector(change.get('translation'), 3)
            or capture[1].get('cameras') != [camera] or edit_result.get('changes_applied') != 1):
        raise ValueError('Trajectory must contain only native camera transforms on the captured camera')
    matrix = frame.get('camera_world')
    if (not isinstance(matrix, list) or len(matrix) != 4 or not all(_vector(row, 4) for row in matrix)
            or not all(math.isclose(matrix[i][3], n, abs_tol=1e-4) for i, n in enumerate(change['translation']))):
        raise ValueError('Native camera readout differs from the applied transform')
    if previous.get('camera') not in (None, camera):
        raise ValueError('An observation trajectory must follow one native camera')
    return {'step': int(tick), 'timestamp_sim': tick * dt, 'dt': dt, 'created': max(times[2:]),
            'camera': camera, 'bodies': bodies, 'frame': frame,
            'jobs': {key: pair[0].job_id for key, pair in jobs.items()}}


def deliver_frame(client, job, frame, root, identity):
    projection = _projection(job, frame)
    expected = client.artifact_checksums(projection, required=False)
    files = client.download(projection, root / job.job_id)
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
