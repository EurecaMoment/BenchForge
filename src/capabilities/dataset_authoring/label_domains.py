"""Finite native vocabularies and explicit public strict-order labels."""

from capabilities import legacy_input as historic
from capabilities.task_catalog.execution_support import DEPTH_LABELS
from capabilities.dataset_authoring.legacy_answers import canonical_label, canonical_parameter

_WORLD = ('-X', '+X', '-Y', '+Y', '-Z', '+Z')
_CAMERA = ('left', 'right', 'down', 'up', 'in front', 'behind')
_ORDER = ('less than', 'greater than')
_FIXED = {
    'C05-T01': DEPTH_LABELS,
    'C15-T02': ('turn left', 'turn right', 'tilt up', 'tilt down', 'stationary'),
    'C15-T01': ('left', 'right', 'down', 'up', 'forward', 'backward'),
    'C16-T01': (*_WORLD, 'stationary'),
    'C19-T01': ('-X', '+X', '-Y', '+Y'),
    'C19-T03': ('front', 'back', 'left', 'right'),
    'C20-T01': _CAMERA,
    'C22-T02': ('front', 'back', 'left', 'right'),
    'C25-T03': ('behind', 'in front', 'left', 'right'),
    'C22-T01': ('north', 'south', 'east', 'west'),
    'C24-T01': _WORLD,
    'C25-T02': ('left', 'right'),
    'C25-T01': ('behind', 'in front', 'left', 'right'),
    'C26-T02': _ORDER,
    'C26-T03': (*_ORDER, 'unknown'),
    'C26-T01': _ORDER,
    'C28-T01': ('A', 'B', 'same'),
    'C28-T03': ('A', 'B', 'both', 'neither'),
    'C45-T01': ('clockwise', 'counterclockwise'),
    'C49-T02': ('left', 'right', 'forward', 'backward', 'up', 'down'),
    'C54-T01': ('left', 'right'),
    'C55-T01': ('left', 'right'),
    'C65-T01': ('circle', 'square', 'rectangle'),
    'C65-T02': ('sphere', 'cylinder', 'cone', 'cube'),
    'C69-T03': ('separated', 'boundary-touching', 'volume-intersecting'),
    'C65-T03': ('sphere', 'cylinder', 'cone', 'cube', 'cuboid'),
    'P001-T01': ('A', 'B'),
    'P001-T02': ('A', 'B'),
    'P001-T03': ('A', 'B'),
}


def _name(value):
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or not value.isprintable() or ':' in value or historic.colon in value):
        raise ValueError('Use a nonempty, single-line axis name, target ID or label without a colon')
    return value


def order_mapping(parameters):
    axis = parameters['order_axis']
    if not isinstance(axis, dict) or set(axis) != {'name', 'lower', 'upper'}:
        raise ValueError('order_axis requires name, lower and upper')
    _name(axis['name'])
    query = parameters.get('query')
    if not isinstance(query, (list, tuple)) or len(query) != 2 or _name(query[0]) == _name(query[1]):
        raise ValueError('Specify two distinct ordered targets in query')
    facts = parameters.get('facts')
    if not isinstance(facts, (list, tuple)) or not 2 <= len(facts) <= 5:
        raise ValueError('Supply two to five strict order facts')
    seen = set()
    for pair in facts:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError('Order facts must be pairs of target IDs')
        edge = (_name(pair[0]), _name(pair[1]))
        if set(edge) == set(query):
            raise ValueError('The queried relation must be inferred from intermediate targets')
        if edge in seen:
            raise ValueError('Order facts must be distinct')
        seen.add(edge)
    labels = [_name(axis[key]) for key in ('lower', 'upper')]
    if len({value.casefold() for value in labels}) != 2:
        raise ValueError('Lower and upper must have distinct public labels')
    for value, native in zip(labels, _ORDER):
        canonical = canonical_label('C26-T01', value).casefold()
        if canonical in _ORDER and canonical != native:
            raise ValueError('Public labels cannot reverse native order semantics')
    return dict(zip(labels, _ORDER))


def order_instruction(parameters):
    lower, upper = order_mapping(parameters)
    first, second = parameters['query']
    return (f"On the {parameters['order_axis']['name']} axis each fact lists the lower target first. "
            f"Compare {first} relative to {second}. Return “{lower}” for lower or “{upper}” for higher.")


def native_domain(template_id, parameters):
    if template_id == 'C73-T01':
        if 'frame' not in parameters:
            return (*_WORLD, *_CAMERA)
        return _WORLD if canonical_parameter(parameters['frame']) == 'world XYZ' else _CAMERA
    if template_id == 'C49-T03':
        return parameters.get('workflow')
    domain = _FIXED.get(template_id)
    field = {'C15-T01': 'options', 'C65-T01': 'classes', 'C65-T03': 'classes'}.get(template_id)
    if field and isinstance(parameters.get(field), list):
        declared = [canonical_label(template_id, value) for value in parameters[field]]
        if any(value not in domain for value in declared) or len(set(declared)) != len(declared):
            raise ValueError('Declared labels must be distinct members of the native vocabulary')
        return declared
    return domain
