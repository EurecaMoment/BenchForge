"""Bind authoritative operands to their solver, public wording and answer vocabulary."""
import math
import re

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import ParameterError, PublicInputGap
from capabilities.dataset_authoring.measurement_inputs import check_operands, check_view_index
from capabilities.task_catalog.measurement_roles import (
    DISTANCE_PROGRAMS, METRIC_BOX_PROGRAMS, SOLID_VOLUME_PROGRAM, WORLD_DIRECTION,
)
from capabilities.task_catalog.observation_contracts import execution_template_id


METRIC_INPUT_POLICY = 'benchforge.public-metric-input/v2'


# These predicates are part of the measurement, including when a wording
# variant or a presentation-only repair replaces all authored conditions.
AXIS_RULE = ('Compare the three world XYZ components of the subject center minus the reference center. '
             'Use the signed axis with the largest absolute component.')
REACH_RULE = ('Use the closed zero-width segment from the tool origin to the contact point. '
              'Its length must be at most the maximum reach. Any contact with a listed obstacle '
              'blocks extension, including at either endpoint.')
VISIBILITY_RULE = 'An object is visible in a view if at least one pixel of that object appears, including partial views.'
REGION_RULE = ('Select only the listed candidate IDs whose projected centers lie in the polygon. '
               'Edges and vertices are included.')

_RULES = {
    'C24-T01': AXIS_RULE, 'C32-T01': AXIS_RULE, 'C10-T03': REACH_RULE,
    'C28-T03': VISIBILITY_RULE, 'C63-T03': VISIBILITY_RULE, 'C68-T01': REGION_RULE,
}

# Only reject explicit contrary instructions. Free prose and unrecognised
# paraphrases still undergo the independent review.
_CONFLICTS = {
    AXIS_RULE: re.compile(
        r'\b(?:only (?:compare|use|consider)|ignore all but|solely (?:on|by)) (?:the )?'
        r'(?:height|elevation|vertical|[xyz](?:[- ]axis|[- ]coordinate))\b|'
        r'\b(?:height|elevation|vertical component|[xyz][ -]axis) only\b|'
        r'\b(?:compare|use|consider) only (?:the )?(?:heights?|vertical|[xyz][ -](?:axis|coordinate))\b|'
        r'\b(?:above or below|higher or lower|left or right|in front of or behind)\b|'
        r'\b(?:ignore|disregard) (?:the )?[xyz](?:[ /,]+(?:and )?[xyz])?[- ](?:axes|axis|components?)\b', re.I),
    REACH_RULE: re.compile(
        r'\b(?:touch(?:ing)?|contact|tangency)\b(?:(?!\b(?:not|never)\b)[^.;\n]){0,60}\b(?:is |are )?'
        r'(?:allowed|permitted|acceptable|ignored|does not (?:count|block))\b|'
        r'\b(?:ignore|allow|exclude|permit) (?:\w+[ -]){0,5}(?:contact|touching|endpoint)\b|'
        r'\b(?:only (?:a )?penetration|penetration (?:greater than|exceeding|threshold)|'
        r'open segment|excluding (?:the )?(?:target|endpoint))\b', re.I),
    VISIBILITY_RULE: re.compile(
        r'\b(?:clearly (?:visible|identifiable|recognizable|recognisable|identify|identified|recognize|recognized)|'
        r'(?:only|must be) fully visible|exclude partial(?:ly visible)? (?:views|objects))\b', re.I),
    REGION_RULE: re.compile(
        r'\b(?:strictly (?:inside|within)|(?:exclude|ignore) (?:the )?(?:polygon )?boundar(?:y|ies)|'
        r'(?:boundar(?:y|ies)|edges?|vertices) (?:\w+ ){0,3}(?:excluded|ignored|do(?:es)? not count))\b', re.I),
}


def _measurement_rule(template):
    if 'operator_program' in template:
        program = template['operator_program'] or {}
        result = program.get('result', {}).get('ids')
        if result and any(step['id'] == result and step['op'] == 'visible_entity_ids'
                          for step in program['steps']):
            return VISIBILITY_RULE
        return None
    return _RULES.get(execution_template_id(template))


