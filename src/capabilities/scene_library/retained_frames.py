"""Read certified RGB identities from the retained service's private delivery receipts."""
from pathlib import Path
import re

from capabilities.scene_library.registered_episode_receipts import _direct_child_episode_owners, permits_evidence_owner
from service_access.access_scope import current_access
from storage.artifacts import read
from storage.files import safe_path


def _artifact(group, native, output, name, reference):
    if not reference.startswith('artifact://'):
        raise ValueError('Retained file is missing its native artifact identity')
    artifact = reference.removeprefix('artifact://')
    filename, size, digest = native['artifacts'][artifact]
    view = native['frame']['view_id']
    relative = output['files'][name]
    if relative != f'jobs/capture/views/{view}/artifacts/{artifact}/{filename}':
        raise ValueError('Retained artifact path disagrees with the native frame receipt')
    path = safe_path(group, relative, must_exist=True)
    if path.stat().st_size != size:
        raise ValueError('Retained artifact size changed after delivery')
    return {'path': str(path), 'size': size, 'sha256': digest}


def certified_frames(scene, requests, *, reader_owner=None, handoff_engine=None):
    access = current_access()
    if access is None:
        raise PermissionError('Retained observations require the original conversation scope')
    directory = Path(scene['source_directory'])
    if directory.resolve().is_relative_to(Path(access.root_path).resolve()):
        raise PermissionError('Retained delivery receipts require service-owned storage outside the conversation')
    report = read(directory / 'capture/report.json')
    recorded = Path(report.get('native_receipts', ''))
    relative = recorded.parts[-3:]
    if (not recorded.is_absolute() or len(relative) != 3
            or recorded.parts[-5:-3] != (scene['task_id'], f"revision_{scene['revision']}")):
        return []
    jobs = safe_path(directory, '/'.join(relative))
    if (not scene.get('capture_token') or report.get('token') != scene['capture_token']
            or not report.get('session_id') or jobs.parent.parent != directory / 'isaac_sim'
            or not re.fullmatch(r'attempt_[0-9]+', jobs.parent.name) or jobs.name != 'jobs'
            or jobs.resolve() != jobs):
        return []
    groups, results = {}, []
    children = None
    for claim in requests:
        batch, job, view = (claim[key] for key in ('batch_id', 'job_id', 'view_id'))
        if (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}', batch)
                or not re.fullmatch(r'view_[0-9]+', view)):
            continue
        for prefix in ('batch-', 'single-'):
            group = safe_path(jobs.parent, 'retained_views/' + prefix + batch)
            roster = safe_path(group, 'members.json')
            if not roster.is_file():
                continue
            if group not in groups:
                groups[group] = read(roster)['identity']
            identity = groups[group]
            owner = identity.get('owner')
            if not permits_evidence_owner(owner, reader_owner):
                if children is None and handoff_engine is not None:
                    children = _direct_child_episode_owners(handoff_engine)
                if not children or not isinstance(owner, list) or len(owner) not in (4, 6) or tuple(owner[:4]) not in children:
                    raise PermissionError('Retained observations belong to another conversation scope')
            lineage = {'source_task_id': scene['task_id'], 'source_revision': scene['revision'],
                       'capture_token': scene['capture_token'], 'session_id': report['session_id'], 'batch_id': batch}
            if any(identity.get(key) != value for key, value in lineage.items()):
                continue
            delivered = safe_path(group, 'delivered/' + view + '.json')
            if not delivered.is_file():
                continue
            saved = read(delivered)
            native, output = saved['native'], saved['output']
            frame = output['frame']
            if (native['job_id'] != job or native['frame']['view_id'] != view
                    or any(frame.get(key) != value for key, value in
                           {**lineage, 'job_id': job, 'view_id': view, 'physics_tick': identity['physics_tick']}.items())):
                continue
            rgb = _artifact(group, native, output, 'rgb.png', native['frame']['image'])
            annotations = native['frame'].get('annotations', {})
            inputs = {name: _artifact(group, native, output, name, annotations[key])
                      for name, key in [('labels.json', 'labels'), ('annotations.npz', 'arrays')] if key in annotations}
            results.append({**claim, 'frame': frame, 'rgb_path': rgb['path'], 'size': rgb['size'],
                            'sha256': rgb['sha256'], 'receipt_path': str(delivered), 'private_inputs': inputs})
            break
    return results
