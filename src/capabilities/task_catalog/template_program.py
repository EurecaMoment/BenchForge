"""Compile versioned answer programs from a closed registry of deterministic operators."""
import math
import operator
import re
from dataclasses import dataclass

PROGRAM_SCHEMA = 'benchforge.template-program/v1'
ROLE_PROGRAM_SCHEMA = 'benchforge.template-program/v2'
EVIDENCE_KINDS = frozenset({'scene', 'view', 'trajectory', 'event', 'imu', 'rgbd', 'contacts', 'episode'})
VIEW_KINDS = frozenset({'view', 'rgbd'})
EPISODE_SENSOR_KINDS = frozenset({'imu', 'contacts', 'rgbd'})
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
    description: str = ''
    distinct_views: tuple = ()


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


def _observed(name, args, returns, description='', *, distinct_views=()):
    return Operator(args, returns, lambda context, *args: context['evidence'][name](*args),
                    'evidence', description, distinct_views)


class EpisodeFactUnavailable(ValueError):
    """The named fact is unavailable in this particular executed episode."""


def _terminal_field(kind):
    def read(_, episode, field):
        if not episode['done'] or field not in episode.get('terminal_facts', {}):
            raise EpisodeFactUnavailable(f'No terminal episode fact is available for {field!r}')
        return episode['terminal_facts'][field]

    return Operator(('role:episode', 'string'), kind, read, 'evidence')


def _action_occurrence(episode, name, occurrence):
    if occurrence < 1:
        raise ValueError('Action occurrence starts at one')
    for turn, step in enumerate(episode['trajectory'], 1):
        if step['action'].get('action', 'rotate') == name:
            occurrence -= 1
            if occurrence == 0:
                return turn, step
    return 0, {}


def _action_iteration(_, episode, name, occurrence):
    turn, step = _action_occurrence(episode, name, occurrence)
    return step.get('step_index', turn)


def _action_tick(_, episode, name, occurrence):
    _, step = _action_occurrence(episode, name, occurrence)
    tick = step.get('physics_tick')
    if type(tick) is not int or tick < 0:
        raise EpisodeFactUnavailable(f'No committed physics tick for action {name!r} occurrence {occurrence}')
    return tick


def _vector_component(_, vector, axis):
    if axis not in ('x', 'y', 'z'):
        raise ValueError('Select the x, y or z vector component')
    return vector['xyz'.index(axis)]


