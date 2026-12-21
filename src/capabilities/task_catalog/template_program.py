"""Compile versioned answer programs from a closed registry of deterministic operators."""
import math
import operator
import re
from dataclasses import dataclass

PROGRAM_SCHEMA = 'benchforge.template-program/v1'
NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,63}')


def finite_number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Expected a finite number')
    return value


def _numeric(function):
    def compute(_context, *args):
        return finite_number(function(*map(finite_number, args)))
    return compute


def _static(name):
    return lambda context, *args: context['static'][name](*args)


def _vector(value):
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError('Expected a three-dimensional point')
    return list(map(finite_number, value))


def _event_count(context, name):
    return sum(step['action'].get('action', 'rotate') == name for step in context['episode']['trajectory'])


def _event_before(context, first, second):
    names = [step['action'].get('action', 'rotate') for step in context['episode']['trajectory']]
    return first in names and second in names and names.index(first) < names.index(second)


@dataclass(frozen=True)
class Operator:
    args: tuple
    returns: str
    run: object
    source: str = 'value'


OPERATORS = {
    'add': Operator(('number', 'number'), 'number', _numeric(operator.add)),
    'subtract': Operator(('number', 'number'), 'number', _numeric(operator.sub)),
    'multiply': Operator(('number', 'number'), 'number', _numeric(operator.mul)),
    'divide': Operator(('number', 'number'), 'number', _numeric(operator.truediv)),
    'integer_add': Operator(('integer', 'integer'), 'integer', lambda _, a, b: a + b),
    'absolute': Operator(('number',), 'number', _numeric(abs)),
    'minimum': Operator(('number', 'number'), 'number', _numeric(min)),
    'maximum': Operator(('number', 'number'), 'number', _numeric(max)),
    'lt': Operator(('number', 'number'), 'boolean', lambda _, a, b: finite_number(a) < finite_number(b)),
    'lte': Operator(('number', 'number'), 'boolean', lambda _, a, b: finite_number(a) <= finite_number(b)),
    'equal': Operator(('any', 'any'), 'boolean', lambda _, a, b: type(a) is type(b) and a == b),
    'and': Operator(('boolean', 'boolean'), 'boolean', lambda _, a, b: a and b),
    'or': Operator(('boolean', 'boolean'), 'boolean', lambda _, a, b: a or b),
    'not': Operator(('boolean',), 'boolean', lambda _, a: not a),
    'choose_text': Operator(('boolean', 'string', 'string'), 'string', lambda _, test, a, b: a if test else b),
    'entity_center_m': Operator(('string',), 'vector3', _static('entity_center_m'), 'capture'),
    'camera_center_m': Operator(('integer',), 'vector3', _static('camera_center_m'), 'capture'),
    'camera_axis_depth_m': Operator(('string', 'integer'), 'number', _static('camera_axis_depth_m'), 'capture'),
    'pixel_depth_m': Operator(('object',), 'number', _static('pixel_depth_m'), 'capture'),
    'entity_visible': Operator(('string', 'integer'), 'boolean', _static('entity_visible'), 'capture'),
    'trajectory_body_center_m': Operator(('string', 'integer'), 'vector3', _static('trajectory_body_center_m'), 'trajectory'),
    'trajectory_interval_s': Operator(('integer', 'integer'), 'number', _static('trajectory_interval_s'), 'trajectory'),
    'grid_route_cost': Operator(('array', 'array', 'array'), 'integer', _static('grid_route_cost'), 'public'),
    'distance_m': Operator(('vector3', 'vector3'), 'number', lambda _, a, b: math.dist(_vector(a), _vector(b))),
    'offset_m': Operator(('vector3', 'vector3'), 'vector3', lambda _, a, b: [y - x for x, y in zip(_vector(a), _vector(b))]),
    'episode_steps': Operator((), 'integer', lambda ctx: ctx['episode']['steps'], 'episode'),
    'episode_action_count': Operator(('string',), 'integer', _event_count, 'episode'),
    'episode_action_before': Operator(('string', 'string'), 'boolean', _event_before, 'episode'),
}


