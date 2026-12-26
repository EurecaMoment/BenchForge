"""Validate the public choice contract against the authority answer."""

from capabilities import legacy_input as historic

import unicodedata


def validate_choice(template, answer, presentation):
    if template.get('output_kind') != 'choice':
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
    selected = answer.get('choice_id')
    selected = selected if isinstance(selected, list) else [selected]
    if not selected or any(value not in identifiers for value in selected):
        raise ValueError('Choice answer is absent from the public options')
    if len(identifiers) <= len(set(selected)):
        raise ValueError('Choice question needs at least one incorrect option')