ROLE_OPERATORS = {
    'scene_entity_ids': _observed('scene_entity_ids', ('role:scene',), 'id_set'),
    'scene_entity_center_m': _observed('scene_entity_center_m', ('role:scene', 'string'), 'vector3'),
    'visible_entity_ids': _observed('visible_entity_ids', ('role:view', 'role:scene'), 'id_set'),
    'view_camera_center_m': _observed('view_camera_center_m', ('role:view',), 'vector3'),
    'view_camera_baseline_m': _observed('view_camera_baseline_m', ('role:view', 'role:view'), 'number',
                                        distinct_views=(0, 1)),
    'view_entity_axis_depth_m': _observed('view_entity_axis_depth_m', ('role:view', 'role:scene', 'string'), 'number'),
    'view_pixel_depth_m': _observed('view_pixel_depth_m', ('role:rgbd', 'object'), 'number'),
    'view_pixel_world_point_m': _observed('view_pixel_world_point_m', ('role:rgbd', 'object'), 'vector3'),
    'rgbd_point_count': _observed('rgbd_point_count', ('role:rgbd',), 'integer'),
    'rgbd_centroid_m': _observed('rgbd_centroid_m', ('role:rgbd', 'string'), 'vector3',
                                 'Mean point position in camera_optical or world coordinates.'),
    'rgbd_extent_m': _observed('rgbd_extent_m', ('role:rgbd', 'string'), 'vector3',
                               'Per-axis maximum minus minimum in camera_optical or world coordinates.'),
    'rgbd_count_in_box': _observed('rgbd_count_in_box', ('role:rgbd', 'string', 'vector3', 'vector3'), 'integer',
                                   'Count inside inclusive lower and upper XYZ bounds in camera_optical or world.'),
    'trajectory_view_tick': _observed('trajectory_view_tick', ('role:trajectory', 'role:view'), 'integer'),
    'trajectory_view_time_s': _observed('trajectory_view_time_s', ('role:trajectory', 'role:view'), 'number'),
    'trajectory_view_body_center_m': _observed('trajectory_view_body_center_m', ('role:trajectory', 'role:view', 'string'), 'vector3'),
    'event_tick': _observed('event_tick', ('role:event', 'string'), 'integer'),
    'event_time_s': _observed('event_time_s', ('role:event', 'string'), 'number'),
    'imu_specific_force_m_s2': _observed('imu_specific_force_m_s2', ('role:imu', 'integer'), 'vector3'),
    'imu_angular_velocity_rad_s': _observed('imu_angular_velocity_rad_s', ('role:imu', 'integer'), 'vector3'),
    'imu_window_mean': _observed('imu_window_mean', ('role:imu', 'string', 'integer', 'integer', 'boolean'),
                                 'vector3', 'Mean sampled body-frame vector for specific_force or angular_velocity; '
                                 'pass first tick, last tick (inclusive), and whether every tick is required.'),
    'imu_window_peak_magnitude': _observed('imu_window_peak_magnitude',
                                         ('role:imu', 'string', 'integer', 'integer', 'boolean'), 'number',
                                         'Largest sampled norm for specific_force or angular_velocity; '
                                         'pass first tick, last tick (inclusive), and whether every tick is required.'),
    'contact_body_ids': _observed('contact_body_ids', ('role:contacts', 'integer'), 'id_set'),
    'contact_pair_count': _observed('contact_pair_count', ('role:contacts', 'integer', 'string', 'string'), 'integer'),
    'contact_pair_max_force_n': _observed('contact_pair_max_force_n', ('role:contacts', 'integer', 'string', 'string'), 'number'),
    'contact_pair_window_ticks': _observed('contact_pair_window_ticks',
                                          ('role:contacts', 'integer', 'integer', 'boolean', 'string', 'string'),
                                          'integer', 'Count sampled ticks reporting the unordered pair; pass first tick, '
                                          'last tick (inclusive), whether every tick is required, and two object labels.'),
    'contact_pair_window_peak_force_n': _observed('contact_pair_window_peak_force_n',
                                                 ('role:contacts', 'integer', 'integer', 'boolean', 'string', 'string'),
                                                 'number', 'Largest reported point force, or zero for complete empty reports; '
                                                 'pass first tick, last tick (inclusive), whether every tick is required, '
                                                 'and two object labels.'),
    'executed_steps': Operator(('role:episode',), 'integer', lambda _, episode: episode['steps'], 'evidence'),
    'executed_action_count': Operator(('role:episode', 'string'), 'integer',
                                      lambda _, episode, name: _event_count({'episode': episode}, name), 'evidence'),
    'executed_action_before': Operator(('role:episode', 'string', 'string'), 'boolean',
                                       lambda _, episode, first, second: _event_before({'episode': episode}, first, second), 'evidence'),
    'executed_action_turn': Operator(('role:episode', 'string', 'integer'), 'integer', _action_iteration, 'evidence'),
    'executed_action_tick': Operator(('role:episode', 'string', 'integer'), 'integer', _action_tick, 'evidence',
                                     'Exact retained physics tick for a one-based action occurrence.'),
    'episode_rgbd_at': _observed('episode_rgbd_at', ('role:episode_rgbd', 'integer'), 'role:rgbd',
                                 'Select a closed-loop RGB-D sample by its exact retained physics tick for a view '
                                 'pixel or RGB-D geometry operator.'),
    'episode_done': Operator(('role:episode',), 'boolean', lambda _, episode: episode['done'], 'evidence'),
    'episode_base_success': Operator(('role:episode',), 'boolean', lambda _, episode: episode['success'], 'evidence'),
    'terminal_boolean': _terminal_field('boolean'),
    'terminal_integer': _terminal_field('integer'),
    'terminal_text': _terminal_field('string'),
    'id_set_union': Operator(('id_set', 'id_set'), 'id_set', lambda _, a, b: sorted(set(a) | set(b))),
    'id_set_intersection': Operator(('id_set', 'id_set'), 'id_set', lambda _, a, b: sorted(set(a) & set(b))),
    'id_set_difference': Operator(('id_set', 'id_set'), 'id_set', lambda _, a, b: sorted(set(a) - set(b))),
    'vector_component': Operator(('vector3', 'string'), 'number', _vector_component),
    'id_set_count': Operator(('id_set',), 'integer', lambda _, a: len(a)),
    'id_set_contains': Operator(('id_set', 'string'), 'boolean', lambda _, a, b: b in a),
}
OPERATORS.update(ROLE_OPERATORS)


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

