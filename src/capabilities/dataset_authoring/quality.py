"""Validate the public choice contract against the authority answer."""

from collections import Counter, defaultdict
import re
import unicodedata

from capabilities import legacy_input as historic
from capabilities.task_catalog.composed_templates import composed_answer_domain


_OPTION_LETTER = re.compile(
    r'(?:^|[.!?;:]\s+)\s*(?:[-*]\s+)?'
    r'(?:please\s+)?(?:submit|return|enter|provide|answer with|respond with|reply with)\s+'
    r'(?:(?:exactly|only)\s+)?(?:(?:one|an?|the)\s+)?(?:option|choice)\s+letter\b',
    re.I | re.M,
)


_ORDERED_CHOICE = re.compile(
    r'(?:^|[.!?;:]\s+)\s*(?:[-*]\s+)?(?:please\s+)?'
    r'(?:select|choose|submit|return|enter|provide|answer with|respond with|reply with)\s+'
    r'(?:(?:exactly|only)\s+)?(?:(?:one|an?|the)\s+)?(?:option|choice)\s+(?:letter|id|identifier)\b',
    re.I | re.M,
)


def _check_ordered_options(options, answer):
    labels, identifiers = set(), set()
    for option in options:
        identifier, separator, label = option.replace(historic.colon, ':', 1).partition(':')
        if separator:
            identifier = identifier.strip()
            if not identifier or identifier in identifiers:
                raise AnswerInstructionError('Ordered alternatives require distinct nonempty identifiers')
            identifiers.add(identifier)
        else:
            label = option
        parts = re.split(r'\s*(?:->|→|,)\s*', label.strip())
        key = tuple(' '.join(part.split()) for part in parts)
        if key in labels:
            raise DuplicateOrderedChoice('Ordered alternatives must show distinct sequences, even under different IDs')
        labels.add(key)
    # Only interpret explicit ID lists. Free-form alternatives may describe the order in prose.
    sequence = answer.get('sequence') if isinstance(answer, dict) else None
    if (sequence and labels and all(len(key) > 1 and all(re.fullmatch(r'[\w.-]+', v) for v in key)
                                   for key in labels)
            and all(isinstance(value, str) and re.fullmatch(r'[\w.-]+', value) for value in sequence)
            and tuple(sequence) not in labels):
        raise AnswerInstructionError('Include the certified ordered sequence among the alternatives')


_REVERSED_OBSERVER_RIGHT = re.compile(
    r'\bright(?:\s+axis)?\s*(?:=|is|equals)\s*(?:the\s+)?'
    r'(?:cross\(\s*up\s*,\s*forward\s*\)|up\s*(?:crossed\s+with|×|\\times)\s*forward\b)',
    re.I,
)


class AnswerInstructionError(ValueError):
    """The public wording directs solvers to a different answer format."""


class DuplicateOrderedChoice(AnswerInstructionError):
    """The sequence options differ only in their display labels."""


