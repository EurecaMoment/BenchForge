"""Register a measured camera trajectory from native jobs and service-owned scene evidence."""
import hashlib
import json
import os
from pathlib import Path
import re

from sqlalchemy import select

from capabilities.isaac_sim.grpc.receipts import request_id
from capabilities.isaac_sim.grpc.transport import A100Client, document
from capabilities.isaac_sim.resource_access import NativeResources
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.registered_episode_receipts import episode_owner, receipt_path, registered_native_episodes
from capabilities.scene_library.trajectory_lineage import verify_import
from capabilities.scene_library.trajectory_samples import ROLES, deliver_frame, sample_evidence
from service_access.access_scope import current_access
from service_access.configuration import isaac_config
from database.schema import native_jobs
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs


def _validate(value):
    if not isinstance(value, dict) or set(value) != {'task_id', 'revision', 'import_job_id', 'samples'}:
        raise ValueError('Provide task_id, revision, import_job_id and ordered native sample job IDs')
    samples = value['samples']
    if (not isinstance(samples, list) or not 3 <= len(samples) <= 64
            or any(not isinstance(row, dict) or set(row) != set(ROLES) for row in samples)):
        raise ValueError('Provide 3..64 samples, each containing camera_edit, physics_step, state_observation and sensor_capture')
    ids = [value['import_job_id'], *(job for sample in samples for job in sample.values())]
    if any(not isinstance(i, str) or not re.fullmatch('[0-9a-f]{32}', i) for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('Expected distinct native job IDs')


def _requests(config, store, owners, endpoint):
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
    with owners.engine.connect() as connection:
        owned = set(connection.execute(query).scalars())
    # Historical folder keys are one-way identifiers. Match directory *names* to
    # this conversation's indexed jobs before opening a single frozen request.
    namespace = str(workspace) + '\0' + access.scope.session_id
    rows = {}
    for folder in root.iterdir():
        expected = request_id(namespace, folder.name)
        if expected not in owned:
            continue
        file = folder / 'request.json'
        if file.resolve() != file:
            raise ValueError('Invalid private native request path')
        frozen = json.loads(file.read_bytes())
        if frozen['request_id'] != expected:
            raise ValueError('Private request ID differs from its service-issued directory')
        rows[expected] = (folder, frozen)
    return rows


def _owned_job(job_id, operation, client, owners, requests):
    request_id = owners.require(client.endpoint, job_id, current_access().scope.session_id)
    if request_id not in requests:
        raise ValueError('Job has no frozen service-owned native request: ' + job_id)
    folder, request = requests[request_id]
    saved = json.loads(safe_path(folder, 'receipt.json', must_exist=True).read_bytes())
    ext = request.get('payload', {}).get('extension') or {}
    job = client.get(job_id)
    if (request['endpoint'] != client.endpoint or request.get('feature') is not False
            or saved['job_id'] != job_id or saved['request_id'] != request_id
            or ext.get('operation') != operation or job.job_id != job_id or job.request_id != request_id
            or job.operation != 'extension.' + operation or document(job)['state'] != 'SUCCEEDED'):
        raise ValueError('Native job identity, operation or terminal state mismatch: ' + job_id)
    return job, ext['arguments']


def _has_session(value, session):
    if isinstance(value, dict):
        return any(_has_session(item, session) for item in value.values())
    if isinstance(value, list):
        return any(_has_session(item, session) for item in value)
    return value == session


def _check_edits(requests, client, submitted, session, last):
    for request_id, (folder, request) in requests.items():
        payload = request['payload']
        if request_id in submitted or request['endpoint'] != client.endpoint or not _has_session(payload, session):
            continue
        operation = (payload.get('extension') or {}).get('operation', '')
        if operation in {'world.observe', 'scene.inspect', 'scene.capture', 'scene.export', 'scene.preview'}:
            continue
        saved = folder / 'receipt.json'
        if saved.is_file():
            job = client.get(json.loads(saved.read_bytes())['job_id'])
            if job.request_id == request_id and job.created_at_unix > last:
                continue
        raise ValueError('Unaccounted native operation on the imported world before capture: ' + operation)


def register_native_trajectory(store, config, value):
    _validate(value)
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
        key = json.dumps([owner, client.endpoint, scene['capture_token'], value], sort_keys=True).encode()
        identifier = 'trajectory-' + hashlib.sha256(key).hexdigest()[:32]
        manifest = receipt_path(scene, identifier)
        with file_lock(manifest.with_suffix('.lock')):
            if not manifest.is_file():
                _register(store, config, scene, attempt, identity, manifest, identifier, client, value)
            return registered_native_episodes(scene, [identifier])[0]
    finally:
        client.close()


def _register(store, config, scene, attempt, identity, manifest, identifier, client, value):
    access = current_access()
    resources, owners = NativeResources(client.endpoint), NativeJobs(access.root_path)
    requests = _requests(config, store, owners, client.endpoint)
    imported, arguments = _owned_job(value['import_job_id'], 'asset.import', client, owners, requests)
    result = document(imported)['result']
    session = result.get('session_id')
    resources.require('session', session)
    if result.get('path') != arguments.get('path') or not isinstance(result.get('path'), str):
        raise ValueError('Imported native prim disagrees with the frozen request')
    seen = {imported.request_id}
    previous = {'created': imported.created_at_unix, 'tick': 0, 'dt': None}
    samples = []
    for reference in value['samples']:
        jobs = {role: _owned_job(reference[role], op, client, owners, requests) for role, op in ROLES.items()}
        seen.update(job.request_id for job, _ in jobs.values())
        sample = sample_evidence(jobs, session, result['path'], previous)
        samples.append(sample)
        previous = {'created': sample['created'], 'tick': sample['step'], 'dt': sample['dt'], 'camera': sample['camera']}
    _check_edits(requests, client, seen, session, previous['created'])
    backends = {sample['frame'].get('render_backend', '') for sample in samples}
    # Certify a renderer-specific material mapping only when original and new renders used it.
    if backends == {'cuda_ad_rgb'}:
        evidence = json.loads(safe_path(Path(scene['source_directory']), 'capture/evidence.json', must_exist=True).read_bytes())
        original = {row.get('render_settings', {}).get('render_backend') for row in evidence['frames']}
        backends.update(original)
    lineage = verify_import(client, resources, attempt, identity, arguments, backends,
                            isaac_config(config).get('trajectory_asset_roots', {}))
    common = {'source_task_id': scene['task_id'], 'source_revision': scene['revision'],
              'capture_token': scene['capture_token'], 'session_id': session, 'batch_id': identifier}
    frames = []
    for sample in samples:
        job = client.get(sample['jobs']['sensor_capture'])
        frame = deliver_frame(client, job, sample.pop('frame'), manifest.parent / 'captures',
                              {**common, 'physics_tick': sample['step'], 'job_id': job.job_id})
        frames.append(frame)
    write_json(manifest, {'schema': 'benchforge.registered-native-trajectory/v1', 'id': identifier, **common,
               'owner': episode_owner(), 'authority': 'native-job-ledger-and-production-export',
               'action': 'record_trajectory', 'succeeded': True, 'samples': len(samples),
               'first_step': samples[0]['step'], 'last_step': samples[-1]['step'], 'dt': samples[0]['dt'],
               'import_job_id': imported.job_id, 'source_import': lineage, 'trajectory': samples, 'frames': frames,
               'scope': 'Native camera observation with measured rigid body states'})
