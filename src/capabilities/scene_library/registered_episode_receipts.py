"""Read atomically published private native observation episodes in their original scope."""
import json
from pathlib import Path
import re

from service_access.access_scope import current_access
from storage.files import safe_path


ID_PATTERN = r'trajectory-[0-9a-f]{32}'


def episode_owner():
    access = current_access()
    if access is None:
        raise PermissionError('A verified original conversation is required for a native trajectory')
    scope = access.scope
    return [scope.host_id, scope.session_id, scope.workspace_id, scope.owner_id,
            scope.policy_epoch, scope.root_generation]


def receipt_path(scene, identifier):
    if not isinstance(identifier, str) or not re.fullmatch(ID_PATTERN, identifier):
        raise ValueError('Invalid registered trajectory ID')
    root = Path(scene['source_directory']).resolve()
    episode_owner()
    if root.is_relative_to(Path(current_access().root_path).resolve()):
        raise PermissionError('Trajectory authority must be outside the writable workspace')
    return safe_path(root, 'registered_trajectories/' + identifier + '/episode.json')


def registered_native_episodes(scene, episode_ids):
    if not isinstance(episode_ids, list) or len(episode_ids) > 1000:
        raise ValueError('Expected a bounded list of registered episode IDs')
    result = []
    for identifier in episode_ids:
        path = receipt_path(scene, identifier)
        if not path.is_file():
            raise ValueError('No registered trajectory for this accepted revision: ' + identifier)
        doc = json.loads(path.read_bytes())
        if doc['owner'] != episode_owner():
            raise PermissionError('Native episode belongs to another conversation scope')
        if (doc.get('schema') != 'benchforge.registered-native-trajectory/v1' or doc['id'] != identifier
                or (doc['source_task_id'], doc['source_revision'], doc['capture_token'])
                != (scene['task_id'], scene['revision'], scene['capture_token'])):
            raise ValueError('Registered trajectory lineage differs from the accepted revision')
        for frame in doc['frames']:
            for artifact in [frame['rgb'], *frame['private_inputs'].values()]:
                source = Path(artifact['path'])
                if (not source.is_relative_to(path.parent) or source.resolve() != source or not source.is_file()
                        or [source.stat().st_size, source.stat().st_mtime_ns] != artifact['version']):
                    raise ValueError('Registered native frame changed after delivery')
            frame['receipt_path'] = str(path)
        fields = {key: value for key, value in doc.items() if key not in {'schema', 'owner', 'trajectory'}}
        stat = path.stat()
        result.append({**fields, 'path': str(path), 'version': [stat.st_size, stat.st_mtime_ns]})
    return result
