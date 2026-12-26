"""Read calibrated annotation candidates from an authorized, accepted static capture."""
import re

import numpy as np
from pathlib import Path

from capabilities.dataset_authoring.fixed_native import Capture, center_projections, transform
from capabilities.dataset_authoring.replay_cache import with_replay_cache
from capabilities.scene_library.acceptance import accepted_scene_source
from service_access.access_scope import current_access


@with_replay_cache
def project_scene_annotations(store, request, *, read_grants=None):
    if current_access() is None:
        raise PermissionError('Annotation projection requires a verified conversation')
    if set(request) != {'action', 'task_id', 'revision', 'views', 'object_ids'}:
        raise ValueError('Project requires task_id, revision, views and object_ids')
    views, objects = request['views'], request['object_ids']
    if (not isinstance(views, list) or not 1 <= len(views) <= 16
            or any(type(view) is not int or not 0 <= view < 10000 for view in views)
            or len(set(views)) != len(views)):
        raise ValueError('Views must contain 1..16 distinct zero-based static capture indices')
    if (not isinstance(objects, list) or not 1 <= len(objects) <= 128
            or any(not isinstance(item, str) or not re.fullmatch(r'[\w.-]{1,160}', item) for item in objects)
            or len(set(objects)) != len(objects)):
        raise ValueError('Object IDs must contain 1..128 distinct accepted scene identities')
    task_id, revision = request['task_id'], request['revision']
    scene, _, _ = accepted_scene_source(store, task_id, revision, read_grants=read_grants)
    root = Path(scene['source_directory']).resolve() / 'capture'
    media = [str(root / f'view_{index}.png') for index in views]
    capture = Capture({'media': media}, root, scene)
    result = []
    for slot, index in enumerate(views):
        if Path(media[slot]) not in capture.approved:
            result.append({'view_index': index, 'status': 'view_not_accepted'})
            continue
        try:
            rows = center_projections(capture, slot, objects)
            camera = capture.view(slot)['camera']
            optical_pose = transform(camera).T @ np.diag([1., -1., -1., 1.])
        except (ValueError, KeyError, TypeError, OSError) as error:
            result.append({'view_index': index, 'status': 'annotation_unavailable', 'reason': str(error)})
            continue
        result.append({'view_index': index, 'status': 'observed', 'image': media[slot],
                       'camera': camera, 'optical_calibration': {
                           'K': camera['K'], 'T_reference_camera_optical': optical_pose.tolist(),
                           'reference_frame': 'scene_world'}, 'objects': rows})
    return {'schema': 'benchforge.center-projection/v1', 'task_id': task_id, 'revision': revision, 'views': result}
