"""Validate trajectory plans and swept clearance against frozen scene geometry."""

import json
import math
from pathlib import Path
import re

from capabilities.scene_library.registered_episode_receipts import authored_camera_id
from capabilities.scene_library.sensor_publication import validate_public_request
from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance, validate_parked_paths
from capabilities.scene_library.trajectory_events import validate_event
from capabilities.scene_library.trajectory_geometry import native_geometry
from capabilities.scene_library.trajectory_samples import _vector
from storage.files import safe_path


def stationary_sensor(plan):
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

    return (plan.get('sensor_mount_contract') == MOUNT_CONTRACT and not any(plan['samples'])
            and not any(key in plan for key in ('navigation', 'event', 'camera_observation_sequence')))


def moving_paths(plan):
    paths = {track['body_path'] for track in plan['tracks'] if 'body_path' in track}
    if event := plan.get('event'):
        paths.add(event['subject_path'])
    return paths


def _plan(value, *, validate_only=False):
    if not isinstance(value, dict):
        raise ValueError('The trajectory plan must be a JSON object')
    required = {'task_id', 'revision', 'tracks', 'samples', 'capture', 'physics', 'clearance'}
    optional = {'import_job_id', 'event', 'public_sensors', 'sensor_mount_contract', 'mount_job_id',
                'navigation', 'camera_observation_sequence', 'template_id'}
    missing = required - value.keys()
    extra = value.keys() - required - optional
    if missing or extra:
        issues = []
        if missing:
            issues.append('missing fields: ' + ', '.join(sorted(missing)))
        if extra:
            issues.append('unsupported fields: ' + ', '.join(sorted(map(str, extra))))
        raise ValueError('Trajectory plan ' + '; '.join(issues) +
                         '. Supply the missing fields and move unrelated metadata outside the plan.')
    # A template label describes author intent. Only the registered episode and
    # the existing template validators can prove that a route meets a contract.
    if 'template_id' in value:
        label = value['template_id']
        if not isinstance(label, str) or not label.strip() or label != label.strip():
            raise ValueError('Use a nonempty template_id or omit the optional label')
        navigation = value.get('navigation')
        if isinstance(navigation, dict) and navigation.get('template_id', label) != label:
            raise ValueError('The trajectory template_id conflicts with navigation.template_id')
    if not validate_only and 'import_job_id' not in value:
        raise ValueError('This draft needs an authorized import_job_id. Use benchforge.prepare_trajectory_batch '
                         'with request.routes=[{request_id, plan_path}] for a new world, or pass the '
                         'existing import_job_id with plan_path to collect_trajectories.')
    if 'import_job_id' in value and (not isinstance(value['import_job_id'], str)
                                     or not re.fullmatch('[0-9a-f]{32}', value['import_job_id'])):
        raise ValueError('Provide an original native import job ID')
    if 'mount_job_id' in value and (not value.get('sensor_mount_contract')
            or not isinstance(value['mount_job_id'], str)
            or not re.fullmatch('[0-9a-f]{32}', value['mount_job_id'])):
        raise ValueError('Provide the original completed native sensor-mount job ID')
    tracks, samples = value['tracks'], value['samples']
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= 32:
        raise ValueError('A batch requires one to 32 camera tracks')
    for track in tracks:
        if not isinstance(track, dict) or set(track) - {'reference_body_paths'} not in (
                {'camera_path'}, {'body_path'}, {'camera_path', 'body_path'}):
            raise ValueError('Each track requires camera_path or a measured native body_path')
        paths = [path for key, path in track.items() if key != 'reference_body_paths']
        references = track.get('reference_body_paths', [])
        if 'reference_body_paths' in track and 'body_path' not in track:
            raise ValueError('reference_body_paths requires a tracked body_path. For camera-only motion declare '
                             'stationary movable objects in clearance.parked_paths with path and radius_m.')
        if (not isinstance(references, list) or ('reference_body_paths' in track and not 1 <= len(references) <= 32)
                or any(not isinstance(path, str) or not path.startswith('/World/') for path in [*paths, *references])
                or len(set(paths + references)) != len(paths) + len(references)):
            raise ValueError('Track paths and explicit reference bodies must be distinct absolute native prim paths')
    cameras = [track['camera_path'] for track in tracks if 'camera_path' in track]
    bodies = [track['body_path'] for track in tracks if 'body_path' in track]
    bodies.extend(path for track in tracks for path in track.get('reference_body_paths', []))
    if len(set(cameras)) != len(cameras) or set(cameras).intersection(bodies):
        raise ValueError('Track cameras must be distinct and separate from rigid bodies')
    if not isinstance(samples, list) or not 2 <= len(samples) <= 64:
        raise ValueError('A trajectory batch requires two to 64 ordered samples')
    for changes in samples:
        if not isinstance(changes, list) or not len(changes) <= 256:
            raise ValueError('Each sample requires a list of at most 256 transforms')
        for change in changes:
            if (not isinstance(change, dict) or set(change) - {'path', 'translation', 'rotation_deg'}
                    or not isinstance(change.get('path'), str) or not _vector(change.get('translation'), 3)
                    or ('rotation_deg' in change and not _vector(change['rotation_deg'], 3))):
                raise ValueError('Each transform requires a prim path and finite translation and optional rotation')
        paths = [change['path'] for change in changes]
        if len(set(paths)) != len(paths):
            raise ValueError('Each sample must use unique transform paths')
    capture, physics = value['capture'], value['physics']
    if (not isinstance(capture, dict) or not {'size', 'spp', 'render_mode'} <= set(capture)
            or set(capture) - {'size', 'spp', 'render_mode', 'indices'}
            or any(type(capture[key]) is not int or not 1 <= capture[key] < 2**32 for key in ('size', 'spp'))
            or capture['render_mode'] not in ('hybrid', 'path_trace')):
        raise ValueError('Provide uint32 capture size and spp of at least one, and explicit render_mode')
    event = validate_event(value['event']) if 'event' in value else None
    indices = capture.get('indices', [] if event else list(range(len(samples))))
    if (not isinstance(indices, list) or any(type(index) is not int or not 0 <= index < len(samples) for index in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError('Capture indices must be distinct zero-based sample indices')
    if (indices or (event and event['observations'])) and len(cameras) != len(tracks):
        raise ValueError('Each track needs a camera when requesting rendered keyframes. Use one track '
                         'per distinct camera, pair a carrier on that same track, and declare stationary '
                         'bodies in clearance.parked_paths. For body-only measurements use capture.indices=[].')
    if not indices and not bodies:
        raise ValueError('A sensor-only collection requires a tracked rigid body for native measurements')
    if (not isinstance(physics, dict) or set(physics) - {'steps', 'dt', 'contacts', 'sensor_history'}
            or type(physics.get('steps')) is not int or not 1 <= physics['steps'] <= 1200
            or not _vector([physics.get('dt')], 1) or not .0001 <= physics['dt'] <= .02
            or type(physics.get('contacts', False)) is not bool):
        raise ValueError('Provide native physics steps, dt and optional contacts')
    if 'sensor_history' in physics:
        history = physics['sensor_history']
        if (not isinstance(history, dict) or not history or not bodies or any(
                channel not in ('imu', 'contacts') or (channel == 'contacts' and not physics.get('contacts'))
                or type(interval) is not int or not 1 <= interval <= physics['steps']
                for channel, interval in history.items())):
            raise ValueError('Set native sensor history intervals for enabled sensors on tracked rigid bodies')
    if 'sensor_mount_contract' in value:
        if 'public_sensors' not in value:
            raise ValueError('A sensor mount contract requires public sensors')
        if any(change['path'] in cameras for sample in samples for change in sample):
            raise ValueError('Move the embodied carrier and preserve the camera mount during capture')
    if 'public_sensors' in value:
        public = value['public_sensors']
        for track in tracks:
            sensor_track = {key: path for key, path in track.items() if key != 'reference_body_paths'}
            validate_public_request(public, mount_contract=value.get('sensor_mount_contract'), **sensor_track)
        if 'contact' in public and not physics.get('contacts'):
            raise ValueError('Public contact evidence requires native contact reporting')
        if ('rgbd_point_cloud' in public or value.get('sensor_mount_contract')) and not indices and not (event and event['observations']):
            raise ValueError('Public RGB-D and embodied sensor evidence require native captured keyframes')
    if event:
        subject = event['subject_path']
        if physics['steps'] != 1:
            raise ValueError('Native event collection must measure every physics tick')
        if event['kind'] in {'contact', 'contact_impulse'} and not physics.get('contacts'):
            raise ValueError('Contact event collection requires native contact reporting')
        bodies.append(subject)
        if any(change['path'] == subject for changes in samples[1:] for change in changes):
            raise ValueError('Only the initial sample may edit the native event subject transform')
        before, after = event['window']['before_ticks'], event['window']['after_ticks']
        if before + max(after, event['minimum_duration_ticks'] - 1) >= len(samples):
            raise ValueError('Native event collection has too few samples for the requested window')
    # A structural preview can audit authored poses immediately. Fixed prims
    # are initialized from the accepted native scene during production.
    first_paths = {row['path'] for row in samples[0]}
    contract = value['clearance']
    if not isinstance(contract, dict):
        raise ValueError('Provide the clearance geometry and parked path list')
    parked = validate_parked_paths(contract.get('parked_paths'))
    moved_bodies = [track['body_path'] for track in tracks if 'body_path' in track]
    if event:
        moved_bodies.append(event['subject_path'])
    inherited = set(cameras + moved_bodies).union(parked) - first_paths
    if 'camera_observation_sequence' in value:
        from capabilities.scene_library.camera_observation_sequence import validate_plan

        validate_plan(value, cameras)
    elif 'navigation' in value:
        from capabilities.scene_library.navigation_collection import validate_plan_shape

        validate_plan_shape(value)
    elif validate_only and not inherited and not value.get('sensor_mount_contract'):
        audit_trajectory_clearance(value)
    return cameras, sorted(set(bodies))


def _frozen_native_clearance(scene, plan, import_root, *, mount_offsets=None, snapshot=None):
    """Read the complete accepted native object inventory before a world can be edited."""
    if snapshot is None:
        root = Path(scene['source_directory'])
        program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
        evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
    else:
        program, evidence = snapshot
    if stationary_sensor(plan):
        # A mounted sensor can sample an accepted, unedited physical world.
        # There is no authored path to audit; native sampling and registration
        # still validate the actual measured bodies, mounted frames and ticks.
        for track in plan['tracks']:
            path = track['body_path']
            matches = [obj for obj in program['objects']
                       if path.startswith(import_root) and path.endswith('/Objects/' + obj['id'])]
            if (len(matches) != 1 or not matches[0].get('dynamic')
                    or matches[0]['id'] not in evidence['entities']):
                raise ValueError('Stationary sensor carrier requires accepted movable native body geometry: ' + path)
        return {'authority': 'accepted-native-unedited-sensor-observations',
                'samples': len(plan['samples']), 'tracks': len(plan['tracks']),
                'physical_route_certified': False}
    moving = moving_paths(plan)
    cameras = {track['camera_path'] for track in plan['tracks'] if 'camera_path' in track}
    parked = {row['path'] for row in plan['clearance']['parked_paths']}
    inventory, initial, geometry = [], {}, {}
    measured_moving = set()
    captured_frames = {row.get('frame_id'): row for row in evidence.get('frames', [])}
    for camera in cameras:
        camera_id = authored_camera_id(camera)
        matrix = (captured_frames.get(camera_id, {}).get('camera') or {}).get('T_world_camera_usd')
        if (isinstance(matrix, list) and len(matrix) == 4 and all(_vector(row, 4) for row in matrix)
                and matrix[3][3] == 1.):
            initial[camera] = matrix[3][:3]
    allowed_edits = moving | cameras | parked
    if any(change['path'] not in allowed_edits for sample in plan['samples'] for change in sample):
        raise ValueError('Trajectory edits may target only audited tracked or parked prims')
    for obj in program['objects']:
        identity = obj['id']
        row = evidence['entities'].get(identity, {})
        bounds = row.get('world_aabb', {})
        low, high = bounds.get('min'), bounds.get('max')
        if not _vector(low, 3) or not _vector(high, 3) or any(a >= b for a, b in zip(low, high)):
            raise ValueError('Frozen native clearance bounds are missing for ' + identity)
        # Production exports preserve /World/Scene below the import parent.
        # Accept both forms returned by the importers, using the exact object ID.
        matches = {path for path in moving | parked
                   if path.startswith(import_root) and path.endswith('/Objects/' + identity)}
        if len(matches) > 1:
            raise ValueError('Ambiguous frozen object path in trajectory: ' + identity)
        if matches:
            path, = matches
            transform = row.get('world_transform') or []
            if len(transform) == 4 and all(_vector(axis, 4) for axis in transform):
                initial[path] = (transform[3][:3]
                                 if row.get('world_transform_convention', '').startswith('USD row-vector')
                                 else [axis[3] for axis in transform[:3]])
            center = row.get('current_center') or [(a + b) / 2 for a, b in zip(low, high)]
            if not _vector(initial.get(path), 3):
                raise ValueError('Native route geometry needs a frozen object transform: ' + path)
            geometry[path] = {'half_height': (high[2] - low[2]) / 2,
                              'center_offset_z': center[2] - initial[path][2],
                              'support': obj.get('support'), 'object_id': identity}
            oriented = row.get('world_obb')
            box = oriented if isinstance(oriented, dict) else {
                'center': center, 'half_extents': [(b-a)/2 for a, b in zip(low, high)]}
            row_vectors = row.get('world_transform_convention', '').startswith('USD row-vector')
            linear = [axis[:3] for axis in transform[:3]]
            basis = linear if row_vectors else list(zip(*linear))
            if any(math.sqrt(sum(n*n for n in axis)) < 1e-12 for axis in basis):
                raise ValueError('Native route geometry has a degenerate object transform: ' + path)
            axes = [[component / math.sqrt(sum(n*n for n in axis)) for component in axis] for axis in basis]
            rotation = list(zip(*axes))
            geometry[path]['oriented'] = native_geometry(box, initial[path], rotation)
            if path in moving:
                measured_moving.add(path)
                horizontal_radius = math.hypot(high[0] - low[0], high[1] - low[1]) / 2
                if plan['clearance']['body_radius_m'] < horizontal_radius:
                    raise ValueError('Route body radius understates the measured horizontal sweep: ' + path)
            if path in parked:
                size = math.hypot(high[0] - low[0], high[1] - low[1])
                radius = next(item['radius_m'] for item in plan['clearance']['parked_paths'] if item['path'] == path)
                if radius < size / 2:
                    raise ValueError('Parked body radius understates the measured bounds: ' + path)
            continue
        if obj.get('dynamic'):
            raise ValueError('Declare each potentially moving native body as tracked or parked: ' + identity)
        oriented = row.get('world_obb')
        if oriented is None:
            obstacle = {'center': [(a + b) / 2 for a, b in zip(low, high)],
                        'half_extents': [(b - a) / 2 for a, b in zip(low, high)]}
        else:
            axes = oriented.get('axes') if isinstance(oriented, dict) else None
            if (not isinstance(axes, list) or len(axes) != 3 or not all(_vector(axis, 3) for axis in axes)
                    or any(abs(sum(x * y for x, y in zip(left, right)) - (i == j)) > 1e-6
                           for i, left in enumerate(axes) for j, right in enumerate(axes))
                    or not _vector(oriented.get('center'), 3)
                    or not _vector(oriented.get('half_extents'), 3)
                    or any(value < 0 for value in oriented['half_extents'])):
                raise ValueError('Frozen oriented native clearance bounds are invalid for ' + identity)
            obstacle = {key: oriented[key] for key in ('center', 'half_extents', 'axes')}
        inventory.append({'id': identity, **obstacle})
    if moving - measured_moving:
        raise ValueError('Tracked body paths need matching frozen native object bounds')
    if parked - initial.keys():
        raise ValueError('Parked paths need matching frozen native object bounds')
    if not inventory:
        raise ValueError('Frozen native clearance obstacle inventory is empty')
    if mount_offsets is not None:
        # The accepted scene's original cameras have been reparented. Use
        # the local mounting transform confirmed by the native edit receipt,
        # and propagate it through each frozen carrier's swept motion.
        for track in plan['tracks']:
            camera, body = track['camera_path'], track['body_path']
            rotation = geometry[body]['oriented']['initial_rotation']
            offset = mount_offsets[camera]
            initial[camera] = [position + sum(axis[i] * offset[i] for i in range(3))
                               for position, axis in zip(initial[body], rotation)]
    return {'authority': 'accepted-native-world-bounds',
            **audit_trajectory_clearance(plan, native_obstacles=inventory, initial_poses=initial, body_geometry=geometry)}
