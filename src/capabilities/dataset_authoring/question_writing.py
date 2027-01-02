"""Public question presentation and deterministic writing admission.

These checks enforce an authoring contract, not an automated human-validity verdict.
Source generators still own measurement semantics and public-information sufficiency.
"""
import json
import re
from copy import deepcopy
from pathlib import Path
from random import Random
from capabilities import legacy_input as historic
from capabilities.task_catalog.public_parameters import public_value
from service_access.tool_names import NAMES

SCHEMA = 'benchforge.question-writing/v1'
STEP_ONLY_SCHEMA = 'benchforge.question-writing/v2'
AUTHORING_SCHEMA = 'benchforge.question-writing/v3'
DIFFICULTY_BANDS = ((1, 2, 15), (3, 4, 25), (5, 7, 35), (8, 12, 25))
DIFFICULTY_NAMESPACE = 'benchforge-question-difficulty-v1'
PUBLIC_TERMS = {
    'T_world_camera_usd': 'camera-to-world transformation matrix',
    'longest_local_span': 'Maximum local span',
    'longest_local_span_m': 'Maximum local span (meters)',
}
PUBLIC_TERM_PATTERN = re.compile(r'\b(?:' + '|'.join(PUBLIC_TERMS) + r')\b')
INTERNAL_REFERENCE = re.compile(
    r'(?:/(?:home|var|shared|tmp|root)/|[A-Za-z]:[\\/]|\b(?:cam|view|sf)_[A-Za-z0-9_]+\b)')
ENGLISH_PRODUCTION_NOTES = re.compile(
    r'\b(?:this question has (?:only )?one (?:correct |unique )?answer|accepted scene|'
    r'(?:depth )?(?:gap|difference) is (?:far|much) (?:larger|greater) than)\b', re.I)
CAPTION_PROVENANCE = re.compile(r'\baccepted\s+(?P<scene>scene)\b', re.I)
ANSWER_DISCLOSURE = re.compile(
    r'\b(?:correct\s+(?:answer|choice|option)|the\s+answer)\s+is\b'
    r'|\bcorrect\s+answer\s*[:=]'
    # A bare answer heading can also introduce a placeholder or list of allowed responses.
    r'|\b(?:correct\s+(?:choice|option)|answer)\s*[:=]\s*[\w+-]+(?:\.\d+)?(?=\s*(?:[.!?](?:\s|$)|$))'
    rf'|(?:{historic.correct}|{historic.reference}|{historic.standard}|{historic.this_question}){historic.answer}\s*(?:{historic.is_verb}|{historic.is_value}|{historic.colon}|:)'
    rf'|(?:{historic.answer}|{historic.correct_option})\s*[:{historic.colon}]',
    re.I | re.M)
