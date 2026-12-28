"""Opt-in question drafts for already bound and verified S3 observations."""
import json
import math
from random import Random

import numpy as np

from capabilities.dataset_authoring.fixed_native import Capture, cameras, center_projections
from capabilities.dataset_authoring.stock_object_views import _mask, bind_instance_markers
from capabilities.task_catalog.execution_support import NATIVE_QUESTION_TEMPLATES, template_program_binding


def _correspondence(capture, rng):
    # Visibility summaries rank candidates only. Both masks and every absence
    # are checked again by the correspondence program before publication.
    entities = capture.entities()
    visible = []
    for index in (0, 1):
        rows = capture.view(index)['objects']
        visible.append({row['object_id']: row['mask']['area_px'] for row in rows
                        if row['mask']['area_px'] > 0 and row['object_id'] in entities})
    source, target = visible
    # Prefer discrete assets over room-scale primitives when both views have
    # enough such candidates. Keep primitive-only scenes usable.
    assets = {key for key, entity in entities.items() if entity.get('kind') == 'mesh'}
    if (len(source.keys() & assets) >= 2 and len(target.keys() & assets) >= 2
            and source.keys() & target.keys() & assets):
        source = {key: area for key, area in source.items() if key in assets}
        target = {key: area for key, area in target.items() if key in assets}
    common = sorted(source.keys() & target.keys(), key=lambda key: (-min(source[key], target[key]), key))
    if not common or len(source) < 2 or len(target) < 2:
        raise ValueError('Choose two accepted views with two visible entities each and one shared entity')
    first = common[0]
    ranked = sorted(source.keys() - {first},
                    key=lambda key: (-min(source[key], target.get(key, source[key])), key))
    for second in ranked:
        # Subthreshold fragments can be omitted from visibility summaries.
        # They prove neither absence nor eligibility for a destination marker.
        if second in target or not _mask(capture, capture.view(1), entities[second]['prim_path']).any():
            break
    else:
        raise ValueError('Choose a second source object with verified destination visibility or absence')
    other = second if second in target else max(sorted(target.keys() - {first}), key=target.get)
    left, right = [first, second], [first, other]
    rng.shuffle(left)
    rng.shuffle(right)
    parameters = bind_instance_markers(capture, {
        'objects': ['A', 'B'],
        'viewA': {'index': 0, 'marker_entities': dict(zip('AB', left))},
        'viewB': {'index': 1, 'marker_entities': dict(zip('CD', right))},
    })
    return parameters, {
        'stem': 'Which markers in Figure 2 identify the same physical objects as A and B in Figure 1?',
        'context': ['The two images show the same scene from different viewpoints.'],
        'conditions': ['Match by persistent identity. Use C or D once at most, and null for an invisible object.'],
        'response': 'Return a JSON object with key "matches" mapping A and B to destination marker IDs or null.',
    }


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
    tid = template['id']
    if (record['native_question'] is not True or not record.get('evidence_row_id')
            or tid not in NATIVE_QUESTION_TEMPLATES or 'operator_program' in template):
        raise ValueError('native_question requires true and a supported stock S3 evidence_row_id')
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
    count = 1 if tid == 'C01-T01' else 2
    if len(capture.media) != count or len(set(capture.media)) != count:
        raise ValueError(f'{tid} requires exactly {count} distinct accepted RGB slots')
    rng = Random(str(record['evidence_row_id']))
    if tid == 'C27-T03':
        parameters, question = _correspondence(capture, rng)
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
