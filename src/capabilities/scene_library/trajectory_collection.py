"""Run an owned trajectory batch and retain its native job checkpoints."""

from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
import re
import time

from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.receipts import retained_observation_timeout
from capabilities.isaac_sim.grpc.transport import A100Client, RemoteJobFailed, document
from capabilities.isaac_sim.grpc.unified_transport import ObservationWindowExpired
from capabilities.isaac_sim.resource_access import NativeResources
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance
from capabilities.scene_library.trajectory_geometry import native_geometry
from capabilities.scene_library.registered_episode_receipts import authored_camera_id, registered_native_episodes
from capabilities.scene_library.registered_trajectory import (
    _owned_job, _register_episode, _registration, _requests, _validate,
)
from capabilities.scene_library.sensor_publication import validate_public_request
from capabilities.scene_library.trajectory_events import event_measurement, event_needs_capture, validate_event
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, _vector
from service_access.access_scope import current_access
from service_access.configuration import isaac_config
from storage.confined_files import read_bytes
from storage.execution_lock import RunBusyError
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs
from storage.operation_outputs import persistent_outputs


def _plan(value, *, validate_only=False):
    fields = {'task_id', 'revision', 'import_job_id', 'tracks', 'samples', 'capture', 'physics', 'clearance'}
    allowed_fields = (fields, fields - {'import_job_id'}) if validate_only else (fields,)
    if (not isinstance(value, dict)
            or set(value) - {'event', 'public_sensors', 'sensor_mount_contract'} not in allowed_fields):
        raise ValueError('Provide task_id, revision, tracks, samples, capture, physics and audited clearance geometry. '
                         'A production route also requires the original native import job ID.')
    if 'import_job_id' in value and (not isinstance(value['import_job_id'], str)
                                     or not re.fullmatch('[0-9a-f]{32}', value['import_job_id'])):
        raise ValueError('Provide an original native import job ID')
    tracks, samples = value['tracks'], value['samples']
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= 32:
        raise ValueError('A batch requires one to 32 camera tracks')
    for track in tracks:
        if (not isinstance(track, dict) or set(track) not in ({'camera_path'}, {'body_path'}, {'camera_path', 'body_path'})
                or any(not isinstance(path, str) or not path.startswith('/World/') for path in track.values())):
            raise ValueError('Each track requires camera_path or a measured native body_path')
    cameras = [track['camera_path'] for track in tracks if 'camera_path' in track]
    bodies = [track['body_path'] for track in tracks if 'body_path' in track]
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
        raise ValueError('Each track needs a camera when requesting rendered keyframes')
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
            validate_public_request(public, mount_contract=value.get('sensor_mount_contract'), **track)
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
    if not isinstance(contract, dict) or not isinstance(contract.get('parked_paths'), list):
        raise ValueError('Provide the clearance geometry and parked path list')
    parked = contract['parked_paths']
    if any(not isinstance(row, dict) or not isinstance(row.get('path'), str) for row in parked):
        raise ValueError('Parked bodies require exact native prim paths')
    inherited = set(cameras + bodies).union(row['path'] for row in parked) - first_paths
    if validate_only and not inherited and not value.get('sensor_mount_contract'):
        audit_trajectory_clearance(value)
    return cameras, sorted(set(bodies))


def _frozen_native_clearance(scene, plan, import_root):
    """Read the complete accepted native object inventory before a world can be edited."""
    root = Path(scene['source_directory'])
    program = json.loads(safe_path(root, 'program.json', must_exist=True).read_bytes())
    evidence = json.loads(safe_path(root, 'capture/evidence.json', must_exist=True).read_bytes())
    moving = {track['body_path'] for track in plan['tracks'] if 'body_path' in track}
    if event := plan.get('event'):
        moving.add(event['subject_path'])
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
    return {'authority': 'accepted-native-world-bounds',
            **audit_trajectory_clearance(plan, native_obstacles=inventory, initial_poses=initial, body_geometry=geometry)}


