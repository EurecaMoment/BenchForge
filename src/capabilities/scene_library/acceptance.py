"""Read production acceptance from the service's task record, never a task copy."""
import json
from pathlib import Path
import re

from capabilities.scene_authoring.contracts.layout_identity import committed_layout_identity
from capabilities.scene_authoring.validation.program import is_auxiliary_scene_object
from capabilities.scene_library.source_policy import scene_design_parser
from capabilities.scene_library.episodes import native_episodes
from capabilities.scene_library.inventory import PROFILE_SCHEMA, scene_inventory
from capabilities.scene_library.operation_access import (
    NATIVE_OPERATIONS, SceneGrant, collection_parent, operation_access, reader_key, require_operations,
)
from capabilities.scene_library.retained_frames import certified_frames
from capabilities.scene_library.registered_episode_receipts import registered_native_episodes
from service_access.access_scope import access_context, current_access
from service_access.task_access import task_access
from service_access.resource_files import read_owned_resource


class AuxiliarySceneError(ValueError):
    """An old capture contains authoring aids and needs a clean revision."""


def production_acceptance(task):
    review = (task.get('result') or {}).get('scene_review') or {}
    receipt = review.get('production_acceptance') or {}
    if (task['state'] != 'SUCCEEDED' or review.get('passed') is not True
            or receipt.get('passed') is not True or receipt.get('enforced') is not True):
        raise ValueError('Scene has no completed service acceptance: ' + task['id'])
    return receipt


# Validate service task snapshots and frozen collection evidence, returning canonical scene collection identities.
def verified_scene(root, task, *, declaration_owner=None):
    """Validate a service task snapshot and return its canonical capture identity."""
    task_id, revision = task['id'], task['unit']['revision']
    receipt = production_acceptance(task)
    root = Path(root).resolve()
    directory = root / task_id / f'revision_{revision}'
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise ValueError('Accepted scene must remain in its service artifact directory')
    from capabilities.scene_authoring.validation.evidence_versions import verify_published_artifacts

    verify_published_artifacts(directory, receipt.get('evidence_versions'), receipt.get('artifact_integrity'))
    from capabilities.scene_library.settled_export import settled_export

    export = settled_export(directory, receipt)
    artifacts = [str(directory / name) for name in receipt['evidence_versions']]
    if export:
        artifacts.append(export['file'])
    # The service acceptance contains the frozen brief, geometry declarations
    # and native measurements. Original authoring workspaces are mutable.
    brief = receipt.get('scene_brief') or {}
    layout = receipt.get('layout_identity')
    program = json.loads((directory / 'program.json').read_text(encoding='utf-8'))
    auxiliary = [obj.get('id', '<unnamed>') for obj in program.get('objects', []) if is_auxiliary_scene_object(obj)]
    if auxiliary:
        raise AuxiliarySceneError('Scene contains auxiliary geometry. Revise and recapture: ' + ', '.join(auxiliary))
    source_receipt = receipt.get('scene_source_receipt') or {}
    inventory = receipt.get('inventory') or {}
    # A legacy backfill lives outside the immutable acceptance and is bound to its capture.
    if not inventory:
        cached = task['result']['scene_review'].get('catalog_inventory') or {}
        if (receipt.get('capture_token') and cached.get('capture_token') == receipt['capture_token']
                and cached.get('revision') == revision):
            inventory = cached.get('profile') or {}
    needs_inventory = inventory.get('schema') != PROFILE_SCHEMA and 'capture/evidence.json' in receipt['evidence_versions']
    if layout is None or needs_inventory:
        evidence = json.loads((directory / 'capture/evidence.json').read_text(encoding='utf-8'))
    if needs_inventory:
        inventory = scene_inventory(program, evidence, receipt)
    if layout is None:
        layout = committed_layout_identity(root, directory, program, evidence, brief, source_receipt, legacy=True)
    metadata = {'plan_path', 'plan_version', 'authority', 'iteration_rule', 'object_bindings'}
    return {
        'task_id': task_id, 'run_id': task_id.split('.')[0], 'revision': revision, 'state': 'accepted',
        'scene_id': receipt.get('scene_id'), 'scene_group_id': 'scene-v1:' + task_id,
        'inventory': inventory,
        **layout,
        'capture_token': receipt.get('capture_token'), 'source_directory': str(directory),
        'scene_design': scene_design_parser().bind_brief_objects(
            {key: value for key, value in brief.items() if key not in metadata},
            {value: key for key, value in (brief.get('object_bindings') or {}).items()},
        ),
        'plan_path': brief.get('plan_path'),
        'plan_family': source_receipt.get('plan_family'),
        **({'capture_plan_family': source_receipt['capture_plan_family']}
           if receipt.get('review_amendment') and source_receipt.get('status') == 'verified'
           and source_receipt.get('capture_plan_family') else {}),
        'native_episodes': native_episodes(directory, receipt),
        'artifacts': artifacts,
        **({'verified_export': export} if export else {}),
        'authority': 'production-service-task-record',
    }


