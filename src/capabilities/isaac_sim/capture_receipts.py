"""Recognize published native exports and retained jobs without granting mutable world access."""
import hashlib
import json
from pathlib import Path
import re

from sqlalchemy import select

from capabilities.isaac_sim.recovery import published_export_directory
from capabilities.isaac_sim.retained_views import _source
from capabilities.scene_library.acceptance import accepted_scenes
from database.access import read_transaction
from database.schema import operations, runs, work_items
from service_access.access_scope import current_access
from storage.confined_files import open_read
from storage.files import safe_path


def _store(factory):
    access = current_access()
    if access is None or factory is None:
        raise PermissionError('Capture receipts require a scoped scene service')
    store = factory()
    if store.root.resolve().is_relative_to(Path(access.root_path).resolve()):
        raise PermissionError('Capture receipts require a service-owned artifact directory outside the conversation')
    return store


def _recent_scenes(store):
    scope = current_access().scope
    query = select(work_items.c.id, work_items.c.unit['revision'].as_integer()).join(
        runs, work_items.c.run_id == runs.c.id).where(
        runs.c.workspace_id.in_(scope.ledger_namespaces), runs.c.session_id == scope.session_id,
        work_items.c.state == 'SUCCEEDED').order_by(runs.c.created_at.desc(), work_items.c.id).limit(32)
    with read_transaction(store.repo.engine, scope, enforce_role=False) as connection:
        return [dict(task_id=task, revision=revision) for task, revision in connection.execute(query)]


def _accepted_package(store, source, endpoint):
    if not isinstance(source, dict) or set(source) != {'task_id', 'revision'}:
        raise ValueError('Provide exactly the accepted scene task_id and revision')
    task_id, revision = source['task_id'], source['revision']
    if (not isinstance(task_id, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task_id)
            or type(revision) is not int or revision < 0):
        raise ValueError('An accepted scene task_id and nonnegative revision are required')
    attempt, _, identity = _source(store, task_id, revision, endpoint)
    published = safe_path(store.root, f'{task_id}/revision_{revision}/capture/scene.usdz', must_exist=True)
    scene, = accepted_scenes(store, [source])['scenes']
    if scene['capture_token'] != identity['capture_token']:
        raise ValueError('The export does not belong to the accepted capture')
    export = published_export_directory(attempt)
    request, receipt, manifest = [json.loads(safe_path(export, name, must_exist=True).read_bytes())
                                  for name in ('request.json', 'receipt.json', 'artifacts/files.json')]
    extension = request['payload']['extension']
    if (request['endpoint'] != endpoint or request['request_id'] != receipt['request_id']
            or extension != {'operation': 'scene.export', 'arguments': {
                'format': 'usdz', 'session_id': identity['session_id']}}
            or receipt['state'] != 'SUCCEEDED' or receipt['operation'] != 'extension.scene.export'
            or receipt['result']['session_id'] != identity['session_id']
            or manifest['job_id'] != receipt['job_id']):
        raise ValueError('The revision has no successful native export receipt')
    for item in manifest['files']:
        if (item['name'] == 'scene.usdz' and item['size_bytes'] == published.stat().st_size
                and receipt['result']['package'] == 'artifact://' + item['artifact_id']
                and re.fullmatch(r'[0-9a-f]{64}', item['sha256'])):
            return published, item['sha256']
    raise ValueError('The accepted revision has no matching native USDZ package')


def accepted_package(source, store_factory, endpoint):
    return _accepted_package(_store(store_factory), source, endpoint)


def certified_package_digest(snapshot, source, store_factory, endpoint):
    """Compare frozen upload bytes to the original service download receipt, once."""
    store = _store(store_factory)
    if source is not None and (not isinstance(source, dict) or set(source) != {'task_id', 'revision'}):
        raise ValueError('Certified upload request requires task_id and revision')
    digest = None
    size = snapshot.stat().st_size
    for candidate in [source] if source is not None else _recent_scenes(store):
        try:
            published, expected = _accepted_package(store, candidate, endpoint)
        except (OSError, KeyError, ValueError, TypeError):
            if source is not None:
                raise
            continue
        if published.stat().st_size != size:
            continue
        if digest is None:
            with snapshot.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest == expected:
            return digest
    return None