REASONING_TAGS = {
    'camera_axis_depth_m': ('reference_frame', 'spatial_relation'),
    'pixel_depth_m': ('depth_measurement',),
    'entity_visible': ('visibility',),
    'trajectory_body_center_m': ('temporal_state',),
    'trajectory_interval_s': ('temporal_state',),
    'grid_route_cost': ('path_constraints',),
    'episode_steps': ('path_constraints',),
    'episode_action_count': ('path_constraints',),
    'episode_action_before': ('temporal_state',),
    'distance_m': ('spatial_relation',),
    'offset_m': ('reference_frame', 'spatial_relation'),
    'lt': ('comparison',), 'lte': ('comparison',), 'equal': ('comparison',),
    'and': ('evidence_combination',), 'or': ('evidence_combination',),
    'not': ('evidence_combination',), 'choose_text': ('answer_selection',),
}
SPATIAL_REASONING_TAGS = frozenset({
    'reference_frame', 'spatial_relation', 'depth_measurement', 'visibility',
    'temporal_state', 'path_constraints',
})


def operator_catalog():
    return {name: {'args': list(op.args), 'returns': op.returns, 'source': op.source,
                   **({'reasoning_tags': list(REASONING_TAGS[name])} if name in REASONING_TAGS else {})}
            for name, op in OPERATORS.items()}


def program_profile(program):
    """Derive reasoning structure from the compiled operator graph."""
    depths, reasoning_depths, parents, ancestors_by_step = {}, {}, {}, {}
    for step in program['steps']:
        step_id = step['id']
        parents[step_id] = [arg['step'] for arg in step['args'] if 'step' in arg]
        depths[step_id] = 1 + max((depths[parent] for parent in parents[step_id]), default=0)
        reasoning_depths[step_id] = int(step['op'] in REASONING_TAGS) + max(
            (reasoning_depths[parent] for parent in parents[step_id]), default=0
        )
        ancestors = set(parents[step_id])
        for parent in parents[step_id]:
            ancestors.update(ancestors_by_step[parent])
        ancestors_by_step[step_id] = ancestors

    result_steps = set(program['result'].values())
    reachable = set(result_steps)
    for step in reversed(program['steps']):
        if step['id'] in reachable:
            reachable.update(parents[step['id']])
    reasoning_steps = [
        step['id'] for step in program['steps']
        if step['id'] in reachable and step['op'] in REASONING_TAGS
    ]
    tags = sorted({tag for step in program['steps'] if step['id'] in reachable
                   for tag in REASONING_TAGS.get(step['op'], ())})
    critical_depths = {}
    for step in program['steps']:
        step_id = step['id']
        if step_id in reasoning_steps:
            critical_depths[step_id] = 1 + max(
                (critical_depths[parent] for parent in ancestors_by_step[step_id]
                 if parent in critical_depths),
                default=0,
            )
    reasoning_depth = max(
        (critical_depths[name] for name in critical_depths
         if name in result_steps or any(name in ancestors_by_step[result] for result in result_steps)),
        default=0,
    )
    return {
        'operator_step_count': len(program['steps']),
        'dependency_depth': max((depths[name] for name in result_steps), default=0),
        'reasoning_step_count': len(reasoning_steps),
        'reasoning_dependency_depth': reasoning_depth,
        'reasoning_steps': reasoning_steps,
        'reasoning_tags': tags,
        'depth_by_step': depths,
        'result_steps': sorted(result_steps),
    }


def _type(value):
    return {bool: 'boolean', int: 'integer', float: 'number', str: 'string',
            dict: 'object', list: 'array'}.get(type(value))


def matches_type(value, expected):
    if expected == 'vector3':
        return (isinstance(value, list) and len(value) == 3
                and all(type(part) in (int, float) and math.isfinite(part) for part in value))
    if type(value) in (int, float) and not math.isfinite(value):
        return False
    return _compatible(_type(value), expected)


def _compatible(actual, required):
    return (required == 'any' or actual == required
            or (actual, required) in {('integer', 'number'), ('vector3', 'array')})


