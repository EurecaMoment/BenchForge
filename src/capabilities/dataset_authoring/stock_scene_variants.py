"""Additional source-bound shape, solid contact and historical identity tasks."""
import math

import numpy as np

from capabilities.dataset_authoring.fixed_native import entity, transform
from capabilities.data_acquisition.measurements.public_measurements import (
    calibrated_intrinsics, pixel_center_offset,
)


def multiview_primitive(capture, parameters):
    from capabilities.dataset_authoring.native_primitives import primitive_class, visible

    indices = parameters['views']
    if (not isinstance(indices, list) or len(indices) not in (2, 3)
            or any(type(index) is not int for index in indices) or len(set(indices)) != len(indices)):
        raise ValueError('Use two or three distinct zero-based view indices')
    views = [capture.view(index) for index in indices]
    entities = capture.entities()
    common = [key for key in entities if all(visible(view, key) for view in views)]
    if len(common) != 1:
        raise ValueError('Exactly one measured target must be visible in every declared view')
    center = np.asarray(entity(entities, common[0])['current_center'], dtype=float)
    directions = []
    for view in views:
        matrix = transform(view['camera'])
        direction = center - matrix[3, :3]
        if not np.isfinite(direction).all() or matrix[2, :3] @ direction >= 0:
            raise ValueError('The target must be in front of every camera')
        directions.append(direction / np.linalg.norm(direction))
    if all(abs(directions[0] @ ray) > 1 - 1e-6 for ray in directions[1:]):
        raise ValueError('Collinear viewpoints cannot establish a distinct projection')
    return primitive_class(capture, {'object': common[0], 'classes': ['sphere', 'cube', 'cylinder', 'cone']})


def _solid_pair(capture, parameters):
    from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box

    if parameters['A'] == parameters['B']:
        raise ValueError('Use two distinct accepted box entities')
    entities = capture.entities()
    boxes = [axis_aligned_solid_box(entity(entities, parameters[key])) for key in ('A', 'B')]
    overlap = np.minimum(boxes[0][1], boxes[1][1]) - np.maximum(boxes[0][0], boxes[1][0])
    # Exact shared faces, edges and corners are admitted. Exclude unresolved
    # sub-micrometre gaps and penetrations around the contact boundary.
    if np.any((overlap != 0) & (np.abs(overlap) < 1e-6)):
        raise ValueError('Box separation or overlap lies in the contact exclusion band')
    return boxes, float(min(overlap))


def solid_relation(capture, parameters):
    _, overlap = _solid_pair(capture, parameters)
    if overlap < 0:
        return {'label': 'separated'}
    return {'label': 'boundary-touching' if overlap == 0 else 'volume-intersecting'}


def projection_tiles(capture, index, boxes):
    """Yield rows of native pixels whose rays pass through every box interior."""
    from PIL import Image

    view = capture.view(index)
    camera = view['camera']
    matrix = transform(camera)
    origin = matrix[3, :3]
    if any(np.all((box[0] <= origin) & (origin <= box[1])) for box in boxes):
        raise ValueError('The projection camera must be outside every measured box')
    inverse = np.linalg.inv(calibrated_intrinsics(camera['K']))
    offset = pixel_center_offset(camera)
    with Image.open(capture.media[index]) as image:
        width, height = image.size
    for start in range(0, height, 32):
        y, x = np.mgrid[start:min(height, start + 32), 0:width]
        grid = np.stack((x + offset[0], y + offset[1], np.ones_like(x)), axis=-1)
        rays = (grid @ inverse.T * [1, -1, -1]) @ matrix[:3, :3]
        inside = np.ones(x.shape, dtype=bool)
        parallel = rays == 0
        for lower, upper in boxes:
            near = np.divide(lower - origin, rays, out=np.full_like(rays, -np.inf), where=~parallel)
            far = np.divide(upper - origin, rays, out=np.full_like(rays, np.inf), where=~parallel)
            inside &= ~np.any(parallel & ((origin <= lower) | (origin >= upper)), axis=-1)
            enter = np.maximum(np.minimum(near, far).max(axis=-1), 0)
            inside &= np.maximum(near, far).min(axis=-1) > enter
        yield inside