DIFFICULTY_DIMENSIONS = {
    'evidence_integration': 'Combine public observations, states, or temporal evidence that are individually insufficient to answer.',
    'cross_view': 'Identify the same entity or part across camera views, utilizing spatial information from each view.',
    'reference_frame': 'Reconstruct references from known directions of observers, objects, or scenes, then transform target relations.',
    'path_constraints': 'Determine feasible routes or states by jointly applying connectivity, clearance, sequence, or budget conditions.',
    'counterfactual': 'Derive answer variations for the same task using public condition changes and state evidence.',
}
DIMENSIONS_PER_BAND = {1: 1, 3: 1, 5: 2, 8: 3}
DIFFICULTY_INSTRUCTIONS = (
    'Question slots use a fixed production seed and zero-based indexing within the template. '
    'For templates with existing inference contracts, determine the structural tier based on key steps, dependency depth, and ablation controls of the answer program. '
    'When additional structural tiers are required, assign the corresponding combination template to the same task in S1. '
    'Omit difficulty for base templates. If present use the frozen plan inputs.seed and allocated slot. '
    'Closed-loop combination templates still require replayable alternative action sequences for each omitted constraint.'
)
INSTRUCTIONS = (
    'Write new questions, options, captions, response instructions and answer labels in English. '
    'Preserve identifiers, numeric values, units, and the exact schema keys. Use only the declared case-sensitive labels. '
    'Use schema benchforge.question-writing/v3. Only a reasoning_contract requires private difficulty. '
    'If the selected template includes a reasoning_profile, fill only seed and slot for difficulty; the solution chain, number of key steps, dependency depth, and structural tier are automatically calculated by the fixed template program. The problem statement must require the candidate to complete the spatial reasoning declared by the template, without bypassing it via extra conditions or superficial clues. '
    'Submit question_spec for each item: concise natural language stem, known facts in context, and measurement rules in conditions. '
    'Include options, response instructions, and parameter_bindings identical to parameters. If observation_inputs labels every bound media slot, media_labels may be omitted. Otherwise use one media label per bound media slot, excluding assets. '
    'List the images needed to answer the question in image_display.evaluation. Put supporting previews in image_display.related. Use lists and omit related when empty. '
    'Specify source (media or assets), a zero-based index and a readable label for each entry. '
    'Marked images are placed in evaluation for answering, while base images for reference are placed in related. Depth maps and valid bitmasks are placed in evaluation if used for answering. Use observation_inputs to declare ordered images and public JSON calibration cards (public_json) or sensor manifests. '
    'First specify which image to view and what to judge. Retain only conditions necessary for answering. Clearly define coordinates, units, boundaries, and tolerances. '
    'Object names must correspond to real names or IDs in public images; naming objects out of thin air is prohibited. '
    'Use object names, IDs, or option letters from the image consistently throughout the public problem statement. Internal object IDs, camera fields, acceptance status, and generation logs remain in the records. For interactive tasks, provide necessary actions, budgets, and stopping conditions via the public interface. '
    'Centers, sampling points, and reference axes must be determinable from public evidence. Surface depth at the projected object center cannot be treated as center depth. Align text, figure numbers, markers, and attachment order item by item. '
    'Preserve the accurate template’s targets, reference frames, units, tolerances, candidates, and output contracts; rephrasing must not change the problem. '
    'Multiple-choice questions require answers submitted via public letters, numbers, or readable names. If the scoring contract binds to entity identifiers, maintain accurate mapping; prioritize establishing public markers during evidence creation. '
    'Marker directions for size comparisons must correspond to the actual measurement axes of the judge. Boundary counts must explicitly state whether boundaries are included. '
    'When actions and paths have multiple valid answers, accept based on constraints; when specific trajectory reconstruction is required, provide observations sufficient to identify that trajectory. '
    'Distractors stem from specific misjudgments in the current question. Recalculate each item using the same scoring rules to exclude synonyms, tolerance overlaps, and other valid answers. Verify correct item positions, wording, and visual shortcuts by batch. Use symbols unrelated to this question for sorting examples. Do not pre-describe actual differences or exclude existing options. For each template, answer independently using public finished products first, then verify against programmatic answers. Validate discriminative potential using standard, boundary, and single-factor counterfactual examples.'
)


