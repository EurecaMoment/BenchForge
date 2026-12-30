"""Verify immutable native receipts for both capability discovery and execution."""
import json
from pathlib import Path
import re

from service_access.access_scope import current_access
from storage.files import safe_path


def _read(path):
    return json.loads(path.read_bytes())


def frozen_source(root, task_id, revision, endpoint):
    from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL

    directory = safe_path(root, task_id + '/revision_' + str(revision))
    report = _read(safe_path(directory, 'capture/report.json', must_exist=True))
    if (report.get('status'), report.get('mode'), report.get('protocol')) != ('captured', 'persistent_scene', PROTOCOL):
        raise ValueError('This revision has no published persistent scene capture')
    # A published revision names the exact attempt that produced it, including historical revisions.
    recorded = Path(report['native_receipts'])
    relative = '/'.join(recorded.parts[-3:])
    if not re.fullmatch(r'isaac_sim/attempt_[0-9]+/jobs', relative):
        raise ValueError('Invalid published native attempt reference')
    jobs = safe_path(directory, relative)
    expected_suffix = (task_id, f'revision_{revision}', *Path(relative).parts)
    if (not recorded.is_absolute() or recorded.parts[-len(expected_suffix):] != expected_suffix
            or not jobs.is_dir()):
        raise ValueError('Published native receipts belong to another revision')
    session = _read(safe_path(jobs.parent, 'session.json', must_exist=True))
    frozen = _read(safe_path(jobs.parent, 'capture.json', must_exist=True))
    token, identity = report['token'], report['session_id']
    if (not token or session.get('capture_token') != token or session.get('session_id') != identity
            or frozen.get('capture_token') != token):
        raise ValueError('Published capture and frozen session identities disagree')
    for key, op in (('settle', 'physics.step'), ('close', 'scene.close')):
        request = _read(safe_path(jobs, key + '/request.json', must_exist=True))
        receipt = _read(safe_path(jobs, key + '/receipt.json', must_exist=True))
        extension = request['payload']['extension']
        result = receipt['result']
        if (request['endpoint'] != endpoint or request['request_id'] != receipt['request_id']
                or receipt['state'] != 'SUCCEEDED' or receipt['operation'] != 'extension.' + op
                or extension['operation'] != op or extension['arguments']['session_id'] != identity
                or result['session_id'] != identity):
            raise ValueError('Published session does not match its successful native ' + key + ' receipt and endpoint')
        if key == 'settle':
            tick = result['physics_tick']
            if result['steps'] <= 0 or tick <= 0:
                raise ValueError('Retained source has not completed a physics step')
        elif extension['arguments'].get('delete') is not False or not result.get('closed') or not result.get('retained'):
            raise ValueError('Native source was not closed with its stage retained')
    scope = current_access().scope
    return jobs.parent, frozen['settings'], {'source_task_id': task_id, 'source_revision': revision,
        'capture_token': token, 'session_id': identity, 'physics_tick': tick, 'endpoint': endpoint,
        'owner': [scope.host_id, scope.session_id, scope.workspace_id, scope.owner_id,
                  scope.policy_epoch, scope.root_generation]}


def frozen_package(root, task_id, revision, endpoint, attempt, identity, scene):
    from capabilities.isaac_sim.recovery import published_export_directory

    published = safe_path(root, f'{task_id}/revision_{revision}/capture/scene.usdz', must_exist=True)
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
