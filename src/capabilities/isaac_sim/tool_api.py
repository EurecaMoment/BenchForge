"""Workspace operation used by the ordinary DSH Python tool executor."""
from pathlib import Path
import hashlib
import json
import re

import grpc

from capabilities.isaac_sim.grpc import native_pb2 as pb
from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.receipts import job_summary
from capabilities.isaac_sim.grpc.transport import A100Client, RemoteJobFailed, document
from capabilities.isaac_sim.guide import usage
from storage.files import safe_path, write_json
from storage.native_jobs import NativeJobs
from capabilities.isaac_sim.resource_access import NativeResources
from storage.operation_outputs import operation_workspace, persistent_outputs, logical_path


def _feature_correction(feature, catalog):
    from difflib import get_close_matches

    ids = [row['id'] for domain in catalog.get('domains', ()) for row in domain.get('features', ())]
    matches = get_close_matches(feature, ids, n=5, cutoff=0.35)
    hint = ' Related live IDs: ' + ', '.join(matches) + '.' if matches else ''
    return ('Isaac Sim rejected this invocation as unsupported.' + hint +
            ' Use action=catalog to select a supported ID and action=guide with feature_id to check its schema. '
            'Use a new request_id when changing the request.')


# Reuse legacy task receipts only after full matching of session ownership, freeze requests, and remote identities.
def _legacy_submission(workspace, key, payload, feature, client, owners, session):
    """Reuse a pre-ownership receipt only after its session has been verified."""
    identity = hashlib.sha256(key.encode()).hexdigest()
    receipt = workspace / '.benchforge' / 'isaac_sim' / identity / 'receipt.json'
    if not receipt.is_file():
        if receipt.with_name('request.json').is_file():
            raise ValueError('Legacy submission has no receipt; recover its frozen request before retrying')
        return None
    saved = json.loads(receipt.read_text(encoding='utf-8'))
    try:
        request_id = owners.require(client.endpoint, saved['job_id'], session)
    except PermissionError:
        raise PermissionError('Legacy request ownership cannot be verified; use a new request_id for new work') from None
    frozen = json.loads(receipt.with_name('request.json').read_text(encoding='utf-8'))
    if (frozen.get('endpoint') != client.endpoint or frozen.get('payload') != payload
            or frozen.get('feature') != feature or frozen.get('request_id') != request_id):
        raise ValueError('Isaac Sim request changed; preserve its receipt and submit a new identity')
    job = client.get(saved['job_id'])
    if job.request_id != request_id:
        raise PermissionError('Native job request identity changed')
    return job, receipt


