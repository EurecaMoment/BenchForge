"""Opt-in question drafts for already bound and verified S3 observations."""
import json
import math
import re
from random import Random

import numpy as np

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
from capabilities.dataset_authoring.fixed_native import Capture, cameras, center_projections
from capabilities.dataset_authoring.stock_object_views import _mask, bind_instance_markers, matching_candidates
from capabilities.task_catalog.execution_support import (
    NATIVE_QUESTION_TEMPLATES, STATIC_INSTANCE_FAMILIES, execution_template_id, template_program_binding,
)


def _correspondence_parameters(capture, rng):
    # Visibility summaries rank candidates only. Both masks and every absence
    # are checked again by the correspondence program before publication.
    entities = capture.entities()
    source, target, landmarks = matching_candidates(capture, capture.view(0), capture.view(1))
    from PIL import Image
    from capabilities.dataset_authoring.camera_publication import marker_layout

    # A large ground plane or a building shell can cover more pixels than
    # every distinct object. Keep it as a fallback, never as the first choice.
    def background(key):
        name = key + ' ' + str(entities[key].get('label', ''))
        return key not in landmarks or bool(re.search(
            rf'(?:^|[_ -])(?:wall|facade|pavement|deck|ground|ceiling|floor)(?:$|[_ -])|{historic.wall_structure}|{historic.paved_ground}|{historic.ceiling}',
            name, re.I))

    common = sorted(source.keys() & target.keys(),
                    key=lambda key: (background(key), -min(source[key], target[key]), key))
    if not common or len(source) < 2 or len(target) < 2:
        raise EvidenceDependencyError(
            'Choose two accepted views with two visible entities each and one shared entity',
            'visible_marker_candidates', source_candidates=len(source), target_candidates=len(target))

    def shape(key):
        return tuple(sorted(round(length, 3) for length in (entities[key].get('size') or ())))

    def family(key):
        return re.sub(r'[_ -](?:[a-z]|\d+)$', '', key.casefold())

    sizes = []
    for path in capture.media:
        with Image.open(path) as image:
            sizes.append(image.size)
    pixels = {}

    def pair(name, index, keys, labels):
        positions = {}
        for key, label in zip(keys, labels):
            if (index, key) not in pixels:
                single = {name: {'index': index, 'marker_entities': {label: key}}}
                pixels[index, key] = bind_instance_markers(capture, single)[name]['markers'][label]
            positions[label] = pixels[index, key]
        # Never serialize the order in which matching entities were chosen.
        positions = dict(sorted(positions.items()))
        if marker_layout(sizes[index], positions) is not None:
            return {'index': index, 'markers': positions}

    left, right = list('AB'), list('CD')
    rng.shuffle(left)
    rng.shuffle(right)
    absent = {}
    for first in common:
        if first not in landmarks:
            continue
        first_shape = shape(first)

        def priority(key):
            repeated = (bool(first_shape) and shape(key) == first_shape) or family(first) == family(key)
            return background(key), key not in target, repeated

        ranked = sorted(source.keys() - {first}, key=lambda key: (
            *priority(key), -min(source[key], target.get(key, source[key])), key))
        for second in ranked:
            view_a = pair('viewA', 0, (first, second), left)
            if not view_a:
                continue
            if second in target:
                others = [second]
            else:
                # A subthreshold destination fragment still rules out null.
                if second not in absent:
                    absent[second] = not _mask(capture, capture.view(1), entities[second]['prim_path']).any()
                if not absent[second]:
                    continue
                others = sorted(target.keys() - {first}, key=lambda key: (*priority(key), -target[key], key))
            for other in others:
                view_b = pair('viewB', 1, (first, other), right)
                if view_b:
                    return {'objects': ['A', 'B'], 'viewA': view_a, 'viewB': view_b}
    raise EvidenceDependencyError(
        'Choose two views with separated visible marker locations and verified destination visibility or absence',
        'verified_marker_visibility', source_candidates=len(source), target_candidates=len(target))