def bind_public_rule(template, parameters, spec):
    """Render the fixed predicate, preserving the author's wording and input data."""
    rule = _measurement_rule(template)
    if 'operator_program' not in template and execution_template_id(template) == 'C28-T01':
        from capabilities.dataset_authoring.visibility_publication import visibility_rule

        rule = visibility_rule(parameters, spec)
        if rule and isinstance(spec.get('conditions', []), list):
            conditions = spec.get('conditions', [])
            if rule not in conditions:
                spec['conditions'] = [*conditions, rule]
        return
    if not rule:
        return
    conditions = spec.get('conditions')
    if isinstance(conditions, list) and conditions and rule not in conditions:
        spec['conditions'] = [*conditions, rule]
    if rule == REACH_RULE and {'base', 'target', 'reach', 'scene'} <= parameters.keys():
        from capabilities.dataset_authoring.stock_early_geometry import reach_public_context

        if isinstance(parameters['scene'], dict) and 'obstacles_m' in parameters['scene']:
            context = spec.get('context', [])
            if isinstance(context, list):
                facts = reach_public_context(parameters)
                spec['context'] = [*context, *(line for line in facts if line not in context)]


def _check_measurement_rule(template, presentation):
    rule = _measurement_rule(template)
    if not rule:
        return
    for line in (presentation.get('stem'), *(presentation.get('conditions') or ()),
                 *(presentation.get('context') or ()), presentation.get('response')):
        if not isinstance(line, str) or line == rule:
            continue
        if _CONFLICTS[rule].search(line):
            raise ValueError('Revise the public measurement rule or choose a matching operator. ' + rule)
        if rule == AXIS_RULE and re.search(r'\b(?:return|choose|answer|only)\b', line, re.I):
            signed = re.findall(r'[+\-−]([XYZ])\b', line, re.I)
            if len(signed) >= 2 and len({axis.upper() for axis in signed}) == 1:
                raise ValueError('A single signed axis cannot define the three-axis comparison. ' + rule)


def public_candidate_id(option):
    """Use an expressly declared entity ID or the standard ID: label syntax."""
    if not isinstance(option, str):
        raise ValueError('List each option as its scored ID, optionally followed by ": label".')
    tag = re.search(r'\((?:entity\s+)?id\s*:\s*([^()]+)\)\s*$', option, re.I)
    identifier = (tag[1] if tag else option.partition(':')[0]).strip()
    if not identifier:
        raise ValueError('Each public option needs a scored ID.')
    return identifier


def _check_public_ids(template, parameters, presentation, answer):
    """Set scorers use IDs verbatim. A displayed roster must cover every selected ID."""
    options = presentation.get('options')
    if not options or template.get('output_kind') != 'id_set':
        return
    identifiers = [public_candidate_id(option) for option in options]
    domain = set(identifiers)
    if len(domain) != len(identifiers):
        raise ValueError('Use each scored candidate ID exactly once in the public options.')
    if answer and isinstance(answer, dict) and not set(answer.get('ids', ())) <= domain:
        raise ValueError('A scored ID is absent from the public options. List each candidate as ID: label '
                         'and ask for IDs. Bind the full candidate set before replay.')
    if 'operator_program' in template:
        return
    program = execution_template_id(template)
    if program == 'C63-T03' and 'viewpoints' in parameters:
        from capabilities.dataset_authoring.route_graph import labeled_values

        expected = {key for key, _ in labeled_values(parameters['viewpoints'], 'viewpoints')}
        if expected != domain:
            raise ParameterError('viewpoints', 'Use exactly the displayed viewpoint IDs as keys.')
    if program in ('C68-T01', 'C24-T03') and 'candidates' in parameters:
        if program == 'C24-T03':
            domain -= {'None', parameters['relation']['anchor']}
        candidates = parameters['candidates']
        if (not isinstance(candidates, list) or not all(isinstance(key, str) for key in candidates)
                or len(candidates) != len(domain) or set(candidates) != domain):
            raise ParameterError('candidates', 'Use exactly the displayed candidate IDs.')