# Return problem authoring modes, required fields, rules, and examples for authoring and validation.
def contract(requirements=None):
    value = {'schema': AUTHORING_SCHEMA, 'instructions': INSTRUCTIONS,
            'evidence_field': 'question_spec',
            'option_format': 'Use public text, or {id, value} with a public ID and display text. Text may also use ID: label.',
            'optional_fields': ['image_display', 'observation_inputs', 'marker_labels', 'media_labels'],
            'marker_labels': 'For static calibrated center measurements or relations, map each measured '
                             'entity ID to a distinct short name used in the question. BenchForge can publish '
                             'the required marker image from visible certified projections. You may also '
                             'provide your own marker image using observation_inputs.',
            'assessment_input_contract': {
                'schema': 'benchforge.assessment-input/v1',
                'scope': 'Frozen by the selected template version and applied by the packet projector.',
                'fields': ['target_capability', 'allowed_roles', 'required_roles',
                           'target_roles', 'forbidden_json_fields', 'calibration_fields',
                           'feedback_fields'],
                'enforcement': 'Immutable per template version. Item authors cannot expand the approved roles.',
            },
            'observation_inputs': {'source': 'media or assets', 'index': 'zero-based public file index',
                                   'label': 'public observation title', 'timestamp_s': 'optional simulation time',
                                   'representation': 'One string per entry: image, public_json, sensor_table or sensor_files.',
                                   'example': {'source': 'media', 'index': 0, 'label': 'Figure 1',
                                               'representation': 'image'},
                                   'role': 'Use an allowed role from the selected template input contract. '
                                           'A static depth map, marker overlay or mask is an image. '
                                           'Use sensor_table and sensor_files only for registered sensor manifests.',
                                   'calibration': (
                                       'For a matching certified RGB frame, leave the calibration reference out to let S4 '
                                       'publish it from the capture. To supply a custom calibration, bind its actual public '
                                       'JSON file with role=calibration and the benchforge.camera-calibration/v1 schema.'
                                   ),
                                   'camera_pose': {
                                       'scope': 'Optional raw calibration for the matching public media image. '
                                                'Required by metric camera pose operators. '
                                                'The values must match the accepted capture.',
                                       'position_world_m': 'required camera position, world XYZ in metres',
                                       'forward_world': 'optional unit camera forward direction in world XYZ',
                                       'entity_centers_world_m': 'optional named entity centers in world XYZ metres',
                                   }},
            'difficulty': {
                'instructions': DIFFICULTY_INSTRUCTIONS,
                'verified_program': {
                'record_fields': ['seed', 'slot'],
                'profile_fields': ['critical_step_count', 'critical_dependency_depth',
                                   'required_reasoning', 'structural_band'],
                'selection': 'S1 allocates question counts across approved template versions by structural_band; each selected version has one measured difficulty class.',
                'source': 'derived from the selected immutable answer program and its omission controls',
            },
            'scope': 'Private authoring and S4 validation. Fixed program and omission controls provide the measured structure. Legacy author traces are accepted as optional metadata.',
            },
            'image_display': {
                'evaluation': [{'source': 'assets', 'index': 0, 'label': 'Figure 1: Center Marker Diagram'}],
                'related': [{'source': 'media', 'index': 0, 'label': 'Same-camera real-shot base image'}],
            },
            'required_fields': ['stem', 'context', 'conditions', 'options', 'response', 'parameter_bindings'],
            'media_labels': 'Use one label per media slot, or label all media indices in observation_inputs.',
            'example': {'schema': AUTHORING_SCHEMA, 'stem': 'Look at Figure 1: On which side of marker B is the object marked A?',
                        'context': ['Numbers in the figure are used to identify objects.'],
                        'conditions': ['Use the image as reference and determine direction based on the central marker in the figure.'],
                        'options': ['Left Side', 'Right Side', 'Above', 'Below'],
                        'response': 'Submit one direction according to the current template’s output contract.',
                        'media_labels': ['Figure 1: Scene and object center markers'],
                        'parameter_bindings': 'copy the exact evidence parameters object'},
            'validation_scope': 'writing structure and exact source bindings; human answerability requires real media review'}
    from capabilities.task_catalog.observation_contracts import sensor_channels

    requirements = requirements or {}
    sensors = sensor_channels(requirements.get('channels', ()))
    value['conditional_fields'] = {
        'difficulty': 'Required for reasoning_contract only. Copy inputs.seed from the plan and the allocated slot.',
        'observation_inputs': 'Required when the frozen template needs imu, contact or rgbd_point_cloud; '
                              'otherwise optional. Each sensor entry references a public JSON manifest in assets. '
                              'For other public JSON, use public_json and reference the published asset.',
    }
    if sensors:
        value['optional_fields'].remove('observation_inputs')
        value['required_observation_channels'] = sorted(sensors)
        value['required_evidence_fields'] = ['question_spec.observation_inputs']
        value['observation_requirements'] = deepcopy(requirements)
        representations = requirements.get('sensor_representations') or {}
        if not isinstance(representations, dict):
            # Older callers supplied an ordered list of accepted formats.
            preferred = next((mode for mode in representations if mode in ('sensor_table', 'sensor_files')),
                             'sensor_table')
            representations = dict.fromkeys(sensors, preferred)
        example = value['example']
        entries = []
        if 'rgb' in requirements['channels'] or 'rgb_marked' in requirements['channels']:
            entries.append({'source': 'media', 'index': 0, 'label': example['media_labels'][0],
                            'representation': 'image'})
        else:
            example['media_labels'] = []
        for index, channel in enumerate(sorted(sensors)):
            entries.append({'source': 'assets', 'index': index, 'label': f'Synchronized {channel} recording',
                            'representation': representations.get(channel, 'sensor_table')})
        example['observation_inputs'] = entries
        value['observation_inputs']['sensor_manifest'] = (
            'Copy the public manifest exported from the certified sensor episode, including its channel, '
            'clock, frame and units. Each required channel must have a corresponding declared public asset.'
        )
    return value




def difficulty_target(seed, template_id, slot):
    # Use a dedicated random stream so retries and worker scheduling cannot change the target.
    if type(seed) is not int or type(slot) is not int or slot < 0:
        raise ValueError('Difficulty requires an integer seed and a nonnegative integer slot')
    draw = Random(f'{DIFFICULTY_NAMESPACE}:{seed}:{template_id}:{slot}').randrange(100)
    for low, high, weight in DIFFICULTY_BANDS:
        if draw < weight:
            return low, high
        draw -= weight


def difficulty_dimensions(seed, template_id, slot, scope):
    if not isinstance(scope, dict) or set(scope) != set(DIFFICULTY_DIMENSIONS):
        raise ValueError('Difficulty dimension_scope must cover each registered dimension')
    eligible = []
    for name in DIFFICULTY_DIMENSIONS:
        entry = scope[name]
        if (not isinstance(entry, dict) or set(entry) != {'eligible', 'reason'}
                or type(entry['eligible']) is not bool
                or not isinstance(entry['reason'], str) or not entry['reason'].strip()):
            raise ValueError('Each difficulty dimension requires eligible and a task-specific reason')
        if entry['eligible']:
            eligible.append(name)
    if not eligible:
        raise ValueError('Declare at least one applicable difficulty dimension')
    low, _ = difficulty_target(seed, template_id, slot)
    rng = Random(f'{DIFFICULTY_NAMESPACE}:dimensions:{seed}:{template_id}:{slot}')
    return rng.sample(eligible, min(DIMENSIONS_PER_BAND[low], len(eligible)))