REASONING_TAGS.update({
    'scene_entity_ids': ('spatial_relation',),
    'scene_entity_center_m': ('spatial_relation',),
    'visible_entity_ids': ('visibility',),
    'view_camera_center_m': ('reference_frame',),
    'view_camera_baseline_m': ('reference_frame', 'multiview'),
    'view_entity_axis_depth_m': ('reference_frame', 'depth_measurement'),
    'view_pixel_depth_m': ('depth_measurement',),
    'view_pixel_world_point_m': ('depth_measurement', 'reference_frame'),
    'rgbd_point_count': ('depth_measurement',),
    **{name: ('depth_measurement', 'spatial_relation') for name in (
        'rgbd_centroid_m', 'rgbd_extent_m', 'rgbd_count_in_box')},
    **{name: ('temporal_state',) for name in (
        'trajectory_view_tick', 'trajectory_view_time_s', 'trajectory_view_body_center_m', 'event_tick', 'event_time_s',
        'executed_action_before', 'executed_action_turn', 'executed_action_tick')},
    'episode_rgbd_at': ('sensor_measurement', 'temporal_state'),
    'imu_specific_force_m_s2': ('sensor_measurement', 'reference_frame'),
    'imu_angular_velocity_rad_s': ('sensor_measurement', 'reference_frame'),
    **{name: ('contact_measurement',) for name in ('contact_body_ids', 'contact_pair_count', 'contact_pair_max_force_n')},
    **{name: ('sensor_measurement', 'temporal_state') for name in ('imu_window_mean', 'imu_window_peak_magnitude')},
    **{name: ('contact_measurement', 'temporal_state') for name in (
        'contact_pair_window_ticks', 'contact_pair_window_peak_force_n')},
    **{name: ('path_constraints',) for name in ('executed_steps', 'executed_action_count', 'episode_done',
                                               'episode_base_success', 'terminal_boolean', 'terminal_integer', 'terminal_text')},
    **{name: ('evidence_combination',) for name in ('id_set_union', 'id_set_intersection', 'id_set_difference')},
    'id_set_count': ('comparison',),
    'id_set_contains': ('comparison',),
})

SPATIAL_REASONING_TAGS = frozenset({
    'reference_frame', 'spatial_relation', 'depth_measurement', 'visibility',
    'temporal_state', 'path_constraints', 'multiview', 'sensor_measurement', 'contact_measurement',
})