def _correspondence(capture, rng):
    parameters = _correspondence_parameters(capture, rng)
    return parameters, {
        'stem': 'Which markers in Figure 2 identify the same physical objects as A and B in Figure 1?',
        'context': ['The two images show the same scene from different viewpoints.'],
        'conditions': ['Match by persistent identity. Use C or D once at most, and null for an invisible object.'],
        'response': 'Return a JSON object with key "matches" mapping A and B to destination marker IDs or null.',
    }


def _referring_point(capture, rng):
    from capabilities.dataset_authoring.fixed_geometry import marker_description, marker_stem, unique_entity_targets

    entities = capture.entities()
    unique = unique_entity_targets(entities, 'label')
    visible = sorted(capture.view(0)['objects'], key=lambda row: -row['mask']['area_px'])
    # A numbered suffix is not a visible distinction between two otherwise
    # identical objects. Use different descriptions across the marked choices.
    selected = {}
    for row in visible:
        key = row['object_id']
        if key not in entities or not row['mask']['area_px']:
            continue
        label = entities[key]['label']
        if not isinstance(label, str) or not label.strip() or label not in unique:
            continue
        description = marker_description(label).casefold()
        if description:
            selected.setdefault(description, key)

    # A world direction or an inventory index cannot identify a public RGB
    # target. Such objects can still supply measured distractor points.
    def descriptive(name):
        return any(c.isalpha() for c in name) and not re.search(
            rf'\b(?:north|south|east|west|shell)\b|^[{historic.compass_points}]{historic.wall_short}|{historic.building_shell}|{historic.room_structure}', name)

    ranked = sorted(selected, key=lambda name: (not descriptive(name), entities[selected[name]].get('kind') != 'mesh'))
    candidates = [selected[name] for name in ranked[:4]]
    targets = {selected[name] for name in ranked[:4] if descriptive(name)}
    if not targets:
        raise EvidenceDependencyError('Choose a view with a visually identifiable target or author a grounded description',
                                      'public_marker_description')
    if len(candidates) < 3:
        raise ValueError('Choose a view with at least three distinct visible, uniquely labeled objects')
    rng.shuffle(candidates)
    mapping = dict(zip('WXYZ', candidates))
    bound = bind_instance_markers(capture, {'viewA': {'index': 0, 'marker_entities': mapping}})
    points = bound['viewA']['markers']
    label = entities[rng.choice([key for key in candidates if key in targets])]['label']
    return {'image': 'Figure 1', 'referring': label, 'points': points}, {
        'stem': marker_stem(label),
        'context': ['The marked image uses the same pixels as the original view.'],
        'conditions': ['Use the center of each ring. Coordinates are zero-based [column, row] from the top left.'],
        'options': [f'{key}: {point}' for key, point in points.items()],
        'response': 'Return the selected marker ID.',
    }