def compile_program(program, parameters, answer_fields, *, interactive=False):
    """Check all references and types before a candidate can enter review."""
    if (not isinstance(program, dict) or set(program) != {'schema', 'steps', 'result'}
            or program['schema'] != PROGRAM_SCHEMA or not isinstance(program['steps'], list)
            or not 1 <= len(program['steps']) <= 32):
        raise ValueError('Provide a v1 program with between 1 and 32 ordered operator steps')
    steps, uses = {}, {}
    sources = set()
    for step in program['steps']:
        if not isinstance(step, dict) or set(step) != {'id', 'op', 'args'}:
            raise ValueError('Operator steps require id, op and args')
        name, op_name, args = step['id'], step['op'], step['args']
        if not isinstance(name, str) or not NAME.fullmatch(name) or name in steps:
            raise ValueError('Operator step IDs must be unique identifiers')
        op = OPERATORS.get(op_name) if isinstance(op_name, str) else None
        if not op or not isinstance(args, list) or len(args) != len(op.args):
            raise ValueError(f'Use a registered operator and its declared argument count: {op_name}')
        sources_allowed = {'value', 'episode'} if interactive else {'value', 'capture', 'trajectory', 'public'}
        if op.source not in sources_allowed:
            raise ValueError(f'Operator {op_name} requires {op.source} input')
        refs = set()
        for arg, expected in zip(args, op.args):
            if not isinstance(arg, dict) or len(arg) != 1:
                raise ValueError('Each argument must select exactly one parameter, step or value')
            kind, value = next(iter(arg.items()))
            if kind == 'step' and isinstance(value, str) and value in steps:
                actual = steps[value]
                refs.add(value)
            elif kind == 'parameter' and isinstance(value, str) and value in parameters:
                actual = parameters[value]
                sources.add('parameter')
            elif kind == 'value' and type(value) in (str, bool, int, float):
                actual = _type(value)
                if actual in ('number', 'integer'):
                    finite_number(value)
                if actual == 'string' and len(value) > 160:
                    raise ValueError('Program text literals are limited to 160 characters')
            else:
                raise ValueError(f'Unresolved operator argument in step {name}')
            if not _compatible(actual, expected):
                raise ValueError(f'Step {name} requires {expected}, got {actual}')
        sources.add(op.source)
        steps[name], uses[name] = op.returns, refs
    result = program['result']
    if (not isinstance(result, dict) or set(result) != set(answer_fields)
            or any(not isinstance(ref, str) or ref not in steps or not _compatible(steps[ref], answer_fields[key])
                   for key, ref in result.items())):
        raise ValueError('Program result must bind every declared answer field to a compatible step')
    reachable = set(result.values())
    for name in reversed(steps):
        if name in reachable:
            reachable.update(uses[name])
    if (len(reachable) != len(steps) or (interactive and 'episode' not in sources)
            or not sources & {'parameter', 'capture', 'trajectory', 'episode'}):
        raise ValueError('Every step must contribute to the answer, using live episode, capture or public inputs')
    return program


def execute(program, parameters, **context):
    results = {}
    bindings = {'parameter': parameters, 'step': results}
    for step in program['steps']:
        op = OPERATORS[step['op']]
        args = []
        for arg, expected in zip(step['args'], op.args):
            kind, value = next(iter(arg.items()))
            if kind != 'value':
                if value not in bindings[kind]:
                    raise ValueError(f'Missing {kind} input for {step["id"]}: {value}')
                value = bindings[kind][value]
            if not matches_type(value, expected):
                raise ValueError(f'Step {step["id"]} requires {expected}')
            args.append(value)
        try:
            value = op.run(context, *args)
            if not matches_type(value, op.returns):
                raise ValueError(f'Step {step["id"]} returned an invalid {op.returns}')
            results[step['id']] = value
        except (ArithmeticError, KeyError) as error:
            raise ValueError(f'Cannot evaluate {step["id"]}: {error}') from error
    return {key: results[ref] for key, ref in program['result'].items()}