def _retained_job(store, result, job_id, endpoint):
    task_id, revision, batch = result['source_task_id'], result['source_revision'], result['batch_id']
    if (not isinstance(task_id, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task_id)
            or not isinstance(batch, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}', batch)):
        return None
    attempt, _, source = _source(store, task_id, revision, endpoint)
    group = safe_path(attempt, 'retained_views/batch-' + batch)
    identity = json.loads(safe_path(group, 'members.json', must_exist=True).read_bytes())['identity']
    if identity.get('batch_id') != batch or any(identity.get(key) != value for key, value in source.items()):
        return None
    request, job = [json.loads(safe_path(group, 'jobs/capture/' + name, must_exist=True).read_bytes())
                    for name in ('request.json', 'receipt.json')]
    if (request['endpoint'] != identity.get('capture_endpoint', endpoint)
            or job['job_id'] != job_id or job['request_id'] != request['request_id']
            or job['state'] != 'SUCCEEDED' or job['operation'] != 'extension.scene.capture'
            or request['payload']['extension']['operation'] != 'scene.capture'
            or request['payload']['extension']['arguments']['session_id'] != source['session_id']
            or job['result']['session_id'] != source['session_id']
            or job['result']['physics_tick'] != source['physics_tick']):
        return None
    return {key: job[key] for key in ('job_id', 'request_id', 'state', 'revision', 'operation')}


def retained_status(store_factory, workspace, job_id, endpoint, operation_id=None):
    """Use workspace results only as lookup hints. The private native receipt supplies the status."""
    access = current_access()
    if access is None:
        return None
    if operation_id is not None and (not isinstance(operation_id, str) or not re.fullmatch('[a-f0-9]{16}', operation_id)):
        raise ValueError('operation_id must be the ID returned by capture_views')
    store = _store(store_factory)
    scope = access.scope
    query = select(operations.c.id).where(operations.c.workspace_id.in_(scope.ledger_namespaces),
        operations.c.session_id == scope.session_id, operations.c.tool == 'isaac_sim',
        operations.c.state == 'completed')
    if operation_id is not None:
        query = query.where(operations.c.id == operation_id)
    with read_transaction(store.repo.engine, scope, enforce_role=False) as connection:
        ids = connection.execute(query.order_by(operations.c.sequence.desc()).limit(201)).scalars().all()
    for candidate in ids:
        try:
            with open_read(workspace, Path('operations') / candidate / 'result.json') as stream:
                raw = stream.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                continue
            result = json.loads(raw)
            if (not isinstance(result, dict) or result.get('action') != 'capture_views'
                    or job_id not in [result.get('job_id'), *result.get('job_ids', [])]):
                continue
            capture = next((row for row in result.get('capture_requests', []) if row.get('job_id') == job_id), None)
            source = {**result, 'batch_id': capture['batch_id']} if capture else result
            job = _retained_job(store, source, job_id, endpoint)
            if job:
                return {'action': 'status', 'job': job, 'capture_operation_id': candidate,
                        'source': 'retained capture receipt', 'batch_id': source['batch_id']}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None

def observe_retained_batch(store_factory, workspace, operation_id, config):
    """Observe the jobs in one owned operation, using source-owned batch assignments."""
    import grpc
    from capabilities.isaac_sim.grpc.unified_transport import TRANSIENT
    from capabilities.isaac_sim.retained_views import RetainedViewService, _identifier
    from service_access.configuration import isaac_config, isaac_endpoint, isaac_unified_settings

    if not isinstance(operation_id, str) or not re.fullmatch('[a-f0-9]{16}', operation_id):
        raise ValueError('Expected the original retained capture operation ID')
    store = _store(store_factory)
    scope = current_access().scope
    query = select(operations.c.id).where(operations.c.id == operation_id,
        operations.c.workspace_id.in_(scope.ledger_namespaces), operations.c.session_id == scope.session_id,
        operations.c.tool == 'isaac_sim', operations.c.state == 'completed')
    with read_transaction(store.repo.engine, scope, enforce_role=False) as connection:
        if connection.execute(query).first() is None:
            raise PermissionError('Retained capture operation is unavailable in this conversation')
    with open_read(workspace, Path('operations') / operation_id / 'result.json') as stream:
        result = json.load(stream)
    if result.get('action') != 'capture_views' or result.get('state') != 'pending':
        raise ValueError('Expected an accepted retained capture submission with pending jobs')
    task = _identifier(result['source_task_id'], 'source task')
    revision = result['source_revision']
    batch = _identifier(result['requested_batch_id'], 'batch')
    endpoint = isaac_endpoint(isaac_unified_settings(isaac_config(config)).get('grpc', {}))
    attempt, _, source = _source(store, task, revision, endpoint)
    root = safe_path(attempt, 'retained_views')
    group = safe_path(root, 'batch-' + batch)
    roster = json.loads(safe_path(group, 'members.json', must_exist=True).read_bytes())
    if roster['identity'].get('batch_id') != batch or any(roster['identity'].get(k) != v for k, v in source.items()):
        raise PermissionError('Retained batch differs from the authorized scene revision')
    assignments = json.loads(safe_path(group, 'evidence_requests.json', must_exist=True).read_bytes())['assignments']
    native = {row['request']['batch_id']: row['request'] for row in assignments.values()}
    delivery = RetainedViewService(store, config).delivery
    job_ids = set(result['job_ids'])
    jobs = []
    for batch_id, request in native.items():
        folder = safe_path(root, 'batch-' + _identifier(batch_id, 'native batch'))
        frozen = json.loads(safe_path(folder, 'members.json', must_exist=True).read_bytes())['identity']
        if frozen != request['native_identity'] or frozen.get('batch_id') != batch_id or any(
                frozen.get(k) != v for k, v in source.items()):
            raise PermissionError('Native job differs from the authorized scene revision')
        saved = json.loads(safe_path(folder, 'jobs/capture/receipt.json', must_exist=True).read_bytes())
        if saved.get('job_id') not in job_ids:
            # A verified frame can be reused without monitoring its native cohort.
            continue
        try:
            job = delivery.job_status(folder, frozen, request['native_members'], existing_only=True)
        except grpc.RpcError as error:
            if error.code() in TRANSIENT:
                return {'retry': True}
            raise
        if job['job_id'] != saved['job_id']:
            raise ValueError('Native job identity changed during observation')
        jobs.append(job)
    if not jobs or {job['job_id'] for job in jobs} != job_ids:
        raise ValueError('The retained capture roster changed')
    return {'source_task_id': task, 'source_revision': revision, 'requested_batch_id': batch,
            'jobs': jobs, 'resume': result['resume']}
