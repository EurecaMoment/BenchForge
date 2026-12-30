"""Bind authoritative operands to their solver, public wording and answer vocabulary."""
import math
import re

from capabilities.dataset_authoring.evidence_dependency import ParameterError
from capabilities.task_catalog.measurement_roles import (
    BEAM, DEGREES, DISTANCE_PROGRAMS, ENTITY, POSITION, TYPED_INPUTS, WORLD_DIRECTION,
)
from capabilities.task_catalog.observation_contracts import execution_template_id


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_parameters(template, parameters):
    """Check each known operand as soon as it is supplied. Unbound roles remain author choices."""
    if not isinstance(parameters, dict):
        return
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import matches_type

        for entry in template.get('parameters', ()):
            key, expected = entry['name'], entry.get('type')
            if key in parameters and expected and not matches_type(parameters[key], expected):
                raise ParameterError(key, f"Expected {expected}. {entry.get('domain_or_binding', '')}")
        return
    program = execution_template_id(template)
    if program in DISTANCE_PROGRAMS and {'objects', 'anchor'} <= parameters.keys():
        distance_targets(parameters)
    for key, expected in TYPED_INPUTS.get(program, {}).items():
        if key not in parameters:
            continue
        value = parameters[key]
        if expected == DEGREES and not _number(value):
            raise ParameterError(key, expected + '. Derive a bearing from the accepted pose before submitting.')
        if expected == POSITION and not (
                isinstance(value, (list, tuple)) and len(value) == 3 and all(map(_number, value))):
            raise ParameterError(key, expected + '. Submit [x, y, z].')
        if expected == ENTITY and (not isinstance(value, str) or not value.strip()):
            raise ParameterError(key, expected)
        if expected == BEAM and value != BEAM:
            raise ParameterError(key, 'Use the centered beam with calibrated supports and physics.')
    if program in ('C47-T02', 'C47-T03'):
        from capabilities.dataset_authoring.stock_support_removal import _setup

        keys = ('scene', 'support', 'object', 'physics') if program == 'C47-T02' else ('scene', 'actionA', 'actionB')
        if all(key in parameters for key in keys):
            try:
                _setup(program, parameters)
            except (KeyError, TypeError, ValueError) as error:
                raise ParameterError('scene', f'Calibrated support removal requires a beam and physics: {error}') from error


def solid_box_targets(capture, required, parameters):
    """Confirm the geometry domain using the same primitive test as the native program."""
    from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
    from capabilities.dataset_authoring.fixed_native import entity
    from capabilities.dataset_authoring.native_primitives import axis_aligned_solid_box

    entities = capture.entities()
    available = []
    for identifier in entities:
        try:
            axis_aligned_solid_box(entity(entities, identifier))
        except (ValueError, KeyError, TypeError, IndexError):
            continue
        available.append(identifier)
    if len(available) < required:
        raise EvidenceDependencyError(
            f'Need {required} world-axis-aligned solid box primitives. Choose a compatible scene or '
            'measure another property within the contract.', 'native_entity_geometry',
            geometry='world_axis_aligned_box', required=required, available=len(available))
    for key in (('A', 'B') if required == 2 else ('target',)):
        supplied = parameters.get(key)
        if isinstance(supplied, dict):
            supplied = supplied.get('id')
        if supplied is not None and supplied not in available:
            raise ParameterError(key, 'Select a measured solid box from: ' + ', '.join(available[:12]))
    if required == 2 and 'A' in parameters and parameters['A'] == parameters.get('B'):
        raise ParameterError('B', 'Use two distinct solid boxes.')
    return available


def camera_index(anchor):
    if not isinstance(anchor, dict):
        return None
    index = anchor.get('camera_view')
    if set(anchor) != {'camera_view'} or type(index) is not int or index < 0:
        raise ParameterError('anchor', 'Use an entity ID or {"camera_view": 0} with a public media index.')
    return index