# Provide native entries for directories, uploads, and task operations; validate resource and task ownership per session and retain recoverable receipts.
def execute(args, directory, config, *, capture_store=None):
    """Expose the actual catalog and messages, without deployment-specific plugins."""
    directory = Path(directory)
    workspace = operation_workspace(directory)
    action = args.get('action', 'capabilities')
    feature = args.get('feature_id')
    if action == 'invoke' and (not isinstance(feature, str) or not feature.strip()):
        raise ValueError(
            'action=invoke needs a feature_id from the live catalog. For a raw native extension operation, '
            'use action=submit with request.extension containing operation and arguments.'
        )
    compact = args.get('compact') is True
    client = A100Client(config)
    resources = NativeResources(client.endpoint)
    session = (args.get('_dsh_context') or {}).get('session_id') or 'local-cli'
    try:
        if action == 'guide':
            result = usage(document(client.call('GetCapabilities')), document(client.call('GetApiCatalog')),
                           operation=args.get('operation'), feature_id=args.get('feature_id'))
            write_json(directory / 'guide.json', result)
            return {'action': action, 'result': result, 'receipt_path': str(directory / 'guide.json')}
        if action in ('capabilities', 'catalog', 'assets'):
            result = document(client.call({'capabilities': 'GetCapabilities',
                'catalog': 'GetApiCatalog', 'assets': 'ListAssets'}[action]))
            if action == 'assets' and resources.access is not None:
                result['assets'] = [asset for asset in result.get('assets', []) if resources.owns('asset', asset['asset_id'])]
            write_json(directory / f'{action}.json', result)
            if action == 'catalog' and args.get('feature_id'):
                workspace_feature = usage({}, {})['workspace_operations'].get(args['feature_id'])
                if workspace_feature:
                    return {'action': action, 'result': {'api_version': result['api_version'],
                            'features': [{'id': args['feature_id'], **workspace_feature}]},
                            'receipt_path': str(directory / 'catalog.json')}
                rows = [feature for domain in result['domains'] for feature in domain['features']
                        if feature['id'] == args['feature_id']]
                if not rows:
                    raise ValueError(_feature_correction(feature, result))
                result = {'api_version': result['api_version'], 'features': rows}
            return {'action': action, 'result': result, 'receipt_path': str(directory / f'{action}.json')}
        if action == 'upload':
            source = (workspace / args['source_path']).resolve()
            if not source.is_relative_to(workspace.resolve()) or not source.is_file():
                raise ValueError('Upload source must be a saved file inside this conversation workspace')
            if args.get('asset_id'):
                resources.require('asset', args['asset_id'])
            warnings = []
            if resources.access is not None:
                from capabilities.isaac_sim.upload_access import snapshot_upload
                from capabilities.isaac_sim.capture_receipts import certified_package_digest
                certified_digest = None

                def certify(snapshot):
                    nonlocal certified_digest
                    reference = args.get('request')
                    if reference == {}:
                        reference = None
                    if reference is not None or re.fullmatch(r'evidence_[0-9a-f]{8}_scene\.usdz', source.name):
                        certified_digest = certified_package_digest(snapshot, reference, capture_store, client.endpoint)
                    return certified_digest is not None

                with snapshot_upload(source, args.get('relative_path'), warnings=warnings,
                                     certified_package=certify) as snapshot:
                    asset = client.upload(snapshot, asset_id=args.get('asset_id', ''),
                                          relative_path=args.get('relative_path') or source.name,
                                          **({'sha256': certified_digest} if certified_digest else {}))
            else:
                asset = client.upload(source, asset_id=args.get('asset_id', ''), relative_path=args.get('relative_path'))
            resources.remember('asset', asset['asset_id'], origin='upload')
            if resources.access is not None:
                from capabilities.scene_library.trajectory_lineage import remember_upload
                remember_upload(resources, asset)
            return {'action': action, 'asset': asset,
                    **({'warnings': warnings} if warnings else {})}
        opens_scene = action == 'open_scene' or (
            action == 'invoke' and feature == 'benchforge.open_scene'
        )
        if opens_scene or action in ('submit', 'invoke'):
            if opens_scene:
                if resources.access is None:
                    raise PermissionError('Opening an accepted scene requires the original conversation scope')
                action = 'open_scene'
            owners = NativeJobs(workspace)
            key = args.get('request_id')
            context = args.get('_dsh_context') or {}
            if not key:
                if not context.get('session_id') or not context.get('call_id'):
                    raise ValueError('Supply a stable request_id for calls outside DSH')
                key = context['session_id'] + ':' + context['call_id']
            payload = args.get('request', {})
            placement = None
            if opens_scene and 'placement' in payload:
                placement = payload['placement']
                if placement not in ('sensor_history', 'retained_interaction', 'retained_control'):
                    raise ValueError('Unsupported open-scene capability placement')
                payload = {key: value for key, value in payload.items() if key != 'placement'}
            if action == 'invoke':
                payload = {'feature_id': feature, 'arguments': payload}
            if 'request_id' in payload:
                raise ValueError('request_id belongs at the tool request root')
            if not opens_scene:
                resources.check(payload, feature=action == 'invoke')
            previous = (None if opens_scene else
                        _legacy_submission(workspace, key, payload, action == 'invoke', client, owners, session))
            if previous:
                job, receipt = previous
                return {'action': action, 'job': document(job), 'receipt_path': str(receipt),
                        'next_action': 'wait', 'accepted_is_complete': False}
            identity = hashlib.sha256((session + '\0' + key).encode()).hexdigest()
            receipt_root = workspace / '.benchforge' / 'isaac_sim' / identity
            with persistent_outputs(receipt_root, config, kind='native-requests') as private:
                if opens_scene:
                    from capabilities.isaac_sim.capture_receipts import accepted_package
                    from capabilities.scene_library.trajectory_lineage import remember_upload

                    package, digest = accepted_package(payload, capture_store, client.endpoint)
                    upload_receipt = private / 'accepted_scene_upload.json'
                    source = {**payload, 'sha256': digest,
                              **({'placement': placement} if placement is not None else {})}
                    if upload_receipt.is_file():
                        saved = json.loads(upload_receipt.read_bytes())
                        if saved['source'] != source:
                            raise ValueError('Accepted scene changed; use a new request_id')
                        asset = saved['asset']
                    else:
                        from capabilities.isaac_sim.accepted_scene_upload import upload_scene_package
                        asset = upload_scene_package(client, resources, package, digest)
                        write_json(upload_receipt, {'source': source, 'asset': asset})
                    resources.remember('asset', asset['asset_id'], origin='accepted_scene')
                    remember_upload(resources, asset)
                    payload = {'extension': {'operation': 'asset.import', 'arguments': {
                        'source': {key: asset[key] for key in ('asset_id', 'relative_path')},
                        'path': '/World/Scene',
                    }}}
                    resources.check(payload)
                # The directory may change across deployments; native identity
                # remains derived from the stable workspace/session/key.
                requests = DurableTasks(client, private.parent,
                                        str(workspace.resolve()) + '\0' + session)
                job = requests.submit(identity, payload, feature=action == 'invoke',
                                      **({'placement': placement} if placement is not None else {}))
                owners.remember(client.endpoint, job, session)
                resources.observe(document(job))
                return {'action': action, 'job': job_summary(document(job)) if compact else document(job),
                        'receipt_path': str(logical_path(requests.directory / identity / 'receipt.json')),
                        'next_action': 'wait', 'accepted_is_complete': False}
        if action in ('status', 'wait', 'cancel', 'download'):
            owners = NativeJobs(workspace)
            job_id = args['job_id']
            try:
                request_id = owners.require(client.endpoint, job_id, session)
            except PermissionError:
                if action == 'status' and resources.access is not None and capture_store is not None:
                    from capabilities.isaac_sim.capture_receipts import retained_status
                    result = retained_status(capture_store, workspace, job_id, client.endpoint, args.get('operation_id') or None)
                    if result:
                        write_json(directory / 'job.json', result['job'])
                        return {**result, 'receipt_path': str(directory / 'job.json')}
                raise
            observed = client.get(job_id)
            if observed.request_id != request_id:
                raise PermissionError('Native job request identity changed')
            job = observed
            if action == 'cancel':
                try:
                    job = client.cancel(job_id)
                except grpc.RpcError as error:
                    if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
                        raise
                    # The job can leave the queue between get and cancel.
                    job = client.get(job_id)
            if action == 'wait':
                timeout = args.get('timeout_seconds', 30)
                if type(timeout) not in (int, float) or not 0 < timeout <= 60:
                    raise ValueError('A tool observation waits for 0..60 seconds; it never resubmits')
                try:
                    job = client.wait(job, timeout=timeout)
                except (RemoteJobFailed, TimeoutError):
                    job = client.get(job_id)
            if job.request_id != request_id:
                raise PermissionError('Native job request identity changed')
            result = {'action': action, 'job': document(job)}
            resources.observe(result['job'])
            if action == 'cancel':
                result['cancelled'] = job.state == pb.CANCELLED
            if job.state in (pb.RUNNING, pb.QUEUED) and action != 'download':
                result.update(next_action='wait', accepted_is_complete=False,
                              wait_request={'action': 'wait', 'job_id': job_id, 'timeout_seconds': 60},
                              recovery_hint='This Isaac job is still active. A wait timeout ends only the '
                                            'observation. Use the same job_id with benchforge_isaac_sim. '
                                            'A single view may take multiple waits. Avoid resubmitting the same capture.')
            if (action in ('status', 'wait') and job.state == pb.FAILED
                    and job.operation == 'extension.extended.scene.capture'
                    and job.failure.message == 'a perspective USD camera is required'):
                result['recovery_hint'] = (
                    'For a scene preview, reuse the saved SceneProgram and its existing cameras with '
                    'benchforge_capture(scene_program_path=...). For capture in this native session, '
                    'look up extension.extended.scene.inspect and extension.extended.scene.capture '
                    'with benchforge_isaac_sim(action="guide", operation=...). Use extended.scene.inspect '
                    'with the same session_id and put the exact paths of perspective Camera prims from '
                    'the inspection into cameras. If none exist, add or import a perspective USD camera '
                    'using the operations supported by the live guide, then inspect again. Submit '
                    'the corrected native capture with a new request_id.')
            if action == 'download':
                if job.state != pb.SUCCEEDED:
                    raise ValueError('Only a succeeded native job can publish artifacts')
                # Downloads belong to the current private output stage and are
                # published with its receipt after the complete operation.
                destination = safe_path(directory / 'artifacts', job_id)
                result['files'] = client.download(job, destination)
                # The native operation establishes what was produced; filenames
                # such as dataset.zip do not establish a question-generation stage.
                stage = {'extension.world.collect': 'S3', 'extension.scene.capture': 'S2',
                         'extension.scene.export': 'S2', 'extension.extended.world.collect': 'S3',
                         'extension.extended.scene.capture': 'S2',
                         'extension.extended.scene.export': 'S2'}.get(job.operation)
                result['artifacts'] = [{'path': item['source_path'], 'title': 'Isaac Sim · ' + item['name'],
                                        **({'stage': stage} if stage else {})}
                                       for item in result['files']]
            write_json(directory / 'job.json', result['job'])
            result['receipt_path'] = str(directory / 'job.json')
            if compact:
                result['job'] = job_summary(result['job'])
            return result
        raise ValueError('Unknown Isaac Sim action')
    except grpc.RpcError as error:
        if action != 'invoke' or error.code() != grpc.StatusCode.UNIMPLEMENTED:
            raise
        try:
            catalog = document(client.call('GetApiCatalog', timeout=5))
        except grpc.RpcError:
            catalog = {}
        raise ValueError(_feature_correction(feature, catalog)) from error
    finally:
        client.close()
