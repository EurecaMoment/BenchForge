"""Bind native operations to a validated selection and its exact service grant."""
from dataclasses import dataclass

from service_access.access_scope import TrustedAccess


NATIVE_OPERATIONS = frozenset({'capture', 'execute', 'register', 'replay'})
TRAJECTORY_OPERATIONS = frozenset({'execute', 'register', 'replay'})


@dataclass(frozen=True)
class SceneGrant:
    episodes: dict
    operations: frozenset = frozenset()
    delegate_collection: bool = False


def reader_key(source, reader, task_id, revision):
    return (source.host_id, source.owner_id, reader.host_id, reader.owner_id,
            reader.session_id, reader.workspace_id, task_id, revision)


def collection_parent(engine, caller):
    """Resolve one Host-registered direct parent, with an active workspace."""
    from sqlalchemy import select
    from database.schema import workspace_sessions, workspaces
    from storage.access_identity import resolve_access_scope

    scope = caller.scope
    parent = resolve_access_scope(engine, host_id=scope.host_id, session_id=caller.parent_session_id,
                                  owner_id=scope.owner_id)
    with engine.connect() as connection:
        linked = select(workspace_sessions.c.session_id).where(
            workspace_sessions.c.parent_session_id == parent.session_id,
            workspace_sessions.c.host_id == scope.host_id,
            workspace_sessions.c.session_id == scope.session_id,
            workspace_sessions.c.workspace_id == scope.workspace_id,
        ).exists()
        root = connection.execute(select(workspaces.c.root_path).where(
            workspaces.c.workspace_id == parent.workspace_id,
            workspaces.c.state == 'active',
            linked,
        )).scalar_one_or_none()
    return TrustedAccess(parent, root) if root else None


class SceneOperationDenied(PermissionError):
    code = 'scene_operation_unavailable'

    def __init__(self, scene, missing):
        self.source = {key: scene[key] for key in ('task_id', 'revision')}
        self.missing = sorted(missing)
        access = scene['operation_access']
        self.dependencies = {op: access.get('missing', {}).get(op, 'operation_not_granted')
                             for op in self.missing}
        self.available = access['available']
        self.next_action = ('Use a compatible authorized revision or already registered observations. '
                            'Replan within the approved measurement and selection. Retry this operation '
                            'only after the source, capability or assigned executor changes.')
        super().__init__(f'{scene["task_id"]}@{scene["revision"]} lacks scene operations '
                         f'{", ".join(self.missing)}. {self.next_action}')

    def diagnostic(self):
        return {'code': self.code, **self.source, 'missing_operations': self.missing,
                'dependencies': self.dependencies, 'available': self.available,
                'retryable': False, 'next_action': self.next_action}


def operation_access(store, scene, grant):
    """A capability is an authorized route. The native receipt is still verified on use."""
    authorized = grant.operations if grant is not None else NATIVE_OPERATIONS
    available = set(authorized)
    dependencies = {}
    endpoint = getattr(store, 'scene_endpoint', None)
    if hasattr(store, 'scene_endpoint') and not endpoint:
        unavailable = available & {'capture', 'execute', 'register'}
        dependencies.update(dict.fromkeys(unavailable, 'configured_simulator_endpoint'))
        available.difference_update(unavailable)
    elif endpoint and available & {'capture', 'execute', 'register'}:
        from capabilities.isaac_sim.frozen_source import frozen_package, frozen_source

        required = {'capture', 'execute', 'register'}
        dependency = 'retained_native_capture'
        try:
            task_id, revision = scene['task_id'], scene['revision']
            attempt, _, identity = frozen_source(store.root, task_id, revision, endpoint)
            if identity['capture_token'] != scene['capture_token']:
                raise ValueError('Native source does not match the accepted capture')
            required = {'execute', 'register'}
            dependency = 'accepted_native_export'
            if available & required:
                frozen_package(store.root, task_id, revision, endpoint, attempt, identity, scene)
        except (OSError, KeyError, TypeError, ValueError, ImportError, AttributeError):
            dependencies.update(dict.fromkeys(available & required, dependency))
            available.difference_update(required)
    return {'authorized': sorted(authorized | {'read', 'project'}),
            'available': sorted(available | {'read', 'project'}),
            'missing': dependencies,
            'registered_episodes': sorted(grant.episodes) if grant is not None else []}


def require_operations(scene, required):
    missing = set(required) - set(scene['operation_access']['available'])
    if missing:
        raise SceneOperationDenied(scene, missing)


def missing_operations(scene, required):
    """Planning uses only confirmed gaps. Service execution always rechecks."""
    access = scene.get('operation_access')
    if not access:
        return []
    return sorted(set(required) - set(access['available']))


def can_supply_episode(scene):
    access = scene.get('operation_access') or {}
    return (not missing_operations(scene, TRAJECTORY_OPERATIONS)
            or bool(access.get('registered_episodes'))
            or any(episode.get('succeeded') is True for episode in scene.get('native_episodes', ())))