def _historical_task(store, task, revision):
    """Recover a previously certified revision from service-owned database records."""
    from sqlalchemy import select
    from database.schema import events, production_scene_versions

    task_id = task['id']
    caller = current_access()
    namespaces = set()
    if caller:
        namespaces.update(caller.scope.ledger_namespaces)
    source_workspace = (task['unit'].get('run_context') or {}).get('workspace_id')
    if source_workspace:
        namespaces.add(source_workspace)
    with store.repo.engine.connect() as connection:
        saved = connection.execute(select(events.c.payload).where(
            events.c.run_id == task_id.split('.')[0],
            events.c.work_item_id == task_id,
            events.c.event == 'benchforge.scene_accepted',
            events.c.payload['revision'].as_integer() == revision,
        ).order_by(events.c.id.desc()).limit(1)).scalar_one_or_none()
        if saved:
            return {**task, 'state': 'SUCCEEDED', 'unit': saved['unit'],
                    'result': {'scene_review': {'passed': True, 'production_acceptance': saved['acceptance']}}}
        # Before acceptance events were introduced, completed production reads
        # stored the same trusted acceptance in the version graph.
        saved = connection.execute(select(production_scene_versions.c.acceptance).where(
            production_scene_versions.c.workspace_id.in_(namespaces),
            production_scene_versions.c.task_id == task_id,
            production_scene_versions.c.revision == revision,
        ).order_by(production_scene_versions.c.created_at).limit(1)).scalar_one_or_none()
    if saved:
        return {**task, 'state': 'SUCCEEDED', 'unit': {**task['unit'], 'revision': revision},
                'result': {'scene_review': {'passed': True, 'production_acceptance': saved}}}
    raise ValueError('No service acceptance is recorded for the requested scene revision: ' + task_id)


