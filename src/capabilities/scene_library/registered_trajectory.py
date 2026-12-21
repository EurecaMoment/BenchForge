"""Register a measured camera trajectory from native jobs and service-owned scene evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re

from google.protobuf.json_format import ParseDict
from capabilities.isaac_sim.grpc.native_pb2 import Job, SUCCEEDED

import grpc
from sqlalchemy import select

from capabilities.isaac_sim.grpc.receipts import job_summary, refresh_receipt, request_id
from capabilities.isaac_sim.grpc.transport import A100Client, document
from capabilities.isaac_sim.resource_access import NativeResources
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.registered_episode_receipts import episode_owner, receipt_path, registered_native_episodes
from capabilities.scene_library.sensor_publication import publish_sensors, validate_public_request
from capabilities.scene_library.trajectory_events import (
    event_measurement, event_observations, require_window, validate_event,
)
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, deliver_frame, sample_evidence
from service_access.access_scope import current_access
from service_access.configuration import isaac_config
from database.schema import native_jobs
from storage.confined_files import read_bytes
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs


def _validate(value):
    required = {'task_id', 'revision', 'import_job_id', 'samples'}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - {'camera_path', 'body_path', 'event', 'public_sensors', 'sensor_mount_contract'}:
        raise ValueError('Provide task_id, revision, import_job_id and ordered native sample job IDs; '
                         'select a batched camera with camera_path and add body_path for a measured rigid body')
    for field in ('camera_path', 'body_path'):
        if field in value and (not isinstance(value[field], str) or not value[field].startswith('/')):
            raise ValueError('Expected an absolute native prim path for ' + field)
    samples = value['samples']
    required_roles = {'physics_step', 'state_observation'}
    allowed_roles = set(ROLES) | {'body_edit', 'lifecycle_edit'}
    if (not isinstance(samples, list) or not 2 <= len(samples) <= 64
            or any(not isinstance(row, dict) or not required_roles <= set(row)
                   or set(row) - allowed_roles for row in samples)):
        raise ValueError('Provide 2..64 ordered native steps and observations with any edits and keyframe jobs')
    if 'camera_path' not in value and any('sensor_capture' in row and 'camera_edit' not in row for row in samples):
        raise ValueError('Specify camera_path to capture a fixed or inherited camera')
    if 'event' in value:
        event = validate_event(value['event'])
        if event['observations'] and 'camera_path' not in value:
            raise ValueError('Native event registration needs its measured subject and requested capture camera')
    if 'sensor_mount_contract' in value and 'public_sensors' not in value:
        raise ValueError('A sensor mount contract requires public sensor channels')
    if 'public_sensors' in value:
        validate_public_request(value['public_sensors'], body_path=value.get('body_path'),
                                camera_path=value.get('camera_path'), mount_contract=value.get('sensor_mount_contract'))
    ids = [value['import_job_id'], *(job for sample in samples for job in sample.values())]
    if any(not isinstance(i, str) or not re.fullmatch('[0-9a-f]{32}', i) for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('Expected distinct native job IDs')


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
        scene, = accepted_scenes(store, [source])['scenes']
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
        return registered_native_episodes(scene, [identifier])[0]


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
                                     require_imu='public_sensors' not in value or 'imu' in value['public_sensors'])
        except ValueError as exc:
            raise ValueError(f'Trajectory sample {len(samples) + 1}: {exc}') from exc
        if 'sensor_capture' in jobs:
            capture = jobs['sensor_capture'][0]
            capture_jobs[capture.job_id] = capture
        samples.append(sample)
        if 'body_edit' in reference:
            body_path = sample['bodies'][0]['prim_path']
        previous = {'created': sample['created'], 'tick': sample['step'], 'dt': sample['dt'], 'camera': sample['camera'],
                    'camera_pose': sample['camera_pose'], 'object_inventory': sample.get('object_inventory')}
    measured_paths = tuple(path for path in (samples[0]['camera'], body_path, event_subject) if path) if (
        body_path is not None or value.get('camera_path')) else ()
    _check_edits(requests, client, seen, session, previous['created'],
                 window_start=window_start if measured_paths else None, measured_paths=measured_paths)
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
                            isaac_config(config).get('trajectory_asset_roots', {}))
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
    write_json(manifest, {'schema': schema, 'id': identifier, **common, **indexed,
               'owner': episode_owner(), 'authority': 'native-job-ledger-and-production-export',
               'action': 'record_trajectory', 'succeeded': True, 'samples': len(samples),
               'first_step': samples[0]['step'], 'last_step': samples[-1]['step'], 'dt': samples[0]['dt'],
               'import_job_id': imported.job_id, 'source_import': lineage, 'trajectory': samples, 'frames': frames,
               **({'sensor_mount': mount, 'sensor_carrier_path': body_path} if mount else {}),
               **({'motion_subject': event_subject or body_path} if event_subject or body_path else {}),
               'channels': {'rgb': len(frames), 'geometry': len(frames),
                            'imu': sum(bool(sample['sensors'].get('imu')) for sample in samples),
                            'body_state': sum(bool(sample['bodies']) for sample in samples)},
               'scope': 'Native clock and body state with sensor observations at recorded ticks'})
