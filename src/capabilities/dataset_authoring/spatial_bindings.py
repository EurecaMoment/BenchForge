"""Construct and verify single-view instance bindings on certified scene data."""
from collections import defaultdict
import math
from random import Random

from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
from capabilities.dataset_authoring.fixed_geometry import WORLD_LEFT, box_iou, left_box
from capabilities.dataset_authoring.fixed_native import center
from capabilities.dataset_authoring.native_primitives import limits


def _description(row):
    bounds = row.get('bbox_2d', {}).get('xyxy', ())
    if len(bounds) != 4 or not all(math.isfinite(x) for x in bounds):
        raise ValueError('A public object needs a visible image region')
    return 'image region ' + str([round(x) for x in bounds])


def _relative_box(capture, visible, rng):
    entities = capture.entities()
    # Only the first member of each kind can be the unique target to the left.
    # Include hidden objects in the ambiguity check, just as the oracle does.
    groups = defaultdict(list)
    for name, row in entities.items():
        groups[row['kind']].append((center(entities, name)[0], name))
    targets = [sorted(group)[:2] for group in groups.values()]
    rng.shuffle(targets)
    for group in targets:
        x, target = group[0]
        if target not in visible:
            continue
        truth = limits(entities[target])
        kind = entities[target]['kind']
        for anchor in visible:
            boundary = center(entities, anchor)[0] - 1e-6
            if x >= boundary or len(group) > 1 and group[1][0] < boundary:
                continue
            others = sorted((name for name in visible if name not in (anchor, target)),
                            key=lambda name: entities[name]['kind'] != kind)
            for name in others:
                distractor = limits(entities[name])
                if box_iou(truth, distractor) >= .5:
                    continue
                candidates = [truth.tolist(), distractor.tolist()]
                rng.shuffle(candidates)
                boxes = dict(zip(('A', 'B'), candidates))
                params = {'scene': 'Figure 1', 'anchor': anchor, 'frame': WORLD_LEFT,
                          'category': kind, 'boxes': boxes}
                left_box(capture, params)
                return params, {
                    'stem': f'Which world bounding box contains the {kind} object left of the anchor in Figure 1?',
                    'context': ['Anchor at ' + _description(visible[anchor]) + '.',
                                'Regions use [left, top, right, bottom] in pixels from the top left.'],
                    'conditions': ['Compare object centers along negative world X. The category is the geometric kind.',
                                   'Boxes give [minimum XYZ, maximum XYZ] in world metres.'],
                    'options': [f'{key}: {box}' for key, box in boxes.items()],
                    'response': 'Return the box ID A or B.',
                }
    raise EvidenceDependencyError('Select a view with a visible anchor, a unique left target and an alternative box.',
                                  'relative_box')


def static_instance(capture, family):
    """Use the capture identity for a repeatable proposal independent of ledger position."""
    from capabilities.dataset_authoring.stock_depth import _camera_centres, centre_order, nearer_centre

    if len(capture.media) != 1 or any(capture.references):
        raise ValueError('Select a single static RGB observation')
    view = capture.view(0)
    rng = Random(str(capture.media[0]) + family)
    entities = capture.entities()
    visible = {row['object_id']: row for row in view['objects']
               if row['object_id'] in entities and row['mask']['area_px'] > 0
               and row.get('valid_for_question_generation', True) and row.get('bbox_2d', {}).get('xyxy')}
    if family == 'relative_box':
        return _relative_box(capture, visible, rng)
    size = 3 if family == 'axial_order' else 2
    chosen = []
    values = []
    for name in sorted(visible, key=lambda key: -visible[key]['mask']['area_px']):
        if not isinstance(name, str) or ':' in name:
            continue
        try:
            point = _camera_centres(capture, [name])[name]
        except ValueError:
            continue
        value = math.hypot(*point) if family == 'range_comparison' else -point[2]
        if not math.isfinite(value) or any(abs(value - previous) <= 1e-6 for previous in values):
            continue
        chosen.append(name)
        values.append(value)
        if len(chosen) == size:
            break
    if len(chosen) < size:
        raise EvidenceDependencyError('Select another view with enough visible, distinct object centers.', family)
    rng.shuffle(chosen)
    question = {
        'context': [name + ' at ' + _description(visible[name]) for name in chosen],
        'conditions': ['Measure object centers. Image regions are [left, top, right, bottom] in pixels from the top left.'],
    }
    params = {'image': 'Figure 1'}
    if family == 'axial_order':
        params['objects'] = chosen
        centre_order(capture, params)
        question.update(stem='Order the indicated objects in Figure 1 by increasing optical-axis depth.',
                        response='Return the ordered sequence of object IDs.')
    elif family == 'range_comparison':
        params.update(A=chosen[0], B=chosen[1])
        nearer_centre(capture, params)
        question.update(stem='Which indicated object in Figure 1 is closer to the camera in Euclidean distance?',
                        options=chosen, response='Return the object ID.')
    elif family == 'axial_comparison':
        params.update(A=chosen[0], B=chosen[1], epsilon=.01, camera=view['frame_id'])
        question.update(stem=f'Compare the optical-axis depth of {chosen[0]} to that of {chosen[1]} in Figure 1.',
                        options=['Smaller', 'Larger', 'Same'],
                        response='Return Smaller if closer, Larger if farther, or Same for a difference of at most 0.01 m.')
    else:
        raise ValueError('Unsupported static measurement family')
    return params, question