def validate_difficulty(spec, template_id, seed, *, template=None):
    if template and template.get('reasoning_contract'):
        record = spec.get('difficulty')
        if not isinstance(record, dict) or set(record) != {'seed', 'slot'}:
            raise ValueError('Verified-program difficulty needs only the production seed and a unique slot')
        if record['seed'] != seed or type(record['slot']) is not int or record['slot'] < 0:
            raise ValueError(f'Verified-program difficulty needs the production seed (inputs.seed={seed}) and a nonnegative slot')
        profile = template['reasoning_profile']
        count = profile['critical_step_count']
        depth = profile['critical_dependency_depth']
        from capabilities.task_catalog.composed_templates import structural_band

        band = structural_band(profile)
        return {
            **record,
            'target_steps': [count, count],
            'dependency_depth': profile['dependency_depth'],
            'reasoning_step_count': profile['reasoning_step_count'],
            'critical_step_count': count,
            'critical_dependency_depth': depth,
            'required_reasoning': list(profile['required_reasoning']),
            'structural_band': band,
            'verification': 'fixed_operator_program_and_omission_controls',
        }
    record = spec.get('difficulty')
    if record is None:
        return None
    if (not isinstance(record, dict) or not {'seed', 'slot'} <= record.keys()
            or set(record) - {'seed', 'slot', 'steps', 'dimension_scope'}
            or record['seed'] != seed or type(record['slot']) is not int or record['slot'] < 0):
        raise ValueError(f'Question difficulty needs the production seed (inputs.seed={seed}) and a nonnegative slot. '
                         'Omit the optional difficulty object or supply seed and a unique zero-based '
                         'slot within the template. A seed alone is incomplete.')
    from capabilities.task_catalog.execution_support import fixed_program

    # Legacy traces describe author intent. Only the executable contract may
    # establish a difficulty band, so single-program items carry no band claim.
    return {'seed': seed, 'slot': record['slot'], 'answer_program': fixed_program(template_id),
            'verification': 'fixed_answer_program'}

# Verify consistency between question stems, answer rules, media tags, and raw parameter bindings.
def normalize_public_text(text):
    if INTERNAL_REFERENCE.search(text):
        raise ValueError('Internal paths, run IDs and camera codes do not belong in public question text')
    if ANSWER_DISCLOSURE.search(text):
        raise ValueError('Public question contains a direct answer disclosure')
    return PUBLIC_TERM_PATTERN.sub(lambda match: PUBLIC_TERMS[match[0]], text).strip()


def _public_option_text(value, *, ordered_ids=False):
    if isinstance(value, str) and value.lstrip().startswith('{'):
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict) and {'id', 'value'} & decoded.keys():
            value = decoded
    if isinstance(value, str) and value.strip():
        return value
    if ordered_ids and isinstance(value, dict) and value.keys() == {'id', 'value'}:
        ids = value['value']
        if isinstance(ids, list):
            if not ids or not all(isinstance(identifier, str) and identifier.strip() for identifier in ids):
                raise ValueError('An ordered alternative needs a nonempty list of text IDs')
            value = {**value, 'value': ', '.join(identifier.strip() for identifier in ids)}
    if (not isinstance(value, dict) or value.keys() != {'id', 'value'}
            or any(not isinstance(text, str) or not text.strip() for text in value.values())):
        raise ValueError('question_spec.options must contain public text or id/value pairs with text')
    identifier, label = value['id'].strip(), value['value'].strip()
    if ':' in identifier or historic.colon in identifier:
        raise ValueError('A public option ID cannot contain the ID and label separator')
    return f'{identifier}: {label}'


def normalize_authored_options(spec, *, ordered_ids=False):
    """Normalize incoming choices once, before freezing evidence and controls."""
    options = spec.get('options')
    if not isinstance(options, list):
        return
    spec['options'] = [_public_option_text(option, ordered_ids=ordered_ids) for option in options]


_ORDERED_ID_SEPARATOR = re.compile(
    r"""\s*,?\s+separated by (?:'[^']+'|"[^"]+"|commas?|arrows?|semicolons?|spaces?)(?=\s|[,.!?]|$)""",
    re.IGNORECASE,
)
_EXACT_OPTION_TEXT = re.compile(
    r'\s*,?\s+exactly as (?:one of )?the (?:(?:\w+|[0-9]+) )?listed options?',
    re.IGNORECASE,
)