def validate_choice(template, answer, presentation, *, parameters=None):
    from capabilities.dataset_authoring.evidence_dependency import PublicInputGap
    from capabilities.dataset_authoring.measurement_roles import validate_public_roles

    try:
        validate_public_roles(template, parameters, presentation, answer)
    except PublicInputGap:
        raise
    except ValueError as error:
        raise AnswerInstructionError(str(error)) from error
    output = template.get('output_kind')
    instructions = [presentation.get('stem', ''), *presentation.get('context', ()),
                    *presentation.get('conditions', ()), presentation.get('response', '')]
    if (template.get('base_template_id', template.get('id')) == 'C25-T01'
            and any(_REVERSED_OBSERVER_RIGHT.search(text) for text in instructions)):
        raise AnswerInstructionError(
            'In the world-up observer frame, right is forward crossed with up. '
            'Use that order or describe right as clockwise from forward viewed from above.')
    composed_domain = None
    if 'operator_program' in template and output in ('label', 'choice'):
        field = 'label' if output == 'label' else 'choice_id'
        try:
            composed_domain = composed_answer_domain(template['operator_program'], field, parameters or {})
        except ValueError as error:
            raise AnswerInstructionError(str(error)) from error
    if output in ('label', 'label_or_unknown'):
        from capabilities.dataset_authoring.label_domains import native_domain, order_mapping
        from capabilities.dataset_authoring.legacy_answers import canonical_label

        parameters = parameters or {}
        template_id = template.get('base_template_id', template.get('id', template.get('template_id')))
        if 'operator_program' in template:
            template_id = None
        label = canonical_label(template_id, answer.get('label'))
        options = presentation.get('options', ())
        try:
            domain = composed_domain or native_domain(template_id, parameters)
            mapping = order_mapping(parameters) if template_id == 'C26-T01' and 'order_axis' in parameters else {}
        except ValueError as error:
            raise AnswerInstructionError(str(error)) from error
        if domain is not None and (label not in domain or len(domain) < 2):
            raise AnswerInstructionError('The replayed answer requires a valid label domain with an alternative.')
        public_label = next((key for key, value in mapping.items() if value == label), label)
        if options:
            prefixes = [option.replace(historic.colon, ':', 1).partition(':')[0].strip() for option in options]
            labels = [canonical_label(template_id, option) for option in prefixes]
            if template_id == 'C26-T03':
                labels = ['unknown' if value.casefold() == 'insufficient information' else value for value in labels]
                if set(labels) != set(domain):
                    raise AnswerInstructionError('Include both ordered relations and insufficient information')
            if composed_domain and set(prefixes) != composed_domain:
                raise AnswerInstructionError('Public label options must match the answer program branches')
            if mapping:
                if set(prefixes) != set(mapping):
                    raise AnswerInstructionError('Public options must use both order_axis labels.')
                labels = [mapping[option] for option in prefixes]
            if any(not value for value in labels) or len(set(labels)) != len(labels) or len(labels) < 2:
                raise AnswerInstructionError('Public label options must have distinct answer labels and an alternative.')
            if label not in labels or (domain is not None and any(value not in domain for value in labels)):
                allowed = ', '.join(sorted(map(str, domain))) if domain is not None else None
                requirement = (f' Supported labels for this template: {allowed}.' if allowed else '')
                raise AnswerInstructionError(
                    'The label vocabulary in the public options must contain the replayed answer and only '
                    'supported alternatives. Use exact labels, optionally followed by a colon and description.'
                    + requirement)
        elif composed_domain and any(
                not any(re.search(r'(?<!\w)' + re.escape(value) + r'(?!\w)', text) for text in instructions)
                for value in composed_domain):
            raise AnswerInstructionError('State every answer program label in the question or its options')
        if not re.fullmatch(r'[A-Za-z]', str(public_label)) and any(_OPTION_LETTER.search(text) for text in instructions):
            raise AnswerInstructionError(
                'Answer instructions request an option letter, but this template scores a declared label. '
                'Ask for an exact label and make the matching labels clear in the public packet.')
    if output == 'ordered_ids':
        for option in presentation.get('options', ()):
            _, separator, label = option.replace(historic.colon, ':', 1).partition(':')
            parts = (label.lstrip() if separator else option).split(', ')
            if (len(parts) > 4 and all(len(part) == 1 for part in parts)
                    and (',' in parts or ' ' in parts)):
                raise AnswerInstructionError('An ordering alternative is separated into individual characters. '
                                             'Supply intact public IDs as text or as an ordered list.')
        _check_ordered_options(presentation.get('options', ()), answer)
        if any(_ORDERED_CHOICE.search(text) for text in instructions):
            raise AnswerInstructionError('This template scores an ordered sequence of IDs. Request the sequence; '
                                         'options may be shown with the complete ordering for each one.')
    if output != 'choice':
        return
    choices = presentation.get('options', [])
    identifiers = set()
    labels = set()
    for option in choices:
        identifier, separator, label = option.replace(historic.colon, ':', 1).partition(':')
        identifier = identifier.strip()
        label = label if separator else identifier
        label = ' '.join(unicodedata.normalize('NFKC', label).casefold().split()).strip(f'{historic.period}.!{historic.exclamation}?{historic.question_mark}')
        if not identifier or not label or identifier in identifiers or label in labels:
            raise ValueError('Choice options need distinct identifiers and distinct visible labels')
        identifiers.add(identifier)
        labels.add(label)
    if (template.get('base_template_id', template.get('id')) == 'C32-T01'
            and 'operator_program' not in template and parameters is not None):
        from capabilities.dataset_authoring.fixed_geometry import signed_description_options

        axes = signed_description_options(parameters)
        if set(choices) != {f'{key}: {axis}' for key, axis in axes.items()}:
            raise AnswerInstructionError('Public directional choices must use their registered ID and signed axis.')
    if composed_domain and identifiers != composed_domain:
        raise AnswerInstructionError('Public choice IDs must match the answer program branches')
    selected = answer.get('choice_id')
    selected = selected if isinstance(selected, list) else [selected]
    if not selected or any(value not in identifiers for value in selected):
        raise AnswerInstructionError(
            'Choice answer is absent from the public options. Bind each visible label to its stable scored ID '
            'using an id/value pair. Keep the authored labels and use the registered IDs for every alternative; '
            'option position alone does not establish an identity.')
    if any(not re.fullmatch(r'[A-Za-z]', value) for value in identifiers) and any(
            _OPTION_LETTER.search(text) for text in instructions):
        raise AnswerInstructionError(
            'Ask for the displayed option identifiers in the response. This packet uses multi-character IDs.')
    if len(identifiers) <= len(set(selected)):
        raise ValueError('Choice question needs at least one incorrect option')