def _axis_membership(capture, rng):
    from PIL import Image
    from capabilities.dataset_authoring.camera_publication import marker_layout
    from capabilities.dataset_authoring.fixed_native import camera_point, center
    from capabilities.dataset_authoring.native_primitives import visible

    if capture.references and capture.references[0]:
        raise ValueError('World-axis center comparisons require a static accepted view')
    entities = capture.entities()
    view = capture.view(0)
    valid = [key for key in sorted(entities) if visible(view, key) and re.fullmatch(r'[A-Za-z0-9_.-]{1,36}', key)]
    with Image.open(capture.media[0]) as image:
        size = image.size
    positions, pixels = {}, {}
    for row in center_projections(capture, 0, valid):
        if row['status'] != 'visible':
            continue
        key = row['object_id']
        pixel = [row['pixel']['column'], row['pixel']['row']]
        positions[key] = (center(entities, key), camera_point(capture, view, pixel))
        pixels[key] = pixel
    # Keep only predicates with the same classification from public depth
    # and accepted centers, with a margin on both sides of the boundary.
    epsilon = 0.5
    axes = ['+X', '-X', '+Y', '-Y', '+Z', '-Z']
    rng.shuffle(axes)
    keys = list(positions)
    rng.shuffle(keys)
    keys.sort(key=lambda key: entities[key].get('kind') != 'mesh')
    for signed in axes:
        axis = 'XYZ'.index(signed[1])
        sign = 1 if signed[0] == '+' else -1
        for anchor in keys:
            groups = [[], []]
            for key in keys:
                if key == anchor:
                    continue
                margins = [sign * (point[axis] - origin[axis]) - epsilon
                           for point, origin in zip(positions[key], positions[anchor])]
                if min(margins) > .05:
                    groups[1].append(key)
                elif max(margins) < -.05:
                    groups[0].append(key)
            if not all(groups):
                continue
            candidates = []
            # Keep candidates on both sides of the threshold, then add
            # distractors only while every public ID fits on its own center.
            for group in groups:
                for key in group:
                    trial = sorted([*candidates, key])
                    if marker_layout(size, {k: pixels[k] for k in [anchor, *trial]}) is not None:
                        candidates = trial
                        break
            if len(candidates) != 2:
                continue
            extras = [key for group in groups for key in group if key not in candidates]
            rng.shuffle(extras)
            for key in extras:
                if len(candidates) >= 4:
                    break
                trial = sorted([*candidates, key])
                if marker_layout(size, {k: pixels[k] for k in [anchor, *trial]}) is not None:
                    candidates = trial
            relation = {'anchor': anchor, 'signed_axis': signed, 'epsilon_m': epsilon}
            return {'scene': 'Figure 1', 'relation': relation, 'candidates': candidates}, {
                'stem': f'Which listed objects have centers more than {epsilon} m from {anchor} '
                        f'in the signed world direction {signed}?',
                'context': ['Use the marked centers, calibrated depth and camera rotation for Figure 1.'],
                'conditions': ['Compare only the signed displacement component along the specified axis. '
                               'Select all qualifying object IDs.'],
                'options': candidates,
                'response': 'Return JSON with the field "ids" containing the selected IDs in any order.',
            }
    raise ValueError('Choose a frame with an anchor and two marked objects whose visible depth and '
                     'native centers support distinct sides of a world-axis threshold')


def _distance(capture):
    if capture.references and capture.references[0]:
        raise ValueError('Center distance requires a static accepted view')
    entities = capture.entities()
    rows = center_projections(capture, 0, sorted(entities))
    pixels = {row['object_id']: (row['pixel']['column'], row['pixel']['row'])
              for row in rows if row['status'] == 'visible'}
    assets = {key: point for key, point in pixels.items() if entities[key].get('kind') == 'mesh'}
    if len(assets) >= 2:
        pixels = assets
    if len(pixels) < 2:
        raise ValueError('Select an accepted image with two depth-valid centers on their own instance pixels')
    first, second = max(((a, b) for a in pixels for b in pixels if a < b),
                        key=lambda pair: math.dist(pixels[pair[0]], pixels[pair[1]]))
    return {'A': first, 'B': second, 'media': 'Figure 1'}, {
        'stem': 'What is the straight-line distance in metres between the centers marked A and B in Figure 1?',
        'context': ['Use the calibrated depth image and camera calibration for scale.'],
        'conditions': ['Measure the 3D Euclidean center-to-center distance, not the distance between surfaces.'],
        'marker_labels': {first: 'A', second: 'B'},
        'response': 'Return JSON with numeric value and unit "m".',
    }