def validate_parameters(template, parameters):
    """Check each known operand as soon as it is supplied. Unbound roles remain author choices."""
    if parameters is None:
        return
    if not isinstance(parameters, dict):
        raise ParameterError('', 'Expected a named parameter object.', actual=parameters)
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import VIEW_KINDS, distinct_view_groups, matches_type

        for entry in template.get('parameters', ()):
            key, expected = entry['name'], entry.get('type')
            if key in parameters and expected and not matches_type(parameters[key], expected):
                raise ParameterError(key, f"Expected {expected}. {entry.get('domain_or_binding', '')}",
                                     actual=parameters[key])
        evidence = template.get('evidence_roles', {})
        for role in evidence.values():
            name = role.get('parameter')
            if role['kind'] in VIEW_KINDS and name in parameters:
                check_view_index(name, parameters[name])
        for group in distinct_view_groups(template['operator_program']):
            names = [evidence[role]['parameter'] for role in group]
            chosen = set()
            for name in names:
                if name not in parameters:
                    continue
                if parameters[name] in chosen:
                    raise ParameterError(name, 'Use distinct public image indices for ' + ', '.join(names))
                chosen.add(parameters[name])
        return
    if template.get('world_program'):
        from capabilities.dataset_authoring.world_program import profile_for

        if {'profile_id', 'seed', 'difficulty'} <= parameters.keys():
            profile_for(parameters)
        return
    program = execution_template_id(template)
    if program in DISTANCE_PROGRAMS and {'objects', 'anchor'} <= parameters.keys():
        distance_targets(parameters)
    check_operands(program, parameters)
    if program in ('C47-T02', 'C47-T03'):
        from capabilities.dataset_authoring.stock_support_removal import _setup

        keys = ('scene', 'support', 'object', 'physics') if program == 'C47-T02' else ('scene', 'actionA', 'actionB')
        if all(key in parameters for key in keys):
            try:
                _setup(program, parameters)
            except (KeyError, TypeError, ValueError) as error:
                raise ParameterError('scene', f'Calibrated support removal requires a beam and physics: {error}') from error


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
    if _RULES.get(execution_template_id(template)) != AXIS_RULE or 'operator_program' in template:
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


_CORNER = r'[(\[]([^)\]]+)[)\]]'
_BOX_BOUNDS = re.compile(
    rf'\b([AB])\b(?:(?!\b[AB]\b)[^=\n]){{0,100}}?(?:\bmin(?:imum)?|\blower|{historic.minimum})\s*[:=]?\s*{_CORNER}'
    rf'\s*[,;]?\s*(?:max(?:imum)?|upper|{historic.maximum})\s*[:=]?\s*{_CORNER}', re.I)
_METRE = re.compile(rf'\b(?:m|metres?|meters?)\b|(?<![{historic.unit_prefixes}]){historic.meter}', re.I)
_MILLIMETRE = re.compile(rf'\b(?:mm|millimetres?|millimeters?)\b|{historic.millimeter}', re.I)
_CENTIMETRE = re.compile(rf'\b(?:cm|centimetres?|centimeters?)\b|{historic.centimeter}', re.I)


def _metric_units(text):
    return {unit for unit, pattern in (('m', _METRE), ('mm', _MILLIMETRE), ('cm', _CENTIMETRE))
            if pattern.search(text)}


def _public_boxes(presentation):
    """Check authored public inputs independently of the private scene and parameter bindings."""
    boxes = {}
    import unicodedata

    lines = [presentation.get('stem', ''), *presentation.get('context', ()), *presentation.get('conditions', ())]
    text = unicodedata.normalize('NFKC', '\n'.join(lines))
    units = _metric_units(text)
    if 'm' not in units:
        return boxes
    for match in _BOX_BOUNDS.finditer(text):
        local_units = _metric_units(match[0])
        if local_units - {'m'}:
            raise ValueError('Declare public world bounds in metres.')
        if not local_units and len(units) != 1:
            continue
        role = match[1].upper()
        try:
            lower, upper = (tuple(float(x) for x in vector.split(',')) for vector in match.groups()[1:])
        except ValueError as error:
            raise ValueError('Each public box needs two numeric XYZ coordinates in metres.') from error
        if (len(lower) != 3 or len(upper) != 3 or not all(map(math.isfinite, lower + upper))
                or any(lo >= hi for lo, hi in zip(lower, upper))):
            raise ValueError('Each public box needs finite XYZ bounds with positive extent on every axis.')
        if role in boxes and boxes[role] != (lower, upper):
            raise ValueError(f'Conflicting public box bounds for entity {role}.')
        boxes[role] = (lower, upper)
    return boxes