def _distinct_angle(main_camera, side):
    return abs(main_camera[2, :3] @ transform(side['camera'])[2, :3]) < 1 - 1e-6


def intersection_views(capture, targets):
    """Prove impossibility only after exhausting the actual view and target combinations."""
    from itertools import combinations

    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
    from capabilities.dataset_authoring.native_primitives import visible

    tested = set()
    for side in range(len(capture.media)):
        try:
            view = capture.view(side)
            shared = [key for key in targets if visible(view, key)]
        except (ValueError, TypeError, IndexError, KeyError):
            continue
        if len(shared) < 2:
            continue
        for main in range(len(capture.media)):
            if main == side:
                continue
            try:
                if not _distinct_angle(transform(capture.view(main)['camera']), view):
                    continue
            except (ValueError, TypeError, IndexError, KeyError):
                continue
            for first, second in combinations(shared, 2):
                # Side visibility and angle are already proved. The remaining
                # ray test depends only on the main view and the two boxes.
                key = main, first, second
                if key in tested:
                    continue
                if len(tested) >= 8:
                    # Stop the pilot before a quadratic ray scan. A partial
                    # search cannot be used as proof of an impossible source.
                    return {'image': main, 'depth_views': [side], 'side_targets': shared[:8],
                            'requires_projection_check': True}
                tested.add(key)
                example = {'image': main, 'depth_views': [side], 'A': first, 'B': second}
                try:
                    projected_intersection(capture, example)
                except (ValueError, TypeError, IndexError, KeyError):
                    continue
                return example
    raise EvidenceDependencyError(
        'Bind two solid boxes with a common interior projection pixel, no boundary-only contact '
        'and a distinct side view showing both boxes.',
        'public_view_binding', required=2, checked_views=len(capture.media))


def projected_intersection(capture, parameters):
    from capabilities.dataset_authoring.native_primitives import visible

    main, sides = parameters['image'], parameters['depth_views']
    if (type(main) is not int or not isinstance(sides, list) or not sides
            or any(type(index) is not int or index == main for index in sides)):
        raise ValueError('Supply a main view index and distinct supporting side view indices')
    boxes, overlap = _solid_pair(capture, parameters)
    if not any(tile.any() for tile in projection_tiles(capture, main, boxes)):
        raise ValueError('Main image must contain a common interior projection pixel')
    main_camera = transform(capture.view(main)['camera'])
    supporting = [capture.view(index) for index in sides]
    if not any(_distinct_angle(main_camera, view)
               and all(visible(view, parameters[key]) for key in ('A', 'B')) for view in supporting):
        raise ValueError('Supply a distinct side view showing both boxes')
    if overlap == 0:
        raise ValueError('Boundary contact requires the three-way contact task')
    return {'value': overlap > 0}


def target_history(parameters):
    from capabilities.dataset_authoring.history_sequence import container_history

    history = parameters['history']
    if not isinstance(history, list) or len(history) < 3 or any(not isinstance(row, dict) for row in history):
        raise ValueError('Supply a history with at least three observations')
    keys = set(history[0]) - {'time'}
    if not 2 <= len(keys) <= 4 or parameters['object'] not in keys:
        raise ValueError('Select one of two to four persistent object identities')
    previous = -math.inf
    for row in history:
        time = row.get('time')
        if (set(row) != keys | {'time'} or type(time) not in (int, float)
                or not math.isfinite(time) or time <= previous
                or any(not isinstance(row[key], str) or not row[key].strip() for key in keys)):
            raise ValueError('Require increasing times and a complete location for every object')
        previous = time
    answer = container_history(parameters)
    if len(answer['sequence']) < 3 or not any(
            len({row[key] for row in history}) > 1 for key in keys - {parameters['object']}):
        raise ValueError('Require multiple target transitions and at least one moving distractor')
    return answer
