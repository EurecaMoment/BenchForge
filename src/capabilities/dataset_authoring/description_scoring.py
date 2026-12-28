"""Compare public spatial facts independently of their order and typography."""

import re

_ID = r'[A-Za-z0-9_-]+'
_AXIS = r'[+-][XYZ]'
_PAIR = re.compile(rf'({_ID})\s+({_AXIS}|unknown)\s+({_ID})', re.ASCII)
_RELATION = re.compile(rf'({_AXIS})\s+relative\s+to\s+({_ID})', re.ASCII)
_KIND = re.compile(rf'kind\s*=\s*({_ID})', re.ASCII)


def _clauses(text):
    return (clause.strip().rstrip('.') for clause in text.split(';'))


def pair_facts(text):
    pairs = {}
    for clause in _clauses(text):
        match = _PAIR.fullmatch(clause)
        if not match:
            return None
        left, label, right = match.groups()
        if left == right:
            return None
        if right < left:
            left, right = right, left
            if label != 'unknown':
                label = ('-' if label[0] == '+' else '+') + label[1]
        previous = pairs.setdefault((left, right), label)
        if previous != label:
            return None
    return {(left, right, label) for (left, right), label in pairs.items()}


def description_facts(text):
    facts = set()
    for clause in _clauses(text):
        if match := _KIND.fullmatch(clause):
            facts.add(('kind', match[1]))
        elif match := _RELATION.fullmatch(clause):
            facts.add(('relation', match[1], match[2]))
        else:
            return None
    return facts


def compare_facts(expected, actual):
    if expected is None:
        raise ValueError('Published spatial facts are not parseable under their contract')
    if actual is None:
        return {'success': False, 'format_error': True, 'missing_facts': len(expected)}
    common = expected & actual
    return {'success': actual == expected, 'correct_facts': len(common),
            'missing_facts': len(expected - actual), 'unexpected_facts': len(actual - expected)}


def score_descriptions(truth, prediction, threshold):
    expected = {row['id']: row for row in truth['objects']}
    predicted = {row['id']: row for row in prediction['objects']}
    matched = {key for key in expected.keys() & predicted.keys()
               if threshold(expected[key]['box3d'], predicted[key]['box3d'])}
    # The declared ID can support an independently correct description when its box is off.
    reports = {key: compare_facts(description_facts(row['description']),
                                 description_facts(predicted[key]['description']))
               for key, row in expected.items() if key in predicted}
    descriptions_ok = {key for key, row in reports.items() if row['success']}
    return {'success': matched == descriptions_ok == expected.keys() == predicted.keys(),
            'matched_boxes': len(matched), 'missing_boxes': len(expected) - len(matched),
            'extra_boxes': len(predicted) - len(matched), 'correct_descriptions': len(descriptions_ok),
            'correct_descriptions_given_localization': len(descriptions_ok & matched),
            'description_scores': reports}

_TREND = re.compile(
    r'(?:direction\s*[:=]\s*)?([+-][XYZ])(?:\s+direction)?[\s,;]+'
    r'(?:speed\s*(?:is\s+|[:=]\s*)?)?(increasing|decreasing|constant|speeds? up|slows? down)',
    re.I,
)


def motion_facts(text):
    match = _TREND.fullmatch(text.strip().rstrip('.'))
    if not match:
        return None
    direction, trend = match[1].upper(), match[2].casefold()
    if trend.startswith('speed'):
        trend = 'increasing'
    if trend.startswith('slow'):
        trend = 'decreasing'
    return {('direction', direction), ('speed', trend)}