def _metric_box_program(template):
    """Use the executable predicate; a projection counterexample has its own multiview contract."""
    if 'operator_program' in template or 'world_program' in template:
        return None
    program = execution_template_id(template) if 'id' in template else template.get('template_id')
    return program if program in METRIC_BOX_PROGRAMS else None


def exact_contact(template):
    return _metric_box_program(template) is not None


def contact_needs_review(template, presentation):
    # Calibrated observations may still occlude the contact surface.
    return exact_contact(template) and len(_public_boxes(presentation)) < 2


def _public_box_relation(program, presentation):
    boxes = _public_boxes(presentation)
    if len(boxes) != 2:
        return None
    from capabilities.dataset_authoring.native_primitives import _surface_overlap

    overlaps = _surface_overlap(boxes['A'], boxes['B'])
    if program == SOLID_VOLUME_PROGRAM:
        # Match cuboid_overlap, where shared faces and edges have zero volume.
        return {'value': bool(min(overlaps) > 1e-9)}
    if any(0 < abs(value) < 1e-6 for value in overlaps):
        raise ValueError('Public box bounds lie in the contact exclusion band. Check coordinate precision.')
    overlap = min(overlaps)
    if overlap < 0:
        return {'label': 'separated'}
    return {'label': 'boundary-touching' if overlap == 0 else 'volume-intersecting'}


def _check_public_contact(program, presentation, answer):
    relation = _public_box_relation(program, presentation)
    if relation is not None:
        if relation != answer:
            raise ValueError('The public box bounds contradict the measured contact relation.')
        return
    # Count only typed observations sent to the solver. A camera card with a
    # single RGB projection cannot determine the hidden extent of a solid.
    refs = presentation.get('observation_inputs', ())
    representations = {'calibration': 'public_json', 'depth': 'image'}
    roles = {ref['role'] for ref in refs if ref.get('role') in representations
             and ref.get('representation') == representations[ref['role']]}
    missing = {'depth', 'calibration'} - roles
    if missing:
        raise PublicInputGap(
            missing, 'Exact 3D contact or overlap needs public metric geometry. Supply both world-axis-aligned '
            'boxes in the public question, e.g. "Entity A/B (metres, XYZ): min = (...), max = (...)" '
            'or bind the missing calibrated depth inputs')


def validate_public_roles(template, parameters, presentation, answer=None):
    if answer is not None and (program := _metric_box_program(template)):
        _check_public_contact(program, presentation, answer)
    if 'id' not in template:
        return
    _check_public_ids(template, parameters or {}, presentation, answer)
    _check_measurement_rule(template, presentation)
    if not parameters or 'operator_program' in template:
        return
    if execution_template_id(template) == 'C28-T01':
        from capabilities.dataset_authoring.visibility_publication import validate_visibility_claims

        validate_visibility_claims(parameters, presentation, final=answer is not None)
    if _measurement_rule(template) == REACH_RULE and {'scene', 'base', 'target', 'reach'} <= parameters.keys():
        from capabilities.dataset_authoring.stock_early_geometry import reach_public_context

        facts = reach_public_context(parameters)
        context = presentation.get('context') or []
        for fact in facts:
            prefix = fact.partition(':')[0] + ':'
            if any(isinstance(line, str) and line.startswith(prefix) and line != fact for line in context):
                raise ValueError('The public reach geometry conflicts with the measured inputs. ' + fact)
            if answer is not None and fact not in context:
                raise ValueError('Restore the measured reach geometry to the public context. ' + fact)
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