def collect_trajectories(store, config, value, key):
    access = current_access()
    if access is None:
        raise PermissionError('Trajectory collection requires a verified original conversation')
    if isinstance(value, dict) and set(value) == {'plan_path', 'validate_only'} and value['validate_only'] is True:
        plan = json.loads(read_bytes(access.root_path, value['plan_path'], limit=2 * 1024 * 1024))
        cameras, bodies = _plan(plan, validate_only=True)
        return {'action': 'collect_trajectories', 'state': 'NATIVE_CLEARANCE_PENDING',
                'preflight_only': True, 'clearance_authority': 'authored_plan_only',
                'samples_total': len(plan['samples']), 'tracks': len(plan['tracks']), 'tracked_bodies': len(bodies)}
    if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}', key):
        raise ValueError('Provide a stable request_id for this trajectory plan')
    background = isinstance(value, dict) and set(value) == {'plan_path', 'background'} and value['background'] is True
    if background:
        value = {'plan_path': value['plan_path']}
    retry_capture = value == {'retry_failed_capture': True}
    if retry_capture:
        value = None
    workspace = Path(access.root_path).resolve()
    session = access.scope.session_id
    namespace = str(workspace) + '\0' + session
    root = workspace / '.benchforge' / 'trajectory-collection'
    client = A100Client(config)
    try:
        key, value = _compatible_request(root, workspace, value, key, namespace, client.endpoint)
        destination = _checkpoint_directory(root, namespace, key)
        with ExitStack() as resources_open:
            try:
                directory = resources_open.enter_context(persistent_outputs(destination, config))
            except RunBusyError as error:
                # Another caller owns the private checkpoint. Read its last atomic write.
                try:
                    ledger = json.loads(read_bytes(error.directory, 'checkpoint.json', limit=8 * 1024 * 1024))
                except FileNotFoundError:
                    return _progress(key, {'samples': [], 'episodes': []}, None, 'RUNNING', checkpoint_busy=True)
                plan = _resume_plan(workspace, value, ledger, key, client.endpoint)
                return _progress(key, ledger, len(plan['samples']), 'RUNNING', checkpoint_busy=True)
            checkpoint = directory / 'checkpoint.json'
            ledger = json.loads(checkpoint.read_bytes()) if checkpoint.is_file() else None
            value = _resume_plan(workspace, value, ledger, key, client.endpoint)
            if ledger and len(ledger['episodes']) == len(value['tracks']):
                # A completed request is a receipt lookup even after the native world closes.
                episodes = ledger['episodes']
                if any('frames' not in row or any('native_camera' not in frame for frame in row['frames']) for row in episodes):
                    source = {field: value[field] for field in ('task_id', 'revision')}
                    scene, = accepted_scenes(store, [source])['scenes']
                    by_id = {row['id']: row for row in registered_native_episodes(
                        scene, [row['id'] for row in episodes])}
                    ledger['episodes'] = [
                        {**row, **_episode_receipt(by_id[row['id']])} for row in episodes
                    ]
                    write_json(checkpoint, ledger)
                return _progress(key, ledger, len(value['samples']), 'SUCCEEDED')
            # _resume_plan already matched the exact checkpointed plan and endpoint.
            # Persist this audit once so polling or resuming a long batch doesn't repeat it.
            validated = ledger.get('validated_tracks') if ledger else None
            if validated is None:
                cameras, bodies = _plan(value)
                validated = {'cameras': cameras, 'bodies': bodies}
                if ledger is not None:
                    ledger['validated_tracks'] = validated
                    write_json(checkpoint, ledger)
            else:
                cameras, bodies = validated['cameras'], validated['bodies']
            owners, resources = NativeJobs(workspace), NativeResources(client.endpoint)
            if ledger is None:
                source = {field: value[field] for field in ('task_id', 'revision')}
                scene, = accepted_scenes(store, [source])['scenes']
                attempt, _, identity = _source(store, source['task_id'], source['revision'], client.endpoint)
                if identity['capture_token'] != scene['capture_token']:
                    raise ValueError('Accepted scene and native source revision disagree')
                imported_id = value['import_job_id']
                request_id = owners.require(client.endpoint, imported_id, session)
                requests = _requests(config, store, owners, client.endpoint, {request_id})
                imported, arguments = _owned_job(imported_id, 'asset.import', client, owners, requests)
                imported_world = document(imported)['result']
                resources.observe(document(imported))
                native_session = imported_world['session_id']
                prim_root = imported_world['path'] + '/'
                paths = [*bodies, *cameras, *(change['path'] for row in value['samples'] for change in row)]
                if any(not path.startswith(prim_root) for path in paths):
                    raise ValueError('Track and edit paths must be inside the imported accepted scene')
                verify_import(client, resources, attempt, identity, arguments, set(),
                              isaac_config(config).get('trajectory_asset_roots', {}))
                clearance = _frozen_native_clearance(scene, value, prim_root)
                ledger = {'native_clearance': clearance, 'plan': {'plan': value, 'endpoint': client.endpoint,
                                   'capture_token': identity['capture_token']},
                          'native_session': native_session, 'validated_tracks': validated,
                          'samples': [], 'episodes': []}
                write_json(checkpoint, ledger)
            resources.require('session', ledger['native_session'])
            return _advance(store, config, value, key, workspace, owners, resources, client,
                            ledger['native_session'], cameras, bodies, checkpoint, ledger,
                            retry_capture=retry_capture, submit_only=background)
    finally:
        client.close()