def _camera_motion(capture, tid, rng):
    from capabilities.dataset_authoring.fixed_temporal import Trajectory, camera_motion, combined_camera_components
    from capabilities.dataset_authoring.label_domains import native_domain

    episode = Trajectory(capture.record, capture.receipt)
    capture.dependencies.add(episode.path)
    # S3 can retain a transient registration response path. The fresh native
    # recipe is rooted in the accepted scene and the exact versioned episode.
    capture.record['provenance']['path'] = str(capture.file('evidence.json'))
    frames = {'start_index': 0, 'end_index': 1, 'count': 2}
    directions = native_domain('C15-T01', {})
    context = ['Figure 1 is the starting view and Figure 2 is the ending view.',
               'Use the starting camera frame, with +X right, +Y up and -Z forward.']
    if tid == 'C15-T01':
        parameters = {'frames': frames, 'options': list(directions)}
        camera_motion(episode, parameters)
        return parameters, {
            'stem': 'In which direction did the camera move from Figure 1 to Figure 2?',
            'context': context,
            'conditions': ['The camera translates without turning. Choose its dominant displacement direction.'],
            'options': list(directions),
            'response': 'Return one direction label from the options.',
        }
    measured = combined_camera_components(episode)
    alternate = rng.choice([value for value in directions if value != measured['translation']])
    pairs = [{'translation': movement, 'yaw': turn} for movement in (measured['translation'], alternate)
             for turn in ('turn left', 'turn right')]
    rng.shuffle(pairs)
    options = dict(zip('ABCD', pairs))
    return {'frames': frames, 'options': options}, {
        'stem': 'Which combination of camera translation and yaw takes Figure 1 to Figure 2?',
        'context': context,
        'conditions': ['Choose the dominant translation direction and the turn of the camera itself.'],
        'options': [f"{key}: move {pair['translation']} and {pair['yaw']}" for key, pair in options.items()],
        'response': 'Return a single option ID (A, B, C, or D).',
    }


def _camera(capture, tid, rng):
    parameters = {'views': [0, 1], 'A': 0, 'B': 1}
    if tid == 'C21-T01':
        return parameters, {
            'stem': 'What is the angle in degrees between the viewing directions of Figure 1 and Figure 2?',
            'context': ['Use the supplied camera calibration for both images.'],
            'conditions': ['Measure the smaller angle between the forward axes in the common world frame.'],
            'response': 'Return JSON with the numeric field "degrees".',
        }
    a, b = cameras(capture, parameters)
    if math.dist(a[3, :3], b[3, :3]) > 1e-6:
        raise ValueError('Choose two accepted views with the same optical center')
    rotation = b[:3, :3] @ a[:3, :3].T
    # Vary angle about the same physical axis. Use the same precision for all choices.
    skew = rotation - rotation.T
    scale = np.linalg.norm(skew) / math.sqrt(2)
    if scale < 1e-6:
        if np.trace(rotation) > 0:
            raise ValueError('Select views with distinct camera orientations')
        # A half-turn has a zero skew part. Its +1 eigenvector fixes the axis.
        _, vectors = np.linalg.eigh(rotation + rotation.T)
        x, y, z = vectors[:, -1]
        axis = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    else:
        axis = skew / scale
    start = -rng.randrange(4)
    offsets = list(range(start, start + 4))
    rng.shuffle(offsets)
    choices = {}
    for label, offset in zip('ABCD', offsets):
        angle = math.radians(15 * offset)
        delta = np.eye(3) + math.sin(angle) * axis + (1 - math.cos(angle)) * (axis @ axis)
        choices[label] = np.round(delta @ rotation, 10).tolist()
    parameters['rotations'] = choices
    return parameters, {
        'stem': 'Which rotation maps a direction vector in camera A (Figure 1) into camera B (Figure 2)?',
        'context': ['Both views share an optical center.'],
        'conditions': ['Use column vectors in USD camera coordinates, with +Y up and -Z forward.'],
        'options': [label + ': ' + json.dumps(matrix) for label, matrix in choices.items()],
        'response': 'Return the selected option ID (A, B, C, or D).',
    }