def bind_ordered_response(spec):
    """Keep authored ordering rules while making the scored representation explicit."""
    response = spec.get('response')
    if not isinstance(response, str):
        return
    from capabilities.dataset_authoring.quality import _ORDERED_CHOICE

    # A standalone choice-format instruction carries no ordering semantics.
    # Replace it only when the rest is punctuation or an explicit key list.
    conditions = spec.get('conditions')
    if isinstance(conditions, list) and all(isinstance(text, str) for text in conditions):
        spec['conditions'] = [
            'Provide the complete ordered sequence of IDs.'
            if (match := _ORDERED_CHOICE.match(text)) and not text[match.end():].strip(' .!')
            else text for text in conditions]
    letter = _ORDERED_CHOICE.match(response)
    if letter and re.fullmatch(r'\s*(?:\([a-z](?:(?:\s*[,]?\s*(?:or\s+|and\s+)?)[a-z])+\))?\s*[.!?]?\s*',
                               response[letter.end():], flags=re.IGNORECASE):
        spec['response'] = ('Return a JSON object with the field "sequence" containing the ordered ID array '
                            'shown by your chosen alternative.')
        return
    revised = _ORDERED_ID_SEPARATOR.sub('', response)
    revised = _EXACT_OPTION_TEXT.sub(' in the order shown by your chosen option', revised)
    revised = re.sub(r'\b(?:comma|arrow|semicolon|space)[ -]separated\s+', '', revised, flags=re.IGNORECASE)
    if revised == response:
        return
    revised = revised.rstrip('. ') + '.'
    spec['response'] = revised + ' Return a JSON object with the field "sequence" containing the ordered ID array.'


def bound_media_labels(spec, media_count):
    """Use complete indexed media captions when the legacy caption list is redundant."""
    labels = spec.get('media_labels')
    if isinstance(labels, list) and len(labels) == media_count:
        return labels
    entries = spec.get('observation_inputs')
    if not isinstance(entries, list) or not entries:
        return labels
    indexed = {}
    for ref in entries:
        if not isinstance(ref, dict) or ref.get('source') != 'media':
            continue
        index, label = ref.get('index'), ref.get('label')
        if (type(index) is not int or not 0 <= index < media_count or index in indexed
                or not isinstance(label, str) or not label.strip()):
            return labels
        indexed[index] = label
    if len(indexed) == media_count:
        return [indexed[index] for index in range(media_count)]
    return labels


def public_caption(text):
    """Remove an internal provenance adjective from a public file caption."""
    def replace(match):
        scene = match['scene']
        return scene.capitalize() if match[0][0].isupper() else scene

    return normalize_public_text(CAPTION_PROVENANCE.sub(replace, text))


_WRITING_PLACEHOLDER = re.compile(r'\{\{[A-Za-z_]\w*\}\}|\{[A-Za-z_]\w*\}')


def _literal_question_text(field, text):
    def replace(match):
        if match[0].startswith('{{'):
            return match[0][1:-1]
        start = max(0, match.start() - 16)
        fragment = text[start:match.end() + 16]
        raise ValueError(f'Unbound question writing parameter {match[0]} in {field} at character '
                         f'{match.start() + 1} near {fragment!r}. Supply a concrete value. '
                         'For literal notation use doubled braces, e.g. c{{col}}_{{row}}.')
    return _WRITING_PLACEHOLDER.sub(replace, text)


