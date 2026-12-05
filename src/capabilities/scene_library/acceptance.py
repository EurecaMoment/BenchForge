"""Read production acceptance from the service's task record, never a task copy."""
import json
from pathlib import Path
import re

from capabilities.scene_library.source_policy import scene_design_parser
from capabilities.scene_library.episodes import native_episodes
from capabilities.scene_library.retained_frames import certified_frames
from capabilities.scene_library.registered_episode_receipts import registered_native_episodes
from service_access.access_scope import access_context, current_access
from service_access.task_access import task_access
from service_access.resource_files import read_owned_resource


# 验证服务任务快照与冻结采集证据，返回规范的场景采集身份。
def verified_scene(root, task, *, declaration_owner=None):
    """Validate a service task snapshot and return its canonical capture identity."""
    task_id, revision = task['id'], task['unit']['revision']
    review = (task.get('result') or {}).get('scene_review') or {}
    receipt = review.get('production_acceptance') or {}
    if (task['state'] != 'SUCCEEDED' or review.get('passed') is not True
            or receipt.get('passed') is not True or receipt.get('enforced') is not True):
        raise ValueError('Scene has no completed service acceptance: ' + task_id)
    root = Path(root).resolve()
    directory = root / task_id / f'revision_{revision}'
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise ValueError('Accepted scene must remain in its service artifact directory')
    for name in ('program.json', 'capture/report.json', 'capture/evidence.json'):
        file = directory / name
        if (not file.is_file() or file.resolve() != file
                or receipt.get('evidence_versions', {}).get(name)
                != [file.stat().st_size, file.stat().st_mtime_ns]):
            raise ValueError('Service-accepted evidence changed; recapture and review: ' + name)
    for name, version in receipt.get('evidence_versions', {}).items():
        relative = Path(name)
        file = directory / relative
        if (relative.is_absolute() or '..' in relative.parts or file.is_symlink()
                or not file.is_file() or file.resolve() != file
                or version != [file.stat().st_size, file.stat().st_mtime_ns]):
            raise ValueError('Service-accepted artifact changed; recapture and review: ' + name)
    for declaration in (receipt.get('geometry_exception'), receipt.get('scene_brief')):
        if not declaration:
            continue
        if declaration_owner is None:
            current = scene_design_parser().plan_declaration_current(declaration)
        else:
            # Only translate the registered workspace prefix after a host storage migration.
            origin = Path(declaration_owner.root_path)
            relative = Path(declaration['plan_path']).relative_to(origin)
            with access_context(declaration_owner):
                current = scene_design_parser().plan_declaration_current(
                    {**declaration, 'plan_path': str(origin.resolve() / relative)})
        if not current:
            raise ValueError('Service-accepted scene design changed; recapture and review')
    for name, version in receipt.get('mesh_versions', {}).items():
        file = Path(name)
        if not file.is_file() or version != [file.stat().st_size, file.stat().st_mtime_ns]:
            raise ValueError('Service-accepted mesh changed; recapture and review')
    brief = receipt.get('scene_brief') or {}
    metadata = {'plan_path', 'plan_version', 'authority', 'iteration_rule'}
    return {
        'task_id': task_id, 'run_id': task_id.split('.')[0], 'revision': revision, 'state': 'accepted',
        'scene_id': receipt.get('scene_id'), 'scene_group_id': 'scene-v1:' + task_id,
        'capture_token': receipt.get('capture_token'), 'source_directory': str(directory),
        'split': task['unit'].get('intent', {}).get('split'),
        'scene_design': {key: value for key, value in brief.items() if key not in metadata},
        'plan_path': brief.get('plan_path'),
        'native_episodes': native_episodes(directory, receipt),
        'artifacts': [str(directory / name) for name in receipt['evidence_versions']],
        'authority': 'production-service-task-record',
    }


# 按明确任务和修订引用加载场景，逐项验证服务验收后返回可信快照。
def accepted_scenes(store, sources):
    if not isinstance(sources, list) or not 1 <= len(sources) <= 1000:
        raise ValueError('scene_sources must contain 1..1000 task_id/revision references')
    snapshots, receipts = {}, []
    for source in sources:
        task_id = source.get('task_id') if isinstance(source, dict) else None
        revision = source.get('revision') if isinstance(source, dict) else None
        if not isinstance(task_id, str) or not re.fullmatch(r'sf_[A-Za-z0-9_-]+\.scene\d+', task_id):
            raise ValueError('Production scenes require a service-issued task_id; local labels are not acceptance')
        if type(revision) is not int or revision < 0:
            raise ValueError('Production scenes require an explicit nonnegative revision')
        run_id = task_id.split('.')[0]
        if ('retained_frames' in source or 'native_episode_ids' in source) and current_access() is not None:
            task_access(store.repo.engine, task_id)
        if run_id not in snapshots:
            snapshots[run_id] = store.snapshot(run_id)
        task = next((row for row in snapshots[run_id]['tasks'] if row['id'] == task_id), None)
        if task is None or task['unit']['revision'] != revision:
            raise ValueError('Scene revision is missing or superseded: ' + task_id)
        declaration_owner = None
        caller = current_access()
        task_session = (task['unit'].get('run_context') or {}).get('session_id')
        if caller and task_session and task_session != caller.scope.session_id:
            path = Path(caller.root_path) / 'scene-library' / 'selections' / (caller.scope.session_id + '.json')
            try:
                raw, _ = read_owned_resource(path, limit=2 * 1024 * 1024)
                selection = json.loads(raw)
            except FileNotFoundError:
                selection = {}
            if (selection.get('session_id') == caller.scope.session_id and
                    any(row.get('id') == task_id and row.get('revision') == revision
                        for row in selection.get('selected', []))):
                # Check the producer's frozen declaration in its own workspace only for selected receipts.
                with access_context(None):
                    owner = task_access(store.repo.engine, task_id)
                if owner and (owner.scope.host_id, owner.scope.owner_id) == (caller.scope.host_id, caller.scope.owner_id):
                    declaration_owner = owner
        scene = verified_scene(store.root, task, declaration_owner=declaration_owner)
        episode_ids = source.get('native_episode_ids', [])
        if not isinstance(episode_ids, list) or not all(isinstance(x, str) and x for x in episode_ids):
            raise ValueError('Native episode references must be a list of IDs')
        original_ids = {episode['id'] for episode in scene['native_episodes']}
        registered_ids = [x for x in dict.fromkeys(episode_ids)
                          if x not in original_ids and re.fullmatch(r'trajectory-[0-9a-f]{32}', x)]
        registered = registered_native_episodes(scene, registered_ids) if registered_ids else []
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
            scene['retained_frames'] = certified_frames(scene, standalone) if standalone else []
            scene['retained_frames'].extend(episode_frames[key] for ref in refs
                                            if (key := (ref['batch_id'], ref['job_id'], ref['view_id'])) in episode_frames)
        receipts.append(scene)
    return {'schema': 'benchforge.accepted-scenes/v1', 'state': 'completed', 'scenes': receipts}