def _checkpoint_directory(root, namespace, key):
    token = hashlib.sha256((namespace + '\0' + key).encode()).hexdigest()
    return root / token


def _compatible_request(root, workspace, value, key, namespace, endpoint):
    """Use the already-owned checkpoint for the same exact imported world and plan."""
    if not value:
        return key, value
    plan = _resume_plan(workspace, value, None, key, endpoint)
    imported = plan.get('import_job_id') if isinstance(plan, dict) else None
    if not isinstance(imported, str) or not re.fullmatch('[0-9a-f]{32}', imported):
        return key, plan
    binding = root / 'worlds' / (imported + '.json')
    if not binding.is_file():
        return key, plan
    owner = json.loads(binding.read_bytes())['key']
    if owner == key:
        return key, plan
    checkpoint = _checkpoint_directory(root, namespace, owner) / 'checkpoint.json'
    if not checkpoint.is_file():
        # The ownership binding is workspace-wide. Another conversation's
        # checkpoint is outside the namespace and cannot be subscribed to.
        return key, plan
    saved = json.loads(checkpoint.read_bytes())['plan']
    if saved['plan'] == plan and saved['endpoint'] == endpoint:
        return owner, plan
    return key, plan


def _resume_plan(workspace, value, ledger, key, endpoint):
    if value is None or value == {}:
        if not ledger:
            raise ValueError(f'No trajectory checkpoint for request_id={key!r}; submit request.plan_path first')
        value = ledger['plan']['plan']
    elif isinstance(value, dict) and set(value) == {'plan_path'}:
        value = json.loads(read_bytes(workspace, value['plan_path'], limit=2 * 1024 * 1024))
    if ledger and (ledger['plan']['plan'] != value or ledger['plan']['endpoint'] != endpoint):
        raise ValueError('Trajectory plan or endpoint changed; use a new request_id and a fresh import')
    return value


def _episode_receipt(episode):
    return {'id': episode['id'], 'samples': episode['samples'], 'receipt_path': episode['path'],
            **({'event': episode['event']} if 'event' in episode else {}),
            **({'public_sensors': [{key: item[key] for key in ('sensor', 'manifest', 'assets')}
                                    for item in episode['public_sensors']]} if 'public_sensors' in episode else {}),
            'frames': [{**{key: frame[key] for key in ('batch_id', 'job_id', 'view_id', 'physics_tick', 'rgb_path')},
                        'native_camera': frame['frame']['native_camera'],
                        'scene_view_id': authored_camera_id(frame['frame']['native_camera'])}
                       for frame in episode['frames']]}