def draft_native_question(record, template, base, receipt):
    """Consume a minimal S4 request. Leave all source identities and allocation slots intact."""
    tid = execution_template_id(template)
    if (record['native_question'] is not True or not record.get('evidence_row_id')
            or tid not in NATIVE_QUESTION_TEMPLATES or 'operator_program' in template):
        raise ValueError('This drafting mode requires native_question=true and a supported S3 evidence_row_id. '
                         'For authored mode omit native_question, keep evidence_row_id, supply parameters and '
                         'question_spec, then use the registered answer program.')
    spec = record.get('question_spec', {})
    if (not isinstance(spec, dict) or set(spec) - {'difficulty'} or record.get('assets')
            or record.get('question_assets') or record.get('derive_answer', True) is not True
            or {'parameters', 'answer_selector', 'answer', 'ground_truth', 'question'} & record.keys()):
        raise ValueError('For native_question submit only evidence_row_id and optional question_spec.difficulty; '
                         'use authored mode for existing annotations')
    binding = template_program_binding(template)
    if not binding or record.get('oracle_version', binding) != binding:
        raise ValueError('Native drafts require the registered answer program')
    origin = dict(record['provenance'])
    recipe = origin.pop('derivation', {})
    if recipe.get('oracle', binding) != binding:
        raise ValueError('Observation recipe conflicts with the registered program')
    record['provenance'] = origin
    capture = Capture(record, base, receipt)
    count = 1 if tid in STATIC_INSTANCE_FAMILIES or tid in {'C01-T01', 'C14-T01', 'C24-T03'} else 2
    if len(capture.media) != count or len(set(capture.media)) != count:
        raise ValueError(f'{tid} requires exactly {count} distinct accepted RGB slots')
    rng = Random(str(record['evidence_row_id']))
    if tid in STATIC_INSTANCE_FAMILIES:
        from capabilities.dataset_authoring.spatial_bindings import static_instance

        parameters, question = static_instance(capture, STATIC_INSTANCE_FAMILIES[tid])
        if 'frame' in parameters:
            record.setdefault('reference_frame', parameters['frame'])
    elif tid == 'C27-T03':
        parameters, question = _correspondence(capture, rng)
    elif tid in {'C15-T01', 'C15-T03'}:
        parameters, question = _camera_motion(capture, tid, rng)
    elif tid == 'C14-T01':
        parameters, question = _referring_point(capture, rng)
    elif tid == 'C24-T03':
        parameters, question = _axis_membership(capture, rng)
    elif tid == 'C01-T01':
        parameters, question = _distance(capture)
    else:
        parameters, question = _camera(capture, tid, rng)
    labels = [f'Figure {index + 1}' for index in range(count)]
    question['observation_inputs'] = [
        {'source': 'media', 'index': index, 'label': label, 'role': 'rgb', 'representation': 'image'}
        for index, label in enumerate(labels)]
    record.update(parameters=parameters, oracle_version=binding, derive_answer=True,
                  question_spec={**spec, 'options': [], 'media_labels': labels, **question})
    record.setdefault('provided_information', labels)
    record.setdefault('reference_frame', 'Public RGB images in the supplied order, USD camera coordinates')
    del record['native_question']
    return capture.dependencies


def probe_static_instance(template, image, receipt):
    """Exercise one proposal before spending a collection slot. No publication or admission."""
    from capabilities.dataset_authoring.collection_recovery import prepare_parameters
    from capabilities.dataset_authoring.quality import validate_choice
    from capabilities.dataset_authoring.question_writing import validate_spec
    from capabilities.dataset_authoring.source_binding import derive_source_answer, prepare_certified_answer

    row = {'template_id': template['id'], 'evidence_row_id': 'probe', 'native_question': True,
           'media': [str(image)], 'provenance': {'task_id': receipt['task_id'], 'revision': receipt['revision']}}
    draft_native_question(row, template, image.parent, receipt)
    prepare_parameters(template, row, authored_options=True)
    if not prepare_certified_answer(row, template, image.parent, receipt):
        raise ValueError('Missing certified answer program')
    answer, _ = derive_source_answer(template, row, image.parent, receipt)
    presentation = validate_spec(row['question_spec'], row['parameters'], 1)
    validate_choice(template, answer, presentation, parameters=row['parameters'])
