"""Read atomically published private native observation episodes in their original scope."""
import json
from pathlib import Path
import re

from service_access.access_scope import current_access
from storage.files import safe_path


ID_PATTERN = r'trajectory-[0-9a-f]{32}'


def authored_camera_id(path):
    """Recover an authored SceneProgram camera ID from its retained USD prim."""
    match = re.search(r'/View(0|[1-9][0-9]*)$', path) if isinstance(path, str) else None
    return 'view_' + match[1] if match else None


def episode_owner():
    access = current_access()
    if access is None:
        raise PermissionError('A verified original conversation is required for a native trajectory')
    scope = access.scope
    return [scope.host_id, scope.session_id, scope.workspace_id, scope.owner_id]


def permits_evidence_owner(owner, reader_owner=None):
    """Compare an immutable owner to the current or explicitly authorized scene reader."""
    if not isinstance(owner, list) or len(owner) not in {4, 6}:
        return False
    host, session, workspace, account = owner[:4]
    caller = current_access()
    return any(
        (scope.host_id, scope.session_id, scope.owner_id) == (host, session, account)
        and workspace in {scope.workspace_id, *scope.ledger_namespaces}
        for access in (caller, reader_owner) if access is not None
        for scope in (access.scope,)
    )


def receipt_path(scene, identifier):
    if not isinstance(identifier, str) or not re.fullmatch(ID_PATTERN, identifier):
        raise ValueError('Invalid registered trajectory ID')
    root = Path(scene['source_directory']).resolve()
    episode_owner()
    if root.is_relative_to(Path(current_access().root_path).resolve()):
        raise PermissionError('Trajectory authority must be outside the writable workspace')
    return safe_path(root, 'registered_trajectories/' + identifier + '/episode.json')


class EpisodeHandoffDenied(PermissionError):
    code = 'native_episode_handoff_denied'


def _direct_child_episode_owners(engine):
    from sqlalchemy import select
    from database.schema import workspace_sessions, workspaces

    scope = current_access().scope
    with engine.connect() as connection:
        rows = connection.execute(select(
            workspace_sessions.c.session_id, workspaces.c.workspace_id, workspaces.c.legacy_namespace,
        ).join(workspaces, workspaces.c.workspace_id == workspace_sessions.c.workspace_id).where(
            workspace_sessions.c.host_id == scope.host_id,
            workspace_sessions.c.parent_session_id == scope.session_id,
            workspaces.c.owner_id == scope.owner_id, workspaces.c.state == 'active',
        ))
        return {(scope.host_id, session, namespace, scope.owner_id)
                for session, workspace, legacy in rows for namespace in (workspace, legacy) if namespace}


def registered_native_episodes(scene, episode_ids, *, reader_owner=None, allowed_owners=None, handoff_engine=None,
                               allow_reader=False):
    if not isinstance(episode_ids, list) or len(episode_ids) > 1000:
        raise ValueError('Expected a bounded list of registered episode IDs')
    result = []
    child_owners = None
    for identifier in episode_ids:
        path = receipt_path(scene, identifier)
        if not path.is_file():
            raise ValueError('No registered trajectory for this accepted revision: ' + identifier)
        doc = json.loads(path.read_bytes())
        owner = doc['owner']
        if allowed_owners is None or allow_reader and identifier not in allowed_owners:
            authorized = permits_evidence_owner(owner, reader_owner)
            if not authorized and handoff_engine is not None and isinstance(owner, list) and len(owner) in (4, 6):
                if child_owners is None:
                    child_owners = _direct_child_episode_owners(handoff_engine)
                authorized = tuple(owner[:4]) in child_owners
        else:
            authorized = isinstance(owner, list) and tuple(owner) == allowed_owners.get(identifier)
        if not authorized:
            raise EpisodeHandoffDenied(
                f'Native episode {identifier} for {scene["task_id"]} revision {scene["revision"]} '
                'belongs to another conversation scope; a verified collection-child handoff is required.')
        schema = doc.get('schema')
        if (schema not in {'benchforge.registered-native-trajectory/v1',
                           'benchforge.registered-native-trajectory/v2'} or doc['id'] != identifier
                or (doc['source_task_id'], doc['source_revision'], doc['capture_token'])
                != (scene['task_id'], scene['revision'], scene['capture_token'])):
            raise ValueError('Registered trajectory lineage differs from the accepted revision')
        if schema == 'benchforge.registered-native-trajectory/v2':
            _validate_artifact(path.parent, doc['event']['evidence'], 'event')
        for frame in doc['frames']:
            for artifact in [frame['rgb'], *frame['private_inputs'].values()]:
                _validate_artifact(path.parent, artifact, 'frame')
            frame['receipt_path'] = str(path)
        for sensor in doc.get('public_sensors', []):
            for filename, version in sensor['versions'].items():
                _validate_artifact(path.parent, {'path': filename, 'version': version}, 'public sensor')
            for source in sensor['sources']:
                if 'path' in source:
                    _validate_artifact(path.parent, source, 'sensor source')
        fields = {key: value for key, value in doc.items() if key not in {'schema', 'owner', 'trajectory'}}
        stat = path.stat()
        result.append({**fields, 'path': str(path), 'version': [stat.st_size, stat.st_mtime_ns]})
    return result


def _validate_artifact(root, artifact, kind):
    source = Path(artifact['path'])
    if not source.is_relative_to(root) or source.resolve() != source or not source.is_file():
        raise ValueError(f'Registered native {kind} changed after delivery')
    stat = source.stat()
    if [stat.st_size, stat.st_mtime_ns] != artifact['version']:
        raise ValueError(f'Registered native {kind} changed after delivery')