def validate_spec(spec, parameters, media_count, assets=()):
    if not isinstance(spec, dict):
        raise ValueError(f'Source evidence needs question_spec; read {NAMES["pipeline_catalog"]} section=plan_template, field question_authoring')
    problems = []
    if 'schema' in spec and spec['schema'] not in (SCHEMA, STEP_ONLY_SCHEMA, AUTHORING_SCHEMA):
        problems.append('Unsupported question_spec.schema; use ' + AUTHORING_SCHEMA)
    if spec.get('parameter_bindings') != parameters:
        problems.append('question_spec.parameter_bindings must preserve the exact source parameters')
    if (labels := bound_media_labels(spec, media_count)) is not None and labels != spec.get('media_labels'):
        spec = {**spec, 'media_labels': labels}
    for key in ('stem', 'response'):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            problems.append(f'question_spec.{key} needs concrete text')
    for key in ('context', 'conditions', 'options', 'media_labels'):
        if not isinstance(spec.get(key), list) or not all(isinstance(value, str) and value.strip() for value in spec[key]):
            problems.append(f'question_spec.{key} must be a list of concrete public text')
    if spec.get('conditions') == []:
        problems.append('question_spec.conditions must state the measurement rules')
    if isinstance(labels, list) and len(labels) != media_count:
        problems.append(f'question_spec.media_labels must describe every public media item in order '
                        f'(expected {media_count}, received {len(labels)}). '
                        'List labels for media only; declare additional assets with observation_inputs.')
    if problems:
        raise ValueError('; '.join(problems))
    spec = dict(spec)
    for key in ('stem', 'response'):
        spec[key] = _literal_question_text('question_spec.' + key, spec[key])
    for key in ('context', 'conditions', 'options', 'media_labels'):
        spec[key] = [_literal_question_text(f'question_spec.{key}[{index}]', text)
                     for index, text in enumerate(spec[key])]
    captions = [public_caption(label) for label in spec['media_labels']]
    main = '\n'.join([spec['stem'], *spec['context'], *spec['conditions']])
    public = '\n'.join([main, spec['response'], *spec['options'], *captions])
    if INTERNAL_REFERENCE.search(public):
        raise ValueError('Internal paths, run IDs and camera codes do not belong in public question text')
    if ENGLISH_PRODUCTION_NOTES.search(public) or re.search(f'{historic.unique_answer}|{historic.this_question}.{{0,24}}(?:{historic.gap}|{historic.difference}|{historic.depth_difference}){historic.far_greater}|{historic.accepted_scene}', public):
        raise ValueError('Remove production notes and statements that reveal the answer margin')
    if ANSWER_DISCLOSURE.search(public):
        raise ValueError('Public question contains a direct answer disclosure')
    if len(set(spec['options'])) != len(spec['options']):
        raise ValueError('Question options must be distinct')
    # Historic input schemas retain their original evidence and normalize to the public format.
    presentation = {'schema': AUTHORING_SCHEMA, **{key: deepcopy(spec[key]) for key in
                    ('stem', 'context', 'conditions', 'options', 'response', 'media_labels')}}
    for key in ('stem', 'response'):
        presentation[key] = re.sub(rf'([{historic.question_mark}?])[{historic.period}.]', r'\1', normalize_public_text(presentation[key]))
    for key in ('context', 'conditions', 'options'):
        presentation[key] = [normalize_public_text(value) for value in presentation[key]]
    presentation['media_labels'] = captions
    if isinstance(parameters, dict) and {'order_axis', 'query', 'facts'} <= parameters.keys():
        from capabilities.dataset_authoring.label_domains import order_instruction

        instruction = order_instruction(parameters)
        if normalize_public_text(instruction) != instruction:
            raise ValueError('Use public names and labels in order_axis and query')
        if instruction not in presentation['conditions']:
            presentation['conditions'].append(instruction)
    if len(set(presentation['options'])) != len(presentation['options']):
        raise ValueError('Question options must be distinct')
    from capabilities.dataset_authoring.observation_inputs import validate

    entries = deepcopy(spec.get('observation_inputs'))
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict):
                representation = entry.get('representation')
                if isinstance(representation, list) and len(representation) == 1:
                    entry['representation'] = representation[0]
    if 'image_display' in spec:
        display = spec['image_display']
        if (not isinstance(display, dict) or 'evaluation' not in display
                or set(display) - {'evaluation', 'related'}):
            raise ValueError('question_spec.image_display needs an evaluation list and optional related list')
        counts = {'media': media_count, 'assets': len(assets)}
        normalized = {'evaluation': [], 'related': []}
        legacy_observations = []
        legacy_json = False
        seen = {}
        for group in normalized:
            if not isinstance(display.get(group, []), list):
                raise ValueError(f'question_spec.image_display.{group} must be a list')
            for position, entry in enumerate(display.get(group, [])):
                field = f'question_spec.image_display.{group}[{position}]'
                if not isinstance(entry, dict) or set(entry) != {'source', 'index', 'label'}:
                    raise ValueError(f'{field} requires exactly source, index and label')
                source, index, label = entry['source'], entry['index'], entry['label']
                if source not in ('media', 'assets'):
                    raise ValueError(f'{field}.source must be media or assets')
                if not counts[source]:
                    raise ValueError(f'{field} references empty {source}. Attach the public file first '
                                     'or refer to its position in the correct list.')
                if type(index) is not int or not 0 <= index < counts[source]:
                    raise ValueError(f'{field}.index must be a zero-based integer from 0 to '
                                     f'{counts[source] - 1} within {source}, received {str(index)[:48]!r}')
                if not isinstance(label, str) or not label.strip():
                    raise ValueError(f'{field}.label needs a nonempty public caption')
                identity = (source, index)
                ref = {**entry, 'label': public_caption(_literal_question_text(field + '.label', label))}
                if identity in seen:
                    if seen[identity] == (group, ref['label']):
                        continue
                    raise ValueError('Each public file may be assigned once in image_display')
                seen[identity] = (group, ref['label'])
                suffix = Path(assets[index]).suffix.lower() if source == 'assets' else None
                if suffix == '.json' and group == 'evaluation' and 'observation_inputs' not in spec:
                    legacy_observations.append({**ref, 'representation': 'public_json'})
                    legacy_json = True
                    continue
                if suffix is not None and suffix not in {
                    '.bmp', '.gif', '.jpeg', '.jpg', '.png', '.svg', '.tif', '.tiff', '.webp',
                    '.avi', '.m4v', '.mkv', '.mov', '.mp4', '.webm',
                }:
                    raise ValueError('image_display assets must be images or videos')
                normalized[group].append(ref)
                if group == 'evaluation':
                    legacy_observations.append({**ref, 'representation': 'image'})
        presentation['image_display'] = normalized
        if legacy_json:
            entries = legacy_observations
    if entries is not None or 'observation_inputs' in spec:
        validate(entries, media_count, assets)
        for index, entry in enumerate(entries):
            field = f'question_spec.observation_inputs[{index}].label'
            entry['label'] = public_caption(_literal_question_text(field, entry['label']))
        if 'image_display' in presentation:
            image_order = [(entry['source'], entry['index'], entry['label']) for entry in entries
                           if entry['representation'] == 'image']
            display_order = [(entry['source'], entry['index'], entry['label'])
                             for entry in presentation['image_display']['evaluation']]
            if image_order != display_order:
                # Typed observation inputs already drive the evaluator. A
                # legacy display list can list its primary images only.
                display_ids = {entry[:2] for entry in display_order}
                shared = [entry for entry in image_order if entry[:2] in display_ids]
                related = {(entry['source'], entry['index'])
                           for entry in presentation['image_display']['related']}
                if (len(shared) != len(display_order) or any(entry[:2] in related for entry in image_order)
                        or any(observed[:2] != displayed[:2]
                               or not (observed[2] == displayed[2] or observed[2].startswith(displayed[2] + ' '))
                               for observed, displayed in zip(shared, display_order))):
                    raise ValueError(
                        'observation_inputs images must match image_display.evaluation order and labels. '
                        'Use the same source, zero-based index and public label for each primary image. '
                        'Preserve the accepted order and keep related images out of evaluation.')
                presentation['image_display']['evaluation'] = [
                    {'source': source, 'index': index, 'label': label} for source, index, label in image_order]
        presentation['observation_inputs'] = entries
    return presentation