def distance_targets(parameters):
    """A camera occupies a separate slot and can never consume an entity candidate."""
    objects = parameters['objects']
    if isinstance(objects, str):
        objects = [value.strip() for value in objects.split(',')]
    elif isinstance(objects, dict):
        objects = list(objects)
    if (not isinstance(objects, list) or len(objects) < 2
            or not all(isinstance(key, str) and key.strip() for key in objects)
            or len(set(objects)) != len(objects)):
        raise ParameterError('objects', 'Supply distinct accepted candidate IDs, excluding the anchor.')
    anchor = parameters['anchor']
    if camera_index(anchor) is not None:
        return objects
    if not isinstance(anchor, str) or not anchor.strip() or anchor in objects or anchor.startswith('['):
        raise ParameterError('anchor', 'Use a separate accepted entity ID or {"camera_view": 0} for a camera.')
    return [anchor, *objects]


def public_distance_answer(answer, record):
    """Replay in entity space, then encode using the exact displayed marker IDs."""
    markers = record.get('question_spec', {}).get('marker_labels')
    if not markers:
        return answer
    names = distance_targets(record['parameters'])
    if (not isinstance(markers, dict) or set(markers) != set(names)
            or any(not isinstance(value, str) or not value.strip() for value in markers.values())
            or len(set(value.casefold() for value in markers.values())) != len(names)):
        raise ParameterError('objects', 'Bind every measured entity to one distinct public marker.')
    if 'choice_id' in answer:
        return {'choice_id': markers[answer['choice_id']]}
    if 'sequence' in answer:
        return {'sequence': [markers[key] for key in answer['sequence']]}
    return {'groups': [sorted(markers[key] for key in group) for group in answer['groups']]}


def _ordered_relation(template, parameters, presentation):
    """Reject provable reversals. Paraphrases still receive the independent wording review."""
    if execution_template_id(template) != 'C24-T01' or 'operator_program' in template:
        return
    markers = presentation.get('marker_labels') or {}
    if not isinstance(markers, dict):
        raise ValueError('Use a map from accepted IDs to public marker labels.')
    subject, reference = (parameters.get(WORLD_DIRECTION[key]) for key in ('subject', 'reference'))
    if not all(isinstance(value, str) and value for value in (subject, reference)):
        return
    if subject == reference:
        raise ParameterError('A', 'The subject and reference must be distinct entities.')

    def operand(identifier):
        label = markers.get(identifier, identifier)
        if not isinstance(label, str) or not label.strip():
            raise ValueError('Use a nonempty public marker for each role.')
        return r'(?<!\w)' + re.escape(label) + r'(?!\w)'

    a, b = operand(subject), operand(reference)
    qualifier = r'\s+(?:the\s+)?(?:(?:object|marker|point|entity|target)\s+)?'
    reversed_relation = (b + r'\s+(?:relative to|with respect to|in relation to)' + qualifier + a
                         + '|from' + qualifier + a + r'\s+(?:to|towards?)' + qualifier + b)
    if any(re.search(reversed_relation, text, flags=re.I)
           for text in [presentation.get('stem', ''), *presentation.get('conditions', ())]):
        raise ValueError('The directed relation reverses the frozen roles. Ask for A relative to B '
                         '(direction from B to A), or swap the parameters and replay the source.')


def validate_public_roles(template, parameters, presentation, answer=None):
    if not parameters or 'id' not in template or 'operator_program' in template:
        return
    _ordered_relation(template, parameters, presentation)
    if execution_template_id(template) not in DISTANCE_PROGRAMS or not {'objects', 'anchor'} <= parameters.keys():
        return
    names = distance_targets(parameters)
    camera = camera_index(parameters['anchor']) is not None
    if not camera and any(re.search(r'\b(?:from (?:the )?camera|camera (?:is (?:at )?(?:the )?)?anchor)\b',
                                    value, re.I)
                          for value in [presentation.get('stem', ''), *presentation.get('conditions', ())]):
        raise ParameterError('anchor', 'Camera-relative distances require a calibrated camera_view anchor.')
    if answer and 'sequence' in answer:
        candidates = names if camera else names[1:]
        sequence = answer['sequence']
        if len(sequence) != len(candidates) or len(set(sequence)) != len(candidates):
            raise ValueError('Rank every candidate exactly once and exclude the anchor.')
        if set(sequence) != set(candidates):
            options = {text.partition(':')[0].strip() for text in presentation.get('options', ())}
            if options != set(sequence):
                raise ValueError('Display the full set of scored candidate IDs or their bound marker IDs.')