def operator_catalog():
    return {name: {'args': list(op.args), 'returns': op.returns, 'source': op.source,
                   **({'program_schema': ROLE_PROGRAM_SCHEMA} if name in ROLE_OPERATORS else {}),
                   **({'description': op.description} if op.description else {}),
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



def validate_evidence_roles(roles, parameters, *, interactive=False):
    """Validate versioned role declarations without accepting caller-owned paths."""
    if not isinstance(roles, dict) or not 1 <= len(roles) <= 16:
        raise ValueError('Declare one to sixteen typed evidence roles in an object keyed by role name, '
                         'e.g. {"image":{"kind":"view","parameter":"view_index"}} for a static view')
    bindings = set()
    for name, role in roles.items():
        if (not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(role, dict)
                or not isinstance(role.get('kind'), str) or role['kind'] not in EVIDENCE_KINDS):
            raise ValueError('Evidence roles require a unique name and supported kind')
        kind = role['kind']
        if not interactive and kind == 'episode':
            raise ValueError('Episode evidence roles belong to closed-loop programs')
        if interactive and kind not in EPISODE_SENSOR_KINDS | {'episode'}:
            raise ValueError('Closed-loop programs use executed episode or same-tick sensor roles')
        media_bound = not interactive and kind in VIEW_KINDS
        fields = {'kind'}
        if media_bound:
            fields.add('parameter')
        if kind == 'event':
            fields.add('contract')
        if role.keys() != fields:
            raise ValueError(f'Evidence role {name} requires {sorted(fields)}')
        if media_bound and (not isinstance(role['parameter'], str)
                                   or parameters.get(role['parameter']) != 'integer'):
            raise ValueError(f'View role {name} needs a public integer media index parameter')
        if kind == 'event':
            from capabilities.scene_library.trajectory_events import validate_event

            contract = validate_event(role['contract'], subject_key='subject_role')
            for binding in ('subject_role', 'other_role'):
                if binding not in contract:
                    continue
                root, dot, selector = contract[binding].partition('.')
                if (parameters.get(root) != ('object' if dot else 'string')
                        or dot and any(not NAME.fullmatch(part) for part in selector.split('.'))):
                    raise ValueError(f'Event role {name} needs a public binding for {binding}')
        binding = (kind, role.get('parameter'))
        if binding in bindings:
            raise ValueError(f'Evidence role {name} duplicates an existing {kind} binding')
        bindings.add(binding)
    return roles


def program_roles(program):
    """Return the evidence role names addressed by this compiled program."""
    return {arg['role'] for step in program['steps'] for arg in step['args'] if 'role' in arg}


def distinct_view_groups(program):
    """Only operators that consume distinct observations constrain the binding."""
    groups = []
    for step in (program or {}).get('steps', ()):
        operator = OPERATORS[step['op']]
        if operator.distinct_views:
            names = [step['args'][index]['role'] for index in operator.distinct_views]
            if len(names) != len(set(names)):
                raise ValueError(f"Step {step['id']} requires distinct view roles")
            groups.append(names)
    return groups


def _type(value):
    return {bool: 'boolean', int: 'integer', float: 'number', str: 'string',
            dict: 'object', list: 'array'}.get(type(value))


def matches_type(value, expected):
    if expected.startswith('role:'):
        return value is not None
    if expected == 'id_set':
        return (isinstance(value, list) and all(isinstance(item, str) and item for item in value)
                and len(value) == len(set(value)))
    if expected == 'vector3':
        return (isinstance(value, list) and len(value) == 3
                and all(type(part) in (int, float) and math.isfinite(part) for part in value))
    if type(value) in (int, float) and not math.isfinite(value):
        return False
    return _compatible(_type(value), expected)


def _compatible(actual, required):
    if isinstance(actual, str) and actual.startswith('role:'):
        return actual == required
    return (required == 'any' or actual == required
            or (actual, required) in {('integer', 'number'), ('vector3', 'array'), ('id_set', 'array')})


def compile_program(program, parameters, answer_fields, *, interactive=False, evidence_roles=None):
    """Check all references and types before a candidate can enter review."""
    schema = ROLE_PROGRAM_SCHEMA if evidence_roles is not None else PROGRAM_SCHEMA
    if (not isinstance(program, dict) or set(program) != {'schema', 'steps', 'result'}
            or program['schema'] != schema or not isinstance(program['steps'], list)
            or not 1 <= len(program['steps']) <= 32):
        raise ValueError(f'Provide a {schema} program with between 1 and 32 ordered operator steps')
    if evidence_roles is not None:
        validate_evidence_roles(evidence_roles, parameters, interactive=interactive)
        sources_allowed = {'value', 'public', 'evidence'}
    else:
        sources_allowed = {'value', 'episode'} if interactive else {'value', 'capture', 'trajectory', 'public'}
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
        if evidence_roles is None and op_name in ROLE_OPERATORS:
            raise ValueError(f'Operator {op_name} requires {ROLE_PROGRAM_SCHEMA}')
        if op.source not in sources_allowed or (interactive and op.source == 'public'):
            raise ValueError(f'Operator {op_name} requires {op.source} input')
        refs = set()
        for index, (arg, expected) in enumerate(zip(args, op.args)):
            if not isinstance(arg, dict) or len(arg) != 1:
                forms = ['{"parameter":"name"}', '{"step":"prior_step"}', '{"value":1}']
                if evidence_roles is not None:
                    forms.insert(0, '{"role":"declared_name"}')
                raise ValueError(
                    f'Step {name} ({op_name}) args[{index}] expects {expected}. '
                    'Each argument must be a JSON object with exactly one key. '
                    f'Use a matching type from {", ".join(forms)}. Replace string placeholders throughout args.'
                )
            kind, value = next(iter(arg.items()))
            if kind == 'step' and isinstance(value, str) and value in steps:
                actual = steps[value]
                refs.add(value)
            elif kind == 'parameter' and isinstance(value, str) and value in parameters:
                actual = parameters[value]
                sources.add('parameter')
            elif (kind == 'role' and evidence_roles is not None
                  and isinstance(value, str) and value in evidence_roles):
                role = evidence_roles[value]['kind']
                actual = 'role:episode_rgbd' if interactive and role == 'rgbd' else 'role:' + role
                if expected != actual:
                    raise ValueError(f'Step {name} requires {expected}, got {actual}')
            elif kind == 'value' and type(value) in (str, bool, int, float):
                actual = _type(value)
                if actual in ('number', 'integer'):
                    finite_number(value)
                if actual == 'string' and len(value) > 160:
                    raise ValueError('Program text literals are limited to 160 characters')
            else:
                raise ValueError(f'Unresolved operator argument in step {name}, args[{index}] '
                                 f'({op_name} expects {expected}). Check declared names and prior step IDs.')
            if not _compatible(actual, expected):
                raise ValueError(f'Step {name} requires {expected}, got {actual}')
        sources.add(op.source)
        steps[name], uses[name] = op.returns, refs
    result = program['result']
    if not isinstance(result, dict) or set(result) != set(answer_fields):
        bound = set(result) if isinstance(result, dict) else set()
        missing = sorted(set(answer_fields) - bound)
        extra = sorted(map(str, bound - set(answer_fields)))
        raise ValueError(f'Program result must bind every declared answer field to a compatible step. '
                         f'Expected fields and result types: {answer_fields}. '
                         f'program.result missing={missing}, unexpected={extra}. Available steps: {steps}')
    for field, ref in result.items():
        actual = steps.get(ref) if isinstance(ref, str) else None
        if actual is None or not _compatible(actual, answer_fields[field]):
            raise ValueError('Program result must bind every declared answer field to a compatible step. '
                             f'program.result.{field} requires {answer_fields[field]}, '
                             f'got {actual or "an unknown step"}. Available steps: {steps}')
    reachable = set(result.values())
    for name in reversed(steps):
        if name in reachable:
            reachable.update(uses[name])
    episode_source = 'evidence' if evidence_roles is not None else 'episode'
    if (len(reachable) != len(steps) or (interactive and episode_source not in sources)
            or not sources & {'parameter', 'capture', 'trajectory', 'episode', 'evidence'}):
        unused = sorted(set(steps) - reachable)
        raise ValueError('Every step must contribute to the answer, using live episode, capture or public inputs'
                         + (f'. Unused steps: {unused}' if unused else ''))
    distinct_view_groups(program)
    return program


def execute(program, parameters, **context):
    results = {}
    bindings = {'parameter': parameters, 'step': results, 'role': context.get('roles', {})}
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
        except (ArithmeticError, IndexError, KeyError) as error:
            raise ValueError(f'Cannot evaluate {step["id"]}: {error}') from error
    return {key: results[ref] for key, ref in program['result'].items()}



def execute_episode_program(template, parameters, episode, *, program=None, roles=None, evidence=None):
    """Run a goal predicate against an executed controller trace."""
    bound = {name: episode for name, role in template.get('evidence_roles', {}).items() if role['kind'] == 'episode'}
    bound.update(roles or {})
    return execute(program or template['operator_program'], parameters, episode=episode, roles=bound, evidence=evidence)