def scene_acceptance_read_grants(rows, operation_grants=None):
    """Compile explicit server-side grants for one accepted revision and reader."""
    from database.access import identifier
    from capabilities.scene_library.registered_episode_receipts import ID_PATTERN

    fields = ('source_host_id', 'source_owner_id', 'reader_host_id', 'reader_owner_id',
              'reader_session_id', 'reader_workspace_id', 'task_id', 'revision')
    required = set(fields)
    if not isinstance(rows, list):
        raise ValueError('scene_acceptance_read_grants must be a list')
    grants = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) not in (required, required | {'registered_episodes'}):
            raise ValueError('Each scene acceptance grant requires an exact source and reader binding')
        for field in fields[:-2]:
            identifier(row[field])
        if (not isinstance(row['task_id'], str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', row['task_id'])
                or type(row['revision']) is not int or row['revision'] < 0):
            raise ValueError('Scene acceptance grants require an exact task and revision')
        key = tuple(row[field] for field in fields)
        episodes = row.get('registered_episodes', {})
        if key in grants or not isinstance(episodes, dict):
            raise ValueError('Scene acceptance grants must be unique and specify an episode map')
        allowed = {}
        for episode_id, owner in episodes.items():
            if (not isinstance(episode_id, str) or not re.fullmatch(ID_PATTERN, episode_id)
                    or not isinstance(owner, list) or len(owner) not in (4, 6)
                    or (owner[0], owner[3]) != (row['source_host_id'], row['source_owner_id'])):
                raise ValueError('Episode grants require the exact owner in the source library')
            for field in owner[:4]:
                identifier(field)
            if len(owner) == 6 and any(type(epoch) is not int or epoch < 1 for epoch in owner[4:]):
                raise ValueError('Invalid episode owner generation')
            allowed[episode_id] = tuple(owner)
        grants[key] = SceneGrant(allowed)
    if operation_grants is None:
        return grants
    if not isinstance(operation_grants, list):
        raise ValueError('scene_operation_grants must be a list')
    for row in operation_grants:
        if not isinstance(row, dict) or set(row) - {'delegate_collection'} != required | {'operations'}:
            raise ValueError('Native scene operations require an exact acceptance grant')
        operations = row['operations']
        delegate = row.get('delegate_collection', False)
        if (not isinstance(operations, list) or not operations or type(delegate) is not bool
                or any(not isinstance(op, str) or op not in NATIVE_OPERATIONS for op in operations)
                or len(set(operations)) != len(operations)):
            raise ValueError('Unsupported or duplicate native scene operation')
        if any(not isinstance(row[name], str) for name in fields[:-1]) or type(row['revision']) is not int:
            raise ValueError('Native scene operations require an exact reader and revision')
        key = tuple(row[field] for field in fields)
        if key not in grants or grants[key].operations:
            raise ValueError('Native scene operations require one matching acceptance grant')
        grants[key] = SceneGrant(grants[key].episodes, frozenset(operations), delegate)
    return grants


def bind_scene_access(store, config):
    """Install the same policy on CLI and HTTP stores, once per service instance."""
    from service_access.configuration import isaac_config, isaac_endpoint, isaac_unified_settings

    store.scene_grants = scene_acceptance_read_grants(
        config.get('scene_acceptance_read_grants', []), config.get('scene_operation_grants'))
    try:
        settings = isaac_unified_settings(isaac_config(config))
        store.scene_endpoint = isaac_endpoint(settings.get('grpc', {}))
    except ValueError:
        store.scene_endpoint = None
    return store


def selected_scene_pins(caller):
    """Read the caller's exact pins. Every use still requires service acceptance."""
    path = Path(caller.root_path) / 'scene-library' / 'selections' / (caller.scope.session_id + '.json')
    try:
        raw, _ = read_owned_resource(path, limit=2 * 1024 * 1024)
        selection = json.loads(raw)
    except FileNotFoundError:
        return set()
    if not isinstance(selection, dict) or selection.get('session_id') != caller.scope.session_id:
        return set()
    pins = selection.get('selected')
    if not isinstance(pins, list):
        return set()
    return {(row['id'], row['revision']) for row in pins
            if isinstance(row, dict) and isinstance(row.get('id'), str)
            and type(row.get('revision')) is int and row['revision'] >= 0}


def selected_revisions(caller, task_id):
    return {revision for name, revision in selected_scene_pins(caller) if name == task_id}


def _scene_grant(store, grants, producer, caller, task_id, revision):
    scope = producer.scope
    reader = caller.scope
    if (scope.host_id, scope.owner_id) == (reader.host_id, reader.owner_id):
        return None
    if caller.scene_assignment:
        raise PermissionError('A scene worker may only access its assigned capture')
    key = reader_key(scope, reader, task_id, revision)
    if key in grants:
        return grants[key]
    if caller.parent_session_id and not caller.template_review and grants:
        parent = collection_parent(store.repo.engine, caller)
        if parent:
            delegated = grants.get(reader_key(scope, parent.scope, task_id, revision))
            if delegated and delegated.delegate_collection:
                # The selection belongs to the verified direct parent. Only
                # check this exact pin, then return to the worker's scope.
                with access_context(parent):
                    selected = revision in selected_revisions(parent, task_id)
                if not selected:
                    raise PermissionError('The scene revision is no longer selected by the parent')
                # Grant a fresh execution in the worker's own scope. Its parent
                # retains sole access to the parent's pre-authorized episodes.
                return SceneGrant({}, delegated.operations)
    raise PermissionError('Selected scene is unavailable in this shared library')


def _declaration_owner(store, task, receipt, read_grants):
    caller = current_access()
    if caller is None:
        return None, None
    unit = task['unit']
    task_session = (unit.get('run_context') or {}).get('session_id')
    assignment = unit.get('scene_assignment')
    brief = receipt.get('scene_brief') or {}
    amendment = receipt.get('review_amendment')
    plan_path = brief.get('plan_path')
    if amendment and amendment == unit.get('review_amendment') and amendment['brief'] == brief:
        plan_path = amendment['capture_plan_path']
    if assignment and caller.scope.session_id in (task_session, assignment['parent_session_id']):
        from service_access.scene_delegation import assignment_owner, check_assignment

        with access_context(None):
            worker = task_access(store.repo.engine, task['id'])
        owner = assignment_owner(store.repo.engine, worker)
        if caller.scope not in (owner.scope, worker.scope):
            raise PermissionError('Delegated scene belongs to another plan owner')
        check_assignment(worker, plan_path, brief.get('id'))
        return owner, None
    if task_session and task_session != caller.scope.session_id:
        if unit['revision'] not in selected_revisions(caller, task['id']):
            raise PermissionError('Scene is unavailable in this conversation: select its accepted revision in the shared library')
        with access_context(None):
            producer = task_access(store.repo.engine, task['id'])
        if producer is None:
            raise PermissionError('Selected scene is unavailable in this shared library')
        grant = _scene_grant(store, read_grants, producer, caller, task['id'], unit['revision'])
        if assignment:
            from service_access.scene_delegation import assignment_owner, check_assignment

            check_assignment(producer, plan_path, brief.get('id'))
            producer = assignment_owner(store.repo.engine, producer)
        return producer, grant
    task_access(store.repo.engine, task['id'])
    return None, None


def _resolve_scene(store, task_id, revision, *, snapshots=None, read_grants=None, required_operations=()):
    if (not isinstance(task_id, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task_id)
            or type(revision) is not int or revision < 0):
        raise ValueError('An explicit service task and nonnegative scene revision are required')
    snapshots = {} if snapshots is None else snapshots
    run_id = task_id.split('.')[0]
    if run_id not in snapshots:
        snapshots[run_id] = store.snapshot(run_id)
    task = next((row for row in snapshots[run_id]['tasks'] if row['id'] == task_id), None)
    if task is None or revision > task['unit']['revision']:
        raise ValueError('Scene revision is missing: ' + task_id)
    if revision < task['unit']['revision']:
        task = _historical_task(store, task, revision)
    receipt = production_acceptance(task)
    if read_grants is None:
        read_grants = getattr(store, 'scene_grants', {})
    owner, grant = _declaration_owner(store, task, receipt, read_grants)
    scene = verified_scene(store.root, task, declaration_owner=owner)
    scene['operation_access'] = operation_access(store, scene, grant)
    require_operations(scene, required_operations)
    return scene, task, owner, grant


def accepted_scene_source(store, task_id, revision, *, snapshots=None, read_grants=None, required_operations=()):
    """Resolve one authorized, frozen scene without granting access to its run."""
    scene, task, owner, _ = _resolve_scene(store, task_id, revision, snapshots=snapshots,
                                          read_grants=read_grants, required_operations=required_operations)
    return scene, task, owner


# Load scenarios by explicit task and revision reference, validate service acceptance item-by-item, and return a trusted snapshot.
def _camera_inventory(scene, exclude, **authority):
    """List only replayable recordings within the same authorized scene scope."""
    root = Path(scene['source_directory']) / 'registered_trajectories'
    if not root.is_dir() or root.resolve() != root:
        return []
    recordings = []
    budget = 512
    for folder in sorted(root.iterdir(), key=lambda p: p.name)[:256]:
        if folder.name in exclude or not re.fullmatch(r'trajectory-[0-9a-f]{32}', folder.name):
            continue
        try:
            episode, = registered_native_episodes(scene, [folder.name], **authority)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            continue
        frames = episode.get('frames', [])
        if (episode.get('action') != 'record_trajectory' or not episode.get('succeeded')
                or episode.get('camera_observation_sequence') or not 2 <= len(frames) <= budget):
            continue
        recordings.append({key: episode[key] for key in ('id', 'path', 'version', 'dt', 'succeeded')})
        recordings[-1]['frames'] = [{key: frame[key] for key in ('batch_id', 'job_id', 'view_id')}
                                   for frame in frames]
        budget -= len(frames)
        if budget < 2:
            break
    return recordings


def accepted_scenes(store, sources, *, read_grants=None, required_operations=()):
    if not isinstance(sources, list) or not 1 <= len(sources) <= 1000:
        raise ValueError('scene_sources must contain 1..1000 task_id/revision references')
    snapshots, receipts, registrations = {}, [], {}
    for source in sources:
        task_id = source.get('task_id') if isinstance(source, dict) else None
        revision = source.get('revision') if isinstance(source, dict) else None
        if isinstance(task_id, str) and task_id.startswith('pw1.'):
            from capabilities.scene_library.program_scenes import program_scene
            from capabilities.scene_library.capability_catalog import register_program_scene

            caller = current_access()
            if caller and caller.scene_assignment:
                raise PermissionError('A scene worker may only access its assigned capture')
            if required_operations or set(source) != {'task_id', 'revision'}:
                raise ValueError('Program scenes cannot claim external frames or native trajectories')
            scene = program_scene(store.root, task_id, revision)
            scene['operation_access'] = {'available': ['read'], 'authorized': ['read']}
            engine = getattr(getattr(store, 'repo', None), 'engine', None)
            if caller and engine is not None:
                scene = register_program_scene(scene, caller,
                    database_url=engine.url.render_as_string(hide_password=False))
            receipts.append(scene)
            continue
        if not isinstance(task_id, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task_id):
            raise ValueError('Production scenes require a service-issued task_id; local labels are not acceptance')
        if type(revision) is not int or revision < 0:
            raise ValueError('Production scenes require an explicit nonnegative revision')
        scene, task, declaration_owner, grant = _resolve_scene(
            store, task_id, revision, snapshots=snapshots, read_grants=read_grants,
            required_operations=required_operations)
        caller = current_access()
        from capabilities.scene_library.capability_catalog import register_accepted_scene
        version_key = (task_id, revision)
        engine = getattr(getattr(store, 'repo', None), 'engine', None)
        if version_key not in registrations:
            graph_owner = declaration_owner if caller and caller.scene_assignment else caller
            registered = register_accepted_scene(
                scene, task, graph_owner if engine is not None else None,
                database_url=engine.url.render_as_string(hide_password=False) if engine is not None else None,
            )
            registrations[version_key] = {key: registered[key]
                                          for key in ('scene_version_id', 'capabilities', 'inventory') if key in registered}
        scene.update(registrations[version_key])
        episode_ids = source.get('native_episode_ids', [])
        if not isinstance(episode_ids, list) or not all(isinstance(x, str) and x for x in episode_ids):
            raise ValueError('Native episode references must be a list of IDs')
        original_ids = {episode['id'] for episode in scene['native_episodes']}
        registered_ids = [x for x in dict.fromkeys(episode_ids)
                          if x not in original_ids and re.fullmatch(r'trajectory-[0-9a-f]{32}', x)]
        allowed_owners = grant.episodes if grant is not None else None
        own_replay = grant is not None and 'replay' in grant.operations
        if grant is not None and not own_replay and not set(registered_ids) <= allowed_owners.keys():
            raise PermissionError('Registered trajectory is outside this scene acceptance grant')
        handoff = caller and not caller.scene_assignment and (
            grant is None or (own_replay and grant.delegate_collection))
        authority = dict(reader_owner=declaration_owner if grant is None else None,
                         allowed_owners=allowed_owners, allow_reader=own_replay,
                         handoff_engine=engine if handoff else None)
        registered = registered_native_episodes(scene, registered_ids, **authority) if registered_ids else []
        if source.get('discover_camera_recordings') is True and handoff and registered and grant is None:
            scene['camera_recordings'] = _camera_inventory(scene, set(registered_ids), **authority)
        scene['native_episodes'].extend(registered)
        if 'retained_frames' in source:
            refs = source['retained_frames']
            if not isinstance(refs, list) or any(
                    not isinstance(ref, dict) or set(ref) != {'batch_id', 'job_id', 'view_id'}
                    or not all(isinstance(value, str) and value for value in ref.values()) for ref in refs):
                raise ValueError('Retained frames require explicit batch_id, job_id and view_id')
            # An episode frame uses the episode ID as its batch. Resolve the full
            # (batch, job, view) tuple so identical view names cannot cross jobs.
            episode_frames = {(episode['id'], frame['job_id'], frame['view_id']):
                              {**frame, 'batch_id': episode['id']}
                              for episode in registered for frame in episode['frames']}
            standalone = [ref for ref in refs if ref['batch_id'] not in registered_ids]
            if grant is not None and standalone and not own_replay:
                raise PermissionError('Standalone frames are outside this scene acceptance grant')
            scene['retained_frames'] = certified_frames(
                scene, standalone, reader_owner=authority['reader_owner'],
                handoff_engine=authority['handoff_engine']) if standalone else []
            scene['retained_frames'].extend(episode_frames[key] for ref in refs
                                            if (key := (ref['batch_id'], ref['job_id'], ref['view_id'])) in episode_frames)
        receipts.append(scene)
    return {'schema': 'benchforge.accepted-scenes/v1', 'state': 'completed', 'scenes': receipts}
