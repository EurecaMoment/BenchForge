"""Register a measured camera trajectory from native jobs and service-owned scene evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time

from google.protobuf.json_format import ParseDict
from capabilities.isaac_sim.grpc.native_pb2 import Job, SUCCEEDED

import grpc
from sqlalchemy import select

from capabilities.isaac_sim.grpc.receipts import job_summary, refresh_receipt, request_id
from capabilities.isaac_sim.grpc.transport import A100Client, document
from capabilities.isaac_sim.grpc import simulation_pb2
from capabilities.isaac_sim.resource_access import NativeResources
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.registered_episode_receipts import episode_owner, receipt_path, registered_native_episodes
from capabilities.scene_library.sensor_publication import publish_sensors, validate_public_request
from capabilities.scene_library.trajectory_events import (
    event_measurement, event_observations, require_window, validate_event,
)
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, _vector, deliver_frame, sample_evidence
from service_access.access_scope import current_access
from service_access.configuration import isaac_config
from database.schema import native_jobs
from storage.confined_files import read_bytes
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs


def _registration_request(value):
    """Resolve a single camera and distinguish inherited poses from new edit jobs."""
    if not isinstance(value, dict) or not isinstance(value.get('samples'), list):
        return value
    rows = value['samples']
    if not 2 <= len(rows) <= 64 or not all(isinstance(row, dict) for row in rows):
        return value
    paths = [row['camera_path'] for row in [value, *rows] if 'camera_path' in row]
    if not paths:
        return value
    if any(path != paths[0] for path in paths):
        raise ValueError('All samples must refer to the same camera_path as the trajectory')
    samples = []
    previous_edit = None
    for sample in rows:
        row = dict(sample)
        row.pop('camera_path', None)
        if ('camera_observation_sequence' not in value and previous_edit
                and row.get('camera_edit') == previous_edit
                and not {'body_edit', 'lifecycle_edit'}.intersection(row)):
            del row['camera_edit']
        previous_edit = sample.get('camera_edit')
        samples.append(row)
    return {**value, 'camera_path': paths[0], 'samples': samples}


def _validate(value):
    required = {'task_id', 'revision', 'import_job_id', 'samples'}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - {'camera_path', 'body_path', 'event', 'public_sensors', 'sensor_mount_contract', 'mount_job_id', 'reference_body_paths', 'camera_observation_sequence'}:
        raise ValueError('Provide task_id, revision, import_job_id and ordered native sample job IDs; '
                         'select a batched camera with camera_path and add body_path for a measured rigid body')
    for field in ('camera_path', 'body_path'):
        if field in value and (not isinstance(value[field], str) or not value[field].startswith('/')):
            raise ValueError('Expected an absolute native prim path for ' + field)
    if 'reference_body_paths' in value:
        references = value['reference_body_paths']
        if (not value.get('body_path') or not isinstance(references, list) or not 1 <= len(references) <= 32
                or any(not isinstance(path, str) or not path.startswith('/')
                       or path in (value.get('body_path'), value.get('camera_path')) for path in references)
                or len(references) != len(set(references))):
            raise ValueError('Provide distinct absolute native reference body paths alongside the measured body')
    samples = value['samples']
    required_roles = {'physics_step', 'state_observation'}
    allowed_roles = set(ROLES) | {'body_edit', 'lifecycle_edit'}
    if not isinstance(samples, list) or not 2 <= len(samples) <= 64:
        raise ValueError('Provide 2..64 ordered native steps and observations with any edits and keyframe jobs')
    for index, row in enumerate(samples):
        if not isinstance(row, dict) or not required_roles <= set(row):
            raise ValueError(f'Sample {index} requires physics_step and state_observation job IDs')
        if extra := set(row) - allowed_roles:
            raise ValueError(f'Sample {index} contains unknown job roles: {sorted(extra)}')
    if 'camera_path' not in value and any('sensor_capture' in row and 'camera_edit' not in row for row in samples):
        raise ValueError('Specify camera_path to capture a fixed or inherited camera')
    if 'camera_observation_sequence' in value:
        from capabilities.scene_library.camera_observation_sequence import camera_index

        if value['camera_observation_sequence'] is not True or set(value) & {'event', 'public_sensors', 'sensor_mount_contract'}:
            raise ValueError('Independent camera observations exclude event or sensor registration')
        camera_index(value.get('camera_path'))
        if any(set(row) != {'camera_edit', 'physics_step', 'state_observation', 'sensor_capture'} for row in samples):
            raise ValueError('Independent camera observations require one native edit, step, observe and capture per tick')
    if 'event' in value:
        event = validate_event(value['event'])
        if event['observations'] and 'camera_path' not in value:
            raise ValueError('Native event registration needs its measured subject and requested capture camera')
    if 'sensor_mount_contract' in value and 'public_sensors' not in value:
        raise ValueError('A sensor mount contract requires public sensor channels')
    if 'public_sensors' in value:
        validate_public_request(value['public_sensors'], body_path=value.get('body_path'),
                                camera_path=value.get('camera_path'), mount_contract=value.get('sensor_mount_contract'))
    imported = value['import_job_id']
    if not isinstance(imported, str) or not re.fullmatch('[0-9a-f]{32}', imported):
        raise ValueError('Expected distinct native job IDs')
    seen = {imported}
    if 'mount_job_id' in value:
        mount_id = value['mount_job_id']
        if (not value.get('sensor_mount_contract') or not isinstance(mount_id, str)
                or not re.fullmatch('[0-9a-f]{32}', mount_id) or mount_id in seen):
            raise ValueError('Provide a distinct original native sensor mounting job')
        seen.add(mount_id)
    for sample in samples:
        if any(not isinstance(job, str) for job in sample.values()):
            raise ValueError('Expected distinct native job IDs')
        for job in set(sample.values()):
            roles = {role for role, identity in sample.items() if identity == job}
            # One native scene.edit may move the measured body and its camera together.
            shared_transform = roles == {'camera_edit', 'body_edit'} and value.get('body_path') and value.get('camera_path')
            if (not isinstance(job, str) or not re.fullmatch('[0-9a-f]{32}', job) or job in seen
                    or len(roles) > 1 and not shared_transform):
                raise ValueError('Expected distinct native job IDs; a same-sample body/camera transform may share its edit job')
            seen.add(job)


def _requests(config, store, owners, endpoint, selected=None):
    access = current_access()
    workspace = Path(access.root_path).resolve()
    logical = str(workspace / '.benchforge' / 'isaac_sim')
    artifacts = Path(config.get('artifacts') or os.environ.get('BENCHFORGE_ARTIFACTS') or store.root).resolve()
    if artifacts.is_relative_to(workspace):
        raise PermissionError('Frozen requests must live in private service storage')
    root = safe_path(artifacts, '.benchforge-private/workspaces/' + access.scope.workspace_id
                     + '/native-requests/' + hashlib.sha256(logical.encode()).hexdigest())
    query = select(native_jobs.c.request_id).where(native_jobs.c.workspace_id == owners.workspace_id,
                    native_jobs.c.endpoint == endpoint, native_jobs.c.session_id == access.scope.session_id)
    if selected is None:
        with owners.engine.connect() as connection:
            selected = set(connection.execute(query).scalars())
    if not root.is_dir():
        return {}
    # Historical folder keys are one-way identifiers. Match directory *names* to
    # this conversation's indexed jobs before opening a single frozen request.
    namespace = str(workspace) + '\0' + access.scope.session_id
    rows = {}
    for folder in root.iterdir():
        expected = request_id(namespace, folder.name)
        if expected not in selected:
            continue
        file = folder / 'request.json'
        if file.resolve() != file:
            raise ValueError('Invalid private native request path')
        frozen = json.loads(file.read_bytes())
        if frozen['request_id'] != expected:
            raise ValueError('Private request ID differs from its service-issued directory')
        rows[expected] = (folder, frozen)
        if len(rows) == len(selected):
            break
    return rows


def sync_native_jobs(store, config, value):
    """Refresh owned jobs from Isaac and return compact summaries."""
    access = current_access()
    if access is None:
        raise PermissionError('Native job synchronization requires the original conversation scope')
    ids = value.get('job_ids') if isinstance(value, dict) and set(value) == {'job_ids'} else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 256
            or any(not isinstance(job_id, str) or not re.fullmatch('[0-9a-f]{32}', job_id) for job_id in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('Provide 1 to 256 distinct native job IDs in job_ids')
    client = A100Client(config)
    try:
        owners = NativeJobs(access.root_path)
        owned = {job_id: owners.require(client.endpoint, job_id, access.scope.session_id) for job_id in ids}
        requests = _requests(config, store, owners, client.endpoint, set(owned.values()))

        def sync(job_id):
            identity = owned[job_id]
            if identity not in requests:
                return {'job_id': job_id, 'state': 'UNAVAILABLE', 'failure': {
                    'code': 'MISSING_REQUEST', 'message': 'No frozen service-owned request'}}
            folder, frozen = requests[identity]
            receipt = safe_path(folder, 'receipt.json', must_exist=True)
            saved = json.loads(receipt.read_bytes())
            if (frozen['endpoint'] != client.endpoint or saved['job_id'] != job_id
                    or saved['request_id'] != identity):
                raise ValueError('Native receipt identity mismatch: ' + job_id)
            if saved['state'] == 'SUCCEEDED':
                return job_summary(saved)
            try:
                job = client.get(job_id)
            except grpc.RpcError as error:
                return {'job_id': job_id, 'state': 'UNAVAILABLE', 'failure': {
                    'code': error.code().name, 'message': (error.details() or '')[:500]}}
            if frozen['endpoint'] != client.endpoint or job.job_id != job_id or job.request_id != identity:
                raise ValueError('Native receipt identity mismatch: ' + job_id)
            return job_summary(refresh_receipt(receipt, document(job)))

        with ThreadPoolExecutor(max_workers=min(8, len(ids))) as pool:
            jobs = list(pool.map(sync, ids))
        resources = NativeResources(client.endpoint)
        for summary in jobs:
            if summary['state'] == 'SUCCEEDED' and summary['operation'] in (
                    'extension.asset.import', 'extension.scene.export', 'extension.scene.close'):
                folder, _ = requests[owned[summary['job_id']]]
                resources.observe(json.loads((folder / 'receipt.json').read_bytes()))
        return {'action': 'sync_jobs', 'jobs': jobs}
    finally:
        client.close()


def _native_operation(request):
    payload = request['payload']
    if request.get('feature') is True:
        feature = payload.get('feature_id', '')
        return (feature[len('sessions.'):] if feature.startswith('sessions.') else '',
                payload.get('arguments', {}))
    extension = payload.get('extension') or {}
    return extension.get('operation', ''), extension.get('arguments', {})


def _owned_job(job_id, operation, client, owners, requests):
    request_id = owners.require(client.endpoint, job_id, current_access().scope.session_id)
    if request_id not in requests:
        raise ValueError('Job has no frozen service-owned native request: ' + job_id)
    folder, request = requests[request_id]
    saved = json.loads(safe_path(folder, 'receipt.json', must_exist=True).read_bytes())
    submitted_operation, arguments = _native_operation(request)
    if (request['endpoint'] != client.endpoint or submitted_operation != operation
            or saved['job_id'] != job_id or saved['request_id'] != request_id):
        raise ValueError('Native job identity, operation or terminal state mismatch: ' + job_id)
    if saved.get('state') == 'SUCCEEDED' and saved.get('operation') == 'extension.' + operation:
        return ParseDict(saved, Job()), arguments
    job = client.get(job_id)
    observed = document(job)
    if (job.job_id, job.request_id, job.operation) != (job_id, request_id, 'extension.' + operation):
        raise ValueError('Native job identity, operation or terminal state mismatch: ' + job_id)
    if refresh_receipt(folder / 'receipt.json', observed)['state'] != 'SUCCEEDED':
        detail = observed.get('failure') or {}
        raise ValueError(f"Native {operation} job {job_id} is {observed['state']}: {detail.get('message', '')}")
    return job, arguments


def _has_session(value, session):
    if isinstance(value, dict):
        return any(_has_session(item, session) for item in value.values())
    if isinstance(value, list):
        return any(_has_session(item, session) for item in value)
    return value == session


def verified_mount_offsets(tracks, session, import_root, result, arguments):
    """Verify a native camera-only mounting edit, including shared-track mounts."""
    if result.get('session_id') != session or arguments.get('session_id') != session:
        raise ValueError('Sensor mounting belongs to a different native world')
    changes = arguments.get('changes') or []
    mounts = result.get('camera_mounts') or {}
    cameras = result.get('camera_world') or {}
    if not isinstance(changes, list) or any(not isinstance(change, dict) for change in changes):
        raise ValueError('Invalid native mounting operation list')
    mounting = [change for change in changes if change.get('op') == 'mount_camera']
    transforms = [change for change in changes if change.get('op') == 'transform']
    if not mounting or len(mounting) + len(transforms) != len(changes):
        raise ValueError('Only acknowledged camera mounting and camera transforms belong in the mount receipt')
    pairs = {}
    prefix = import_root.rstrip('/') + '/'
    for change in mounting:
        source, body = change.get('path'), change.get('carrier_path')
        if (not isinstance(source, str) or not source.startswith(prefix)
                or not isinstance(body, str) or not body.startswith(prefix)):
            raise ValueError('Every mount must be inside its accepted imported world')
        mounted = body.rstrip('/') + '/' + source.rsplit('/', 1)[-1]
        if mounts.get(source) != mounted or mounted in pairs:
            raise ValueError('Native camera reparenting differs from the requested rigid carrier')
        pairs[mounted] = body
    offsets = {}
    for change in transforms:
        camera = change.get('path')
        if (camera not in pairs or camera in offsets or not _vector(change.get('translation'), 3)):
            raise ValueError('A mount receipt may transform only the newly mounted cameras')
        matrix = cameras.get(camera)
        if (not isinstance(matrix, list) or len(matrix) != 4
                or not all(_vector(axis, 4) for axis in matrix) or matrix[3] != [0, 0, 0, 1]):
            raise ValueError('Native mounting did not return the camera transform')
        offsets[camera] = change['translation']
    if set(offsets) != set(pairs):
        raise ValueError('Every mounted camera needs a confirmed local transform')
    for track in tracks:
        if pairs.get(track['camera_path']) != track['body_path']:
            raise ValueError('The completed native mount does not bind this sensor carrier')
    return {track['camera_path']: offsets[track['camera_path']] for track in tracks}


def _check_edits(requests, client, submitted, session, last, *, window_start=None, measured_paths=()):
    for request_id, (folder, request) in requests.items():
        payload = request['payload']
        if request_id in submitted or request['endpoint'] != client.endpoint or not _has_session(payload, session):
            continue
        operation, arguments = _native_operation(request)
        if operation in {'world.observe', 'scene.inspect', 'scene.capture', 'scene.export', 'scene.preview'}:
            continue
        saved = folder / 'receipt.json'
        if saved.is_file():
            job = client.get(json.loads(saved.read_bytes())['job_id'])
            if job.request_id == request_id and job.created_at_unix > last:
                continue
            if (window_start is not None and job.request_id == request_id
                    and job.state == SUCCEEDED and job.operation == 'extension.' + operation
                    and math.isfinite(job.created_at_unix) and job.created_at_unix < window_start
                    and arguments.get('session_id') == session):
                # A later episode can start after settled motion in the same imported world.
                if operation == 'physics.step':
                    continue
                changes = arguments.get('changes')
                if operation == 'scene.edit' and isinstance(changes, list) and changes and all(
                        isinstance(change, dict) and (
                            (change.get('op') == 'transform' and change.get('path') in measured_paths)
                            or (change.get('op') == 'mount_camera'
                                and change.get('carrier_path') in measured_paths
                                and change.get('carrier_path', '').rstrip('/') + '/'
                                + change.get('path', '').rsplit('/', 1)[-1] in measured_paths))
                        for change in changes):
                    continue
        raise ValueError('Unaccounted native operation on the imported world before capture: ' + operation)


def register_native_trajectory(store, config, value, *, validate_only=False):
    value = _registration_request(value)
    _validate(value)
    with _registration(store, config, value) as registration:
        return _register_episode(*registration, value, validate_only=validate_only)


def register_native_trajectories(store, config, value):
    """Register multiple tracks from one original import with compact per-track receipts."""
    if current_access() is None:
        raise PermissionError('Trajectory registration requires the original conversation scope')
    if isinstance(value, dict) and set(value) == {'requests_path'}:
        value = json.loads(read_bytes(current_access().root_path, value['requests_path'], limit=2 * 1024 * 1024))
    entries = value.get('requests') if isinstance(value, dict) and set(value) == {'requests'} else None
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError('Provide 1..32 original trajectory registration requests')
    fields = ('task_id', 'revision', 'import_job_id')
    entries = [_registration_request(entry) for entry in entries]
    for entry in entries:
        _validate(entry)
        if any(entry[field] != entries[0][field] for field in fields):
            raise ValueError('A registration batch must share one source revision and import job')
    rows = []
    with _registration(store, config, entries[0]) as registration:
        for index, entry in enumerate(entries):
            try:
                receipt = _register_episode(*registration, entry)
            except (ValueError, grpc.RpcError) as error:
                rows.append({'index': index, 'state': 'BLOCKED', 'message': str(error)[:500]})
            else:
                rows.append({'index': index, 'state': 'SUCCEEDED', 'id': receipt['id'],
                             'samples': receipt['samples'], 'first_step': receipt['first_step'],
                             'last_step': receipt['last_step']})
    return {'action': 'register_trajectories', 'episodes': rows}


@contextmanager
def _registration(store, config, value):
    owner = episode_owner()
    source = {key: value[key] for key in ('task_id', 'revision')}
    if Path(store.root).resolve().is_relative_to(Path(current_access().root_path).resolve()):
        raise PermissionError('Registration requires service-owned scene artifacts')
    client = A100Client(config)
    try:
        scene, = accepted_scenes(store, [source], required_operations=('register', 'replay'))['scenes']
        attempt, _, identity = _source(store, source['task_id'], source['revision'], client.endpoint)
        if identity['capture_token'] != scene['capture_token']:
            raise ValueError('Source native attempt differs from the accepted capture')

        @lru_cache(maxsize=None)
        def request_index():
            owners = NativeJobs(current_access().root_path)
            return owners, _requests(config, store, owners, client.endpoint)

        @lru_cache(maxsize=257)
        def lookup(job_id, operation):
            owners, requests = request_index()
            return _owned_job(job_id, operation, client, owners, requests)

        yield config, owner, scene, attempt, identity, client, request_index, lookup
    finally:
        client.close()


def _register_episode(config, owner, scene, attempt, identity, client, request_index, lookup, value,
                      *, validate_only=False):
    key = json.dumps([owner, client.endpoint, scene['capture_token'], value], sort_keys=True).encode()
    identifier = 'trajectory-' + hashlib.sha256(key).hexdigest()[:32]
    manifest = receipt_path(scene, identifier)
    if validate_only:
        return _register(config, scene, attempt, identity, manifest, identifier, client, value,
                         request_index, lookup, validate_only=True)
    with file_lock(manifest.with_suffix('.lock')):
        if not manifest.is_file():
            _register(config, scene, attempt, identity, manifest, identifier, client, value, request_index, lookup)
        episode, = registered_native_episodes(scene, [identifier])
    _release_metadata_jobs(client, value['samples'])
    return episode


def _release_metadata_jobs(client, samples):
    """Make fileless jobs prunable after the registered trajectory has been verified."""
    # The caller has checked the signed-in owner, the request-derived episode ID
    # and the stored media. Never acknowledge an artifact-bearing job here.
    if not callable(getattr(client, 'ack', None)):
        return
    deadline = time.monotonic() + 3
    identifiers = dict.fromkeys(sample[role] for sample in samples
                                for role in ('camera_edit', 'state_observation') if role in sample)
    for job_id in identifiers:
        if time.monotonic() >= deadline:
            break
        try:
            request = simulation_pb2.GetJobRequest(job_id=job_id)
            envelope = client.call('GetJob', request, timeout=1)
            job = envelope.native_job
            if (envelope.id == job_id and job.job_id == job_id and job.state == SUCCEEDED
                    and not envelope.artifacts and not job.artifacts):
                client.ack(job_id, timeout=1)
        except grpc.RpcError as error:
            # A concurrent replay may already have released this entry.
            if error.code() != grpc.StatusCode.NOT_FOUND:
                logging.getLogger(__name__).warning('Trajectory acknowledgment pending for %s: %s',
                                                    job_id, error.code())
                break


def _executed_body_commands(samples, references, body_path, lookup):
    """Bind acknowledged native velocity commands to measured before/after states."""
    if not body_path or any('body_edit' in ref for ref in references[1:]):
        return []
    for reference in references[1:]:
        for role in ('camera_edit', 'lifecycle_edit'):
            if role not in reference:
                continue
            _, edit = lookup(reference[role], 'scene.edit')
            if any(body_path == change.get('path') or
                   body_path.startswith(str(change.get('path', '')).rstrip('/') + '/')
                   for change in edit.get('changes', [])):
                return []

    evidence = []
    for previous, current, previous_reference, reference in zip(
            samples, samples[1:], references, references[1:]):
        _, arguments = lookup(reference['physics_step'], 'physics.step')
        command = arguments.get('body_velocity') or {}
        if command.get('body_path') != body_path:
            continue
        velocity = command.get('linear_velocity_world_m_s')
        if (not isinstance(velocity, list) or len(velocity) != 3
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in velocity)):
            continue
        before = next((body for body in previous['bodies'] if body['prim_path'] == body_path), None)
        after = next((body for body in current['bodies'] if body['prim_path'] == body_path), None)
        if before is None or after is None:
            continue
        displacement = [end - start for start, end in
                        zip(before['position_world_m'], after['position_world_m'])]
        angular = command.get('angular_velocity_world_rad_s')
        evidence.append({'body_path': body_path, 'step': current['step'],
                         'physics_step_job_id': reference['physics_step'],
                         'before_state_observation_job_id': previous_reference['state_observation'],
                         'state_observation_job_id': reference['state_observation'],
                         'before_position_world_m': before['position_world_m'],
                         'after_position_world_m': after['position_world_m'],
                         'command_linear_velocity_world_m_s': velocity,
                         **({'command_angular_velocity_world_rad_s': angular} if isinstance(angular, list)
                            and len(angular) == 3 and all(type(value) in (int, float) and math.isfinite(value)
                                                         for value in angular) else {}),
                         'measured_displacement_world_m': displacement})
    return evidence


def _body_motion_proofs(commands):
    return [proof for proof in commands
            if math.hypot(*proof['command_linear_velocity_world_m_s']) > 1e-6
            and math.fsum(delta * speed for delta, speed in zip(
                proof['measured_displacement_world_m'], proof['command_linear_velocity_world_m_s']))
            > math.hypot(*proof['command_linear_velocity_world_m_s']) * 1e-3]


def _executed_body_motion(samples, references, body_path, lookup):
    """Prove an applied native velocity command moved its measured rigid body."""
    return _body_motion_proofs(_executed_body_commands(samples, references, body_path, lookup))


def _register(config, scene, attempt, identity, manifest, identifier, client, value, request_index,
              lookup, *, validate_only=False):
    resources = NativeResources(client.endpoint)
    _, requests = request_index()
    imported, arguments = lookup(value['import_job_id'], 'asset.import')
    result = document(imported)['result']
    session = result.get('session_id')
    resources.require('session', session)
    if result.get('path') != arguments.get('path') or not isinstance(result.get('path'), str):
        raise ValueError('Imported native prim disagrees with the frozen request')
    seen = {imported.request_id}
    previous = {'created': imported.created_at_unix, 'tick': 0, 'dt': None}
    body_path = value.get('body_path')
    event_subject = (value.get('event') or {}).get('subject_path')
    window_start = None
    samples, capture_jobs = [], {}
    event = value.get('event')
    for reference in value['samples']:
        jobs = {role: lookup(reference[role], op) for role, op in ROLES.items() if role in reference}
        if 'body_edit' in reference:
            jobs['body_edit'] = lookup(reference['body_edit'], 'scene.edit')
        if 'lifecycle_edit' in reference:
            jobs['lifecycle_edit'] = lookup(reference['lifecycle_edit'], 'scene.edit')
        if event and samples:
            for role in ('camera_edit', 'body_edit'):
                if role in jobs and any(change.get('path') == event_subject for change in jobs[role][1].get('changes', [])):
                    raise ValueError('Native event subject transform was edited after the initial sample')
        seen.update(job.request_id for job, _ in jobs.values())
        if not samples:
            window_start = min(job.created_at_unix for job, _ in jobs.values())
        try:
            sample = sample_evidence(jobs, session, result['path'], previous,
                                     camera_path=value.get('camera_path'), body_path=body_path,
                                     event_subject=event_subject,
                                     reference_body_paths=value.get('reference_body_paths', ()),
                                     require_imu=('imu' in value.get('public_sensors', {})
                                                  or jobs['physics_step'][1].get('imu', False)
                                                  or jobs['state_observation'][1].get('imu', False)))
        except ValueError as exc:
            raise ValueError(f'Trajectory sample {len(samples) + 1}: {exc}') from exc
        if value.get('camera_observation_sequence'):
            from capabilities.scene_library.camera_observation_sequence import validate_native_sample

            validate_native_sample(value['camera_path'], jobs, sample, result['path'].rstrip('/') + '/')
        if 'sensor_capture' in jobs:
            capture = jobs['sensor_capture'][0]
            capture_jobs[capture.job_id] = capture
        samples.append(sample)
        if 'body_edit' in reference:
            body_path = sample['bodies'][0]['prim_path']
        previous = {'created': sample['created'], 'tick': sample['step'], 'dt': sample['dt'], 'camera': sample['camera'],
                    'camera_pose': sample['camera_pose'], 'object_inventory': sample.get('object_inventory')}
    # sample_evidence has verified the frame, edit and measured camera pose,
    # including single-camera submissions that omit the redundant selector.
    measured_paths = tuple(path for path in (samples[0]['camera'], body_path, event_subject,
                                             *value.get('reference_body_paths', ())) if path)
    observation_only = value.get('camera_observation_sequence', False)
    if observation_only:
        from capabilities.scene_library.camera_observation_sequence import certified_observation_envelope

        camera = value['camera_path']
        track = {key: value[key] for key in ('camera_path', 'body_path', 'reference_body_paths') if key in value}
        certified_observation_envelope(scene, {'tracks': [track], 'samples': [[{'path': camera,
            'translation': [sample['camera_pose'][i][3] for i in range(3)]}] for sample in samples]},
            result['path'].rstrip('/') + '/')
    if mount_id := value.get('mount_job_id'):
        mount_job, mount_arguments = lookup(mount_id, 'scene.edit')
        if not imported.created_at_unix <= mount_job.created_at_unix < window_start:
            raise ValueError('The original native mounting edit must precede captured samples')
        verified_mount_offsets([{'camera_path':value['camera_path'], 'body_path':body_path}],
                               session, result['path'], document(mount_job)['result'], mount_arguments)
        seen.add(mount_job.request_id)
    _check_edits(requests, client, seen, session, previous['created'],
                 window_start=window_start if measured_paths and not observation_only else None, measured_paths=measured_paths)
    timeline, summary = [], None
    if event:
        for sample in samples:
            if sample['steps'] != 1:
                raise ValueError('Native event registration requires a one-step receipt for every tick')
            measured = {'bodies': sample['bodies'], 'dt': sample['dt'], **sample['sensors']}
            timeline.append({'tick': sample['step'], 'timestamp_s': sample['timestamp_sim'],
                             'value': event_measurement(event, measured),
                             'jobs': sample['jobs']})
        summary = require_window(event, timeline)
        for row in event['observations']:
            tick = summary['ticks'][row['role']]
            if not any(sample['step'] == tick and 'frame' in sample for sample in samples):
                raise ValueError(f"Native event is missing its {row['role']} capture at tick {tick}")
    backends = {sample['frame'].get('render_backend', '') for sample in samples if 'frame' in sample}
    # Certify a renderer-specific material mapping only when original and new renders used it.
    if backends == {'cuda_ad_rgb'}:
        evidence = json.loads(safe_path(Path(scene['source_directory']), 'capture/evidence.json', must_exist=True).read_bytes())
        original = {row.get('render_settings', {}).get('render_backend') for row in evidence['frames']}
        backends.update(original)
    lineage = verify_import(client, resources, attempt, identity, arguments, backends,
                            isaac_config(config).get('trajectory_asset_roots', {}), verified_import=True)
    mount = None
    public = value.get('public_sensors', {})
    if public and value.get('camera_path'):
        recorded = [sample['frame'].get('sensor_mount') for sample in samples if 'frame' in sample]
        if body_path and (value.get('sensor_mount_contract') or set(public).intersection({'imu', 'contact'}) or any(recorded)):
            if (not recorded or not isinstance(recorded[0], dict)
                    or recorded[0].get('carrier_path') != body_path
                    or any(item != recorded[0] for item in recorded)):
                raise ValueError('Camera, IMU and contact must share a verified native rigid-body mount across the episode')
            mount = {'kind': 'rigid_camera_carrier', 'T_body_camera_usd': recorded[0]['T_body_camera_usd']}
            if 'carrier_motion' in recorded[0]:
                mount['carrier_motion'] = recorded[0]['carrier_motion']
            if value.get('sensor_mount_contract'):
                from capabilities.dataset_authoring.public_sensors import validate_sensor_mount

                validate_sensor_mount(mount, require_movable=True)
    if validate_only:
        return {'id': identifier, 'samples': len(samples), 'state': 'VALIDATED',
                'first_step': samples[0]['step'], 'last_step': samples[-1]['step']}
    common = {'source_task_id': scene['task_id'], 'source_revision': scene['revision'],
              'capture_token': scene['capture_token'], 'session_id': session, 'batch_id': identifier}
    frames = []
    for number, sample in enumerate(samples, 1):
        if 'sensor_capture' not in sample['jobs']:
            continue
        job = capture_jobs[sample['jobs']['sensor_capture']]
        try:
            frame = deliver_frame(client, job, sample['frame'], manifest.parent / 'captures',
                                  {**common, 'physics_tick': sample['step'], 'job_id': job.job_id})
        except (ValueError, KeyError) as exc:
            raise ValueError(f'Trajectory sample {number}: {exc}') from exc
        frames.append(frame)
    indexed = {}
    if event:
        observations = event_observations(event, summary, frames)
        evidence_path = manifest.parent / 'event.json'
        write_json(evidence_path, {'schema': 'benchforge.native-trajectory-event/v1',
                                   'episode_id': identifier, 'contract': event, 'timeline': timeline,
                                   **summary, 'observations': observations})
        stat = evidence_path.stat()
        indexed['event'] = {'contract': event, **summary, 'observations': observations,
                            'evidence': {'path': str(evidence_path), 'version': [stat.st_size, stat.st_mtime_ns]}}
    if 'public_sensors' in value:
        indexed['public_sensors'] = publish_sensors(
            manifest.parent, value['public_sensors'], samples, frames, body_path, client, lookup, mount=mount,
            mount_contract=value.get('sensor_mount_contract'))
    schema = 'benchforge.registered-native-trajectory/v2' if event else 'benchforge.registered-native-trajectory/v1'
    command_evidence = _executed_body_commands(samples, value['samples'], value.get('body_path'), lookup)
    motion_evidence = _body_motion_proofs(command_evidence)
    write_json(manifest, {'schema': schema, 'id': identifier, **common, **indexed,
               'owner': episode_owner(), 'authority': 'native-job-ledger-and-production-export',
               'action': 'physx_interaction' if motion_evidence else 'record_trajectory',
               **({'camera_observation_sequence': True, 'physical_route_certified': False} if observation_only else {}),
               **({'executed_body_motion': motion_evidence} if motion_evidence else {}),
               **({'executed_body_commands': command_evidence} if command_evidence else {}),
               'succeeded': True, 'samples': len(samples),
               'first_step': samples[0]['step'], 'last_step': samples[-1]['step'], 'dt': samples[0]['dt'],
               'import_job_id': imported.job_id, 'source_import': lineage, 'trajectory': samples, 'frames': frames,
               **({'mount_job_id': value['mount_job_id']} if 'mount_job_id' in value else {}),
               **({'sensor_mount': mount, 'sensor_carrier_path': body_path} if mount else {}),
               **({'motion_subject': event_subject or body_path} if event_subject or body_path else {}),
               'channels': {'rgb': len(frames), 'geometry': len(frames),
                            'imu': sum(bool(sample['sensors'].get('imu')) for sample in samples),
                            'body_state': sum(bool(sample['bodies']) for sample in samples)},
               'scope': 'Native clock and body state with sensor observations at recorded ticks'})