def constant_choice_shortcuts(questions, answers):
    """Detect a fixed complete selection, even if option order varies."""
    positions = defaultdict(Counter)
    identifiers = defaultdict(Counter)
    for question in questions:
        if question.get('output_kind') != 'choice':
            continue
        choice = answers[question['item_id']]['answer'].get('choice_id')
        selected = choice if isinstance(choice, list) else [choice]
        if not selected or not all(isinstance(value, str) for value in selected):
            continue
        options = question['question_presentation']['options']
        ids = [option.replace(historic.colon, ':', 1).partition(':')[0].strip() for option in options]
        if not set(selected).issubset(ids):
            continue
        key = (question['template_id'], len(ids))
        identifiers[key][tuple(sorted(set(selected)))] += 1
        positions[key][tuple(index for index, value in enumerate(ids) if value in selected)] += 1
    shortcuts = {}
    for kind, groups in (('position', positions), ('identifier', identifiers)):
        for key, counts in groups.items():
            if len(counts) == 1 and sum(counts.values()) >= 8:
                values, instances = next(iter(counts.items()))
                shortcuts.setdefault(key, (kind, values, instances))
    return shortcuts


def choice_shortcut_issues(questions, answers, *, shortcuts=None):
    """Return the same repairable findings during production and delivery."""
    if shortcuts is None:
        shortcuts = constant_choice_shortcuts(questions, answers)
    issues = {}
    for question in questions:
        if question.get('output_kind') != 'choice':
            continue
        key = (question['template_id'], len(question['question_presentation']['options']))
        if key not in shortcuts:
            continue
        kind, values, instances = shortcuts[key]
        if kind == 'position':
            fixed = ', '.join(str(index + 1) for index in values)
            detail = f'positions {fixed}. Repair option ordering in S4.'
        else:
            fixed = ', '.join(values)
            detail = f'IDs {fixed}. Vary the correct selection using source-bound S4 items.'
        issues[question['item_id']] = {
            'item_id': question['item_id'], 'template_id': question['template_id'],
            'check': f'option_{kind}_shortcut',
            'issue': f'All {instances} items of this template and option count use correct {detail}',
        }
    return issues