def _advance(store, config, value, key, workspace, owners, resources, client,
             native_session, cameras, bodies, checkpoint, ledger, *, retry_capture=False, submit_only=False):
    session = current_access().scope.session_id
    namespace = str(workspace) + '\0' + session
    deadline = time.monotonic() + 45
    sample_count = len(value['samples'])
    source = {field: value[field] for field in ('task_id', 'revision', 'import_job_id')}
    # Bind a native world to one plan so two trajectory batches cannot mutate it.
    binding = safe_path(checkpoint.parent.parent, 'worlds/' + value['import_job_id'] + '.json')
    with file_lock(binding.with_suffix('.lock')):
        if binding.is_file():
            bound_key = json.loads(binding.read_bytes())['key']
            if bound_key != key:
                raise ValueError(f'This imported world belongs to request_id={bound_key!r}. '
                                 'Resume its checkpoint with that ID; a different sampling plan needs its own import.')
        else:
            write_json(binding, {'key': key})
        if submit_only:
            return _progress(key, ledger, sample_count, 'RUNNING')
        event = value.get('event')
        indices = value['capture'].get('indices', () if event else range(sample_count))
        capture_args = {**{name: val for name, val in value['capture'].items() if name != 'indices'},
                        'cameras': cameras, 'annotations': True}
        if value.get('sensor_mount_contract'):
            capture_args['sensor_carriers'] = {
                track['camera_path']: track['body_path'] for track in value['tracks']
            }
        while len(ledger['samples']) < sample_count and time.monotonic() < deadline:
            index = len(ledger['samples'])
            changes = value['samples'][index]
            arguments = {
                'physics_step': {**value['physics'], **({'imu': True, 'sensor_bodies': bodies} if bodies else {})},
                'state_observation': {'contacts': value['physics'].get('contacts', False),
                                      **({'bodies': bodies, 'imu': True} if bodies else {})},
            }
            if changes:
                arguments['camera_edit'] = {'changes': [{'op': 'transform', **row} for row in changes]}
            if index in indices:
                arguments['sensor_capture'] = capture_args
            checkpoints = ledger.setdefault('pending', {})
            capture_attempts = ledger.setdefault('capture_retries', {})
            capture_key = str(index)
            capture = checkpoints.get('sensor_capture')
            if retry_capture and capture and capture['state']=='FAILED' and capture_key not in capture_attempts:
                failure = document(client.get(capture['job_id'])).get('failure') or {}
                if _packaged_dome_failure(failure):
                    capture_attempts[capture_key] = capture['job_id']
                    del checkpoints['sensor_capture']
                    write_json(checkpoint, ledger)
            jobs = {role: row['job_id'] for role, row in checkpoints.items() if row['state'] == 'SUCCEEDED'}
            event_sample = None
            for role in ('camera_edit', 'physics_step', 'sensor_capture', 'state_observation'):
                if role == 'sensor_capture' and event:
                    measured = document(client.get(jobs['physics_step']))['result']
                    tick = measured.get('physics_tick')
                    if (measured.get('session_id') != native_session or measured.get('dt') != value['physics']['dt']
                            or measured.get('steps') != 1 or not _vector([tick], 1) or int(tick) != tick):
                        raise ValueError('Native event step returned an inconsistent clock or session')
                    event_sample = {'tick': int(tick), 'value': event_measurement(event, measured)}
                    if event_needs_capture(event, [*ledger.get('event_timeline', []), event_sample]):
                        arguments['sensor_capture'] = capture_args
                name = ROLES[role]
                if role in jobs or role not in arguments:
                    continue
                if time.monotonic() >= deadline:
                    break
                payload = {'extension': {'operation': name, 'arguments': {
                    'session_id': native_session, **arguments[role]}}}
                resources.check(payload)
                attempt = ':retry:1' if role=='sensor_capture' and capture_key in capture_attempts else ''
                identity = hashlib.sha256((session + '\0' + key + '\0' + str(index) + ':' + role + attempt).encode()).hexdigest()
                destination = workspace / '.benchforge' / 'isaac_sim' / identity
                with persistent_outputs(destination, config, kind='native-requests') as directory:
                    tasks = DurableTasks(client, directory.parent, namespace)
                    job = tasks.submit(identity, payload)
                    # Reconcile ownership before advancing, including a lost reply after submission.
                    owners.remember(client.endpoint, job, session)
                    status = document(job)
                    checkpoints[role] = {'job_id': job.job_id, 'state': status['state']}
                    write_json(checkpoint, ledger)
                    if status['state'] not in ('SUCCEEDED', 'FAILED', 'CANCELLED', 'INTERRUPTED'):
                        try:
                            job = tasks.wait(identity, job, timeout=max(0., deadline - time.monotonic()))
                        except ObservationWindowExpired:
                            break
                        except RemoteJobFailed as failure:
                            status = failure.job
                        else:
                            status = document(job)
                        checkpoints[role]['state'] = status['state']
                        write_json(checkpoint, ledger)
                    if retained_observation_timeout(status):
                        break
                    if status['state'] != 'SUCCEEDED':
                        failure = status.get('failure') or {}
                        recovery = ({'after_renderer_update': {'action': 'collect_trajectories', 'request_id': key,
                                      'request': {'retry_failed_capture': True}}}
                                    if role=='sensor_capture' and capture_key not in capture_attempts
                                    and _packaged_dome_failure(failure) else {})
                        return _progress(key, ledger, sample_count, 'BLOCKED',
                                         failure={'sample': index + 1, 'role': role, **failure}, **recovery)
                    jobs[role] = job.job_id
            if set(jobs) != set(arguments):
                break
            ledger['samples'].append(jobs)
            if event_sample is not None:
                ledger.setdefault('event_timeline', []).append(event_sample)
            ledger.pop('pending', None)
            write_json(checkpoint, ledger)
        if len(ledger['samples']) == sample_count and len(ledger['episodes']) < len(value['tracks']):
            # Tracks from one import share the request index and native job readouts.
            with _registration(store, config, source) as registration:
                for track in value['tracks'][len(ledger['episodes']):]:
                    if time.monotonic() >= deadline:
                        break
                    request = {**source, **track, 'samples': ledger['samples'],
                               **({'event': event} if event else {}),
                               **{key: value[key] for key in ('public_sensors', 'sensor_mount_contract') if key in value}}
                    try:
                        _validate(request)
                        episode = _register_episode(*registration, request)
                    except ValueError as error:
                        return _progress(key, ledger, sample_count, 'BLOCKED', failure={
                            'role': 'episode_registration', 'track': track, 'message': str(error)[:500],
                        })
                    ledger['episodes'].append({**track, **_episode_receipt(episode)})
                    write_json(checkpoint, ledger)
    state = 'SUCCEEDED' if len(ledger['episodes']) == len(value['tracks']) else 'RUNNING'
    return _progress(key, ledger, sample_count, state)


def _packaged_dome_failure(failure):
    return (failure.get('code') == 'FAILED_PRECONDITION'
            and bool(re.search(r"No such file or directory: ['\"][^\r\n]+\.usdz\[[^\]\r\n]+\.hdr\]",
                               str(failure.get('message', '')), re.IGNORECASE)))


def _progress(key, ledger, sample_count, state, **extra):
    return {'action': 'collect_trajectories', 'request_id': key, 'state': state,
            'samples_completed': len(ledger['samples']), 'samples_total': sample_count,
            'pending': ledger.get('pending', {}), 'episodes': ledger['episodes'],
            'episodes_completed': len(ledger['episodes']),
            **({'resume': {'action': 'collect_trajectories', 'request_id': key}} if state == 'RUNNING' else {}),
            **extra}