_PRIVATE_FIELDS = {
    'answer', 'answers', 'answerkey', 'answerselector', 'benchmarkanswer', 'benchforgederivedanswer',
    'correctanswer', 'correctchoice', 'correctchoiceid', 'correctindex', 'correctoption', 'correctoptionid',
    'isgold', 'iscorrect', 'groundtruth', 'gold', 'goldanswer', 'referenceanswer', 'solution',
    'oracle', 'oracledetail', 'authority', 'verifierprivate', 'private', 'privateinformation',
    'hiddeninformation', 'hiddenanswer', 'hiddenstate', 'hidden', 'privateanswer', 'privateanswers',
    'correctanswerindex', 'correctchoiceindex', 'correctoptionindex', 'correctanswerid',
    'objectsgt', 'objectgt', 'pointworld', 'settledcenterm', 'sizexyzm', 'worldtransform',
}


class PublicMetadataError(ValueError):
    def __init__(self, field, detail):
        self.field = field
        super().__init__(f'Public {field} {detail}')


def validate_public_metadata(value, *, field='metadata', forbidden=()):
    """Use the same private-field boundary for declarations, attachments and release."""
    if isinstance(value, dict):
        for key, child in value.items():
            name = str(key).casefold()
            if name in forbidden or re.sub('[^a-z0-9]', '', name) in _PRIVATE_FIELDS:
                raise PublicMetadataError(field, 'contains private answer or object-truth fields. '
                                          'Keep answers and hidden information in the authority source.')
            validate_public_metadata(child, field=field, forbidden=forbidden)
    elif isinstance(value, (list, tuple)):
        for child in value:
            validate_public_metadata(child, field=field, forbidden=forbidden)
    elif isinstance(value, str) and ANSWER_DISCLOSURE.search(value):
        raise PublicMetadataError(field, 'contains a direct answer disclosure')


def public_information(value):
    """A template policy may describe both audiences. Publish only its student declarations."""
    if isinstance(value, dict) and 'model_visible' in value and 'verifier_private' in value:
        value = {key: item for key, item in value.items() if key != 'verifier_private'}
    validate_public_metadata(value, field='provided_information')
    return value


def validate_public_declarations(row):
    for key in ('provided_information', 'reference_frame', 'history_access_mode'):
        validate_public_metadata(row.get(key), field=key)



