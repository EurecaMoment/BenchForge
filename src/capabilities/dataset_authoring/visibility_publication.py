"""Bind public comparison rules to ordered images without disclosing the measured values."""
from decimal import Decimal
import re

from capabilities.dataset_authoring.evidence_dependency import PublicInputGap


_NUMBER = r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?'
_BOUND = re.compile(
    r'\b(?:epsilon|tolerance|threshold|within|at most|no more than)'
    r'\s*(?:(?:is|of)\s*|[=:]\s*)?(?P<number>' + _NUMBER + r')(?P<percent>\s*%)?', re.I)
_IMAGE = re.compile(r'\b(?:view|image|figure|photo|frame)\s*#?\s*(\d+)\b(?!\.\d)', re.I)
_ASSIGNMENT = re.compile(r'\b(?:view\s+)?([AB])\s*(?:is|=|:|corresponds to)\s*(?:the\s+)?'
                         r'(?:view|image|figure|photo|frame)\s*#?\s*(\d+)\b', re.I)
_QUANTITY = re.compile(r'(?<![\w.])' + _NUMBER + r'(?!\w)|(?:\d|\.)\s*%', re.I)
_CONTRARY = re.compile(
    r'\b(?:out[- ]of[- ]frame|off[- ]screen|outside (?:the )?(?:image|frame)|'
    r'(?:total|full|entire) (?:image|frame) (?:area|pixels)|smaller (?:ratio|fraction)|'
    r'(?:less|least) (?:visible|complete)|strictly (?:less|below)|'
    r'ignore (?:the )?(?:threshold|tolerance|epsilon)|(?:not|never) (?:same|equal)|'
    r'(?:unobstructed|projected) (?:box )?(?:area|pixels?) (?:divided by|over) (?:the )?visible)\b', re.I)


class PublicClaimError(ValueError):
    def __init__(self, field, correction):
        self.field = field
        super().__init__(f'{field}: {correction}')


def _public_lines(spec):
    for name in ('stem', 'response', 'context', 'conditions', 'options', 'media_labels'):
        value = spec.get(name)
        if isinstance(value, str):
            yield 'question_spec.' + name, value
        elif isinstance(value, list):
            for index, line in enumerate(value):
                if isinstance(line, str):
                    yield f'question_spec.{name}[{index}]', line
    for index, entry in enumerate(spec.get('observation_inputs') or ()):
        if isinstance(entry, dict) and isinstance(entry.get('label'), str):
            yield f'question_spec.observation_inputs[{index}].label', entry['label']


def _image_order(spec):
    refs = spec.get('observation_inputs')
    if refs is None:
        display = spec.get('image_display')
        refs = display.get('evaluation') if isinstance(display, dict) else None
    if refs is None:
        labels = spec.get('media_labels')
        return list(range(len(labels))) if isinstance(labels, list) else None
    return [ref.get('index') for ref in refs if isinstance(ref, dict) and ref.get('source') == 'media'
            and ref.get('representation', 'image') == 'image' and ref.get('role', 'rgb') == 'rgb']


def _view_positions(parameters, spec):
    if not {'epsilon', 'viewA', 'viewB'} <= parameters.keys():
        return None
    order = _image_order(spec)
    indices = {'A': parameters['viewA'], 'B': parameters['viewB']}
    if order is None:
        return {role: index + 1 for role, index in indices.items()}
    if any(order.count(index) != 1 for index in indices.values()):
        raise PublicInputGap(['rgb'], 'Show each selected comparison image exactly once')
    return {role: order.index(index) + 1 for role, index in indices.items()}


def _rule(positions, epsilon):
    return (f"Among the comparison images, A is image {positions['A']} and B is image {positions['B']}. "
            'For the same target, divide its visible pixels by its unobstructed projected box pixels '
            'inside that image. Choose the larger fraction. Return same when the absolute difference '
            f'is at most {epsilon}.')


def visibility_rule(parameters, spec):
    positions = _view_positions(parameters, spec)
    return _rule(positions, parameters['epsilon']) if positions else None


def validate_visibility_claims(parameters, spec, *, final=False, provided=()):
    """Permit image references and the exact tolerance. Ratios and counts are private."""
    positions = _view_positions(parameters, spec)
    if not positions:
        return
    rule = _rule(positions, parameters['epsilon'])
    if final and rule not in (spec.get('conditions') or ()):
        raise PublicClaimError('question_spec.conditions', 'Restore the bound image order and tolerance. ' + rule)
    epsilon = Decimal(str(parameters['epsilon']))
    lines = list(_public_lines(spec))
    if isinstance(provided, str):
        provided = [provided]
    lines.extend((f'provided_information[{i}]', text) for i, text in enumerate(provided) if isinstance(text, str))
    for field, text in lines:
        if text == rule:
            continue
        if _CONTRARY.search(text):
            raise PublicClaimError(field, 'Use the in-frame fraction and inclusive tolerance. ' + rule)
        if any(str(positions[role.upper()]) != index for role, index in _ASSIGNMENT.findall(text)):
            raise PublicClaimError(field, 'The image reference disagrees with the bound view order. ' + rule)
        for claim in _BOUND.finditer(text):
            value = Decimal(claim['number'])
            if claim['percent']:
                value /= 100
            if value != epsilon:
                raise PublicClaimError(field, f'The declared tolerance must equal parameters.epsilon ({epsilon}).')
        remaining = _IMAGE.sub('', _BOUND.sub('', text))
        if _QUANTITY.search(remaining):
            raise PublicClaimError(
                field, 'Keep visible pixel counts, projected areas and measured fractions private. '
                'Use the bound tolerance and identify the target from its reference image.')