def internal_reference_mentions(presentation, parameters):
    """Find parameter IDs appearing in prose, excluding displayed answer keys."""
    def labels(value):
        if isinstance(value, dict):
            for child in value.values():
                yield from labels(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                yield from labels(child)
        elif isinstance(value, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+', value):
            yield value

    prose = ' '.join([presentation['stem'], *presentation['context'], *presentation['conditions']])
    return tuple(sorted({label for label in labels(parameters)
                         if re.search(r'(?<![A-Za-z0-9_])' + re.escape(label) + r'(?![A-Za-z0-9_])', prose)}))

def requires_wording_review(template, presentation, parameters):
    """Allow equivalent prompt formatting. Independently verify custom wording."""
    from capabilities.task_catalog.composed_templates import render_prompt

    normalized = lambda text: ' '.join(text.split())
    try:
        expected = normalized(render_prompt(template, parameters))
    except (ValueError, KeyError, TypeError):
        return True
    actual = normalized(' '.join([presentation['stem'], *presentation['conditions']]))
    joined = normalized(''.join([presentation['stem'], *presentation['conditions']]))
    # Additional free-form context can disclose the result or change the task.
    canonical_response = {
        'choice': 'Mark only the selected option.', 'numeric': 'Write values with units.',
        'ordered_ids': 'Write the markers in the figure in the required order, separated by commas.',
    }.get(template.get('output_kind'), 'Answer according to question requirements.')
    options_need_review = any(':' in option or historic.colon in option for option in presentation['options'])
    return (bool(presentation['context']) or expected not in (actual, joined)
            or presentation['response'] != canonical_response or options_need_review)


def parameter_spec(template, sample):
    """Parameter generators use already reviewed public parameters and marked media."""
    text = template['prompt_template'].format_map({key: public_value(value) for key, value in sample['parameters'].items()})
    parts = [part.strip() for part in re.split(rf'(?<=[{historic.question_mark}?{historic.period}])', text) if part.strip()]
    stem, *conditions = parts
    options = []
    if template.get('output_kind') == 'choice':
        options = [row['id'] for row in sample['source'].get('objects', [])]
        if template.get('task_id') == 'C04':
            options = options[1:]
    return {'schema': AUTHORING_SCHEMA, 'stem': stem, 'context': [],
            'conditions': conditions or [public_value(sample['reference_frame'])], 'options': options,
            'response': {
                'choice': 'Mark only the selected option.',
                'numeric': 'Write values with units.',
                'ordered_ids': 'Write the markers in the figure in the required order, separated by commas.',
            }.get(template.get('output_kind'), 'Answer according to question requirements.'),
            'media_labels': [f'Figure {index + 1}: Public Observations' for index in range(len(sample['media']))],
            'parameter_bindings': sample['parameters']}


# Combine stem, conditions, options, and response methods into a complete question face.
def question_text(presentation):
    from capabilities.dataset_authoring.assessment_input_contracts import allows_camera_pose
    from capabilities.dataset_authoring.observation_inputs import camera_pose_lines

    parts = [presentation['stem']]
    for key, title in [('context', 'Known Conditions'), ('conditions', 'Answering Rules'), ('options', 'Options')]:
        lines = presentation[key]
        if key == 'context' and ('assessment_input_contract' not in presentation or allows_camera_pose(presentation)):
            lines = [*lines, *camera_pose_lines(presentation.get('observation_inputs', ()))]
        if lines:
            parts.append(title + ':\n' + '\n'.join('- ' + value for value in lines))
    parts.append('Answer Method: ' + presentation['response'])
    return '\n\n'.join(parts)


def require_no_visibility_answer_hint(presentation):
    """Reject numerical mask-count disclosures in a visibility recognition item."""
    for text in [presentation['stem'], *presentation['context'], *presentation['conditions']]:
        if re.search(f'{historic.mask_pixel_count}\\s*(?:{historic.respectively})?{historic.is_value}\\s*\\d', text) or re.search(
                r'instance mask pixel counts?(?: for (?:the )?(?:two |both )?(?:images|views))?\s*(?:are|=)\s*\d', text, re.I):
            raise ValueError('Public visibility question discloses the answer through numerical instance-mask pixel counts')


def require_independent_visibility_reference(media, assets, *, references=()):
    """Reject target references that are evaluated frames with only a local annotation."""
    from PIL import Image, ImageChops

    reference_paths = [Path(path) for path in assets if Path(path).name == 'target_reference.png']
    for reference_path in dict.fromkeys([*reference_paths, *references]):
        with Image.open(reference_path) as source:
            reference = source.convert('RGB')
        for index, media_path in enumerate(media, 1):
            with Image.open(media_path) as source:
                if source.size != reference.size:
                    continue
                observation = source.convert('RGB')
            bbox = ImageChops.difference(reference, observation).getbbox()
            if bbox is not None:
                changed_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                if changed_area > .02 * reference.width * reference.height:
                    continue
            raise ValueError(f'The target reference is identical to evaluated image {index} outside '
                             'a small annotation region; use an independent observation of the same target')
