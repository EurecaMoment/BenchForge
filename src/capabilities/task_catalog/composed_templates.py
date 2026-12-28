"""Build versioned templates whose answers and reasoning checks are executable."""
import re
from string import Formatter

from capabilities import legacy_input as historic
from capabilities.task_catalog.public_parameters import public_value
from capabilities.task_catalog.template_program import (
    NAME, OPERATORS, REASONING_TAGS, SPATIAL_REASONING_TAGS, compile_program, program_profile,
)

LEGACY_SCHEMA = 'benchforge.template-proposal/v1'
SCHEMA = 'benchforge.template-proposal/v2'
V3_SCHEMA = 'benchforge.template-proposal/v3'
REASONING_SCHEMA = 'benchforge.reasoning-contract/v1'
BASE_FIELDS = {'schema', 'base_template_id', 'title', 'prompt_template', 'measurement_gap',
               'evidence_requirements', 'difficulty_controls', 'rejection_rules', 'parameters', 'program'}
LEGACY_FIELDS = BASE_FIELDS
FIELDS = BASE_FIELDS | {'reasoning_contract'}
V3_FIELDS = (FIELDS - {'base_template_id'}) | {'evidence_roles'}
PARAMETER_TYPES = ('string', 'number', 'integer', 'boolean', 'vector3', 'object', 'array')
V3_OPTIONAL = {'base_template_id', 'observation_requirements'}
OUTPUT_FIELDS = {
    'boolean': {'value': 'boolean'},
    'integer': {'value': 'integer'},
    'numeric': {'value': 'number', 'unit': 'string'},
    'choice': {'choice_id': 'string'},
    'label': {'label': 'string'},
    'vector3': {'vector': 'vector3', 'unit': 'string', 'frame': 'string'},
}
V3_OUTPUT_FIELDS = {**OUTPUT_FIELDS, 'id_set': {'ids': 'id_set'}}
REASONING_FIELDS = {'schema', 'critical_steps', 'required_reasoning', 'shortcuts'}


STRUCTURAL_BANDS = ('Basic', 'Intermediate', 'Advanced', 'Challenge')


# Versions published before the English catalog used localized identifiers.
def normalize_band(value):
    legacy = (historic.base, historic.intermediate, historic.advanced, historic.challenge)
    return STRUCTURAL_BANDS[legacy.index(value)] if value in legacy else value


def planned_difficulty(selections):
    """Read explicit band requirements from the saved selection rows."""
    bands = {}
    for selection in selections:
        if 'difficulty_band' not in selection:
            continue
        band = normalize_band(selection['difficulty_band'])
        if band not in STRUCTURAL_BANDS:
            raise ValueError('difficulty_band must be Basic, Intermediate, Advanced, or Challenge')
        for template_id in selection['template_ids']:
            if bands.setdefault(template_id, band) != band:
                raise ValueError(f'{template_id}: use a different admitted template version for each band')
    return bands


def structural_band(profile):
    count = profile['critical_step_count']
    depth = profile['critical_dependency_depth']
    if count >= 8 and depth >= 4:
        return 'Challenge'
    if count >= 5 and depth >= 3:
        return 'Advanced'
    if count >= 3 and depth >= 2:
        return 'Intermediate'
    return 'Basic'


def render_prompt(template, parameters):
    values = {key: public_value(value) for key, value in parameters.items()}
    try:
        return template['prompt_template'].format_map(values).strip()
    except KeyError as error:
        raise ValueError(f'Question template has an unbound public parameter: {error.args[0]}') from error


def require_prompt_matches(template, spec, parameters):
    expected = ' '.join(render_prompt(template, parameters).split())
    actual = ' '.join(spec.get('stem', '').split()) if isinstance(spec, dict) else ''
    if not actual or actual != expected:
        raise ValueError(
            'question_spec.stem must match the approved template prompt after parameter substitution'
        )


def _ancestors(program):
    by_id = {step['id']: step for step in program['steps']}
    result = {}
    for step in program['steps']:
        parents = [arg['step'] for arg in step['args'] if 'step' in arg]
        ancestors = set(parents)
        for parent in parents:
            ancestors.update(result[parent])
        result[step['id']] = ancestors
    return result


class _Expressions:
    commutative = {'add', 'multiply', 'integer_add', 'minimum', 'maximum',
                   'equal', 'and', 'or', 'distance_m'}

    def __init__(self):
        self.nodes = []
        self.ids = {}

    def intern(self, expression):
        if expression not in self.ids:
            self.ids[expression] = len(self.nodes)
            self.nodes.append(expression)
        return self.ids[expression]

    def leaf(self, kind, value):
        return self.intern((kind, type(value), value))

    def operator(self, op, args):
        if op in self.commutative:
            args = sorted(args)
        nodes = [self.nodes[arg] for arg in args]
        truth, false = self.leaf('value', True), self.leaf('value', False)
        if op in ('and', 'or'):
            identity, absorbing = (truth, false) if op == 'and' else (false, truth)
            if absorbing in args or any(node == ('operator', 'not', (other,))
                                        for node, other in zip(nodes, reversed(args))):
                return absorbing
            if identity in args or args[0] == args[1]:
                return next((arg for arg in args if arg != identity), identity)
        if op == 'not' and nodes[0][0:2] == ('operator', 'not'):
            return nodes[0][2][0]
        if op == 'choose_text' and (args[1] == args[2] or args[0] in (truth, false)):
            return args[1] if args[1] == args[2] or args[0] == truth else args[2]
        if len(args) == 2 and args[0] == args[1]:
            if op in ('equal', 'lte'):
                return truth
            if op == 'lt':
                return false
            if op == 'distance_m':
                return self.leaf('value', 0.0)
            if op in ('minimum', 'maximum'):
                return args[0]
        if OPERATORS[op].source == 'value' and all(node[0] == 'value' for node in nodes):
            try:
                return self.leaf('value', OPERATORS[op].run({}, *(node[2] for node in nodes)))
            except (ArithmeticError, ValueError):
                pass
        return self.intern(('operator', op, tuple(args)))

    def program(self, program, replacement=None):
        steps, operator_steps = {}, set()
        for step in program['steps']:
            name = step['id']
            if replacement and name == replacement[0]:
                steps[name] = replacement[1]
                continue
            args = [steps[arg['step']] if 'step' in arg else self.leaf(*next(iter(arg.items())))
                    for arg in step['args']]
            expression = self.operator(step['op'], args)
            if self.nodes[expression] == (
                    'operator', step['op'], tuple(sorted(args) if step['op'] in self.commutative else args)):
                operator_steps.add(name)
            steps[name] = expression
        return steps, {key: steps[name] for key, name in program['result'].items()}, operator_steps

    def reachable(self, outputs):
        reachable = set()
        pending = list(outputs.values())
        while pending:
            expression = pending.pop()
            if expression not in reachable:
                reachable.add(expression)
                if self.nodes[expression][0] == 'operator':
                    pending.extend(self.nodes[expression][2])
        return reachable


    def reasoning_count(self, reachable):
        return sum(self.nodes[node][0] == 'operator' and self.nodes[node][1] in REASONING_TAGS
                   for node in reachable)


def _validate_reduced_program(expressions, program, original, original_outputs, shortcut, reduced_outputs,
                              reduced_reachable):
    omitted = shortcut['omits']
    if len(omitted) != 1:
        raise ValueError('Provide a separate executable omission control for each critical step')
    name = omitted[0]
    if original[name] in reduced_reachable:
        raise ValueError('A shortcut program cannot recreate an omitted expression under a different step name')
    # A reduced result must be derived by substituting the omitted result in
    # the existing answer expression, leaving all downstream logic intact.
    original_reachable = expressions.reachable(original_outputs)
    dependencies = expressions.reachable({'omitted': original[name]}) - {original[name]}
    choices = dependencies | {expressions.leaf('value', True), expressions.leaf('value', False)}
    choices.update(value for value in reduced_reachable if expressions.nodes[value][0] == 'value')
    if not any(expressions.program(program, (name, value))[1] == reduced_outputs for value in choices):
        raise ValueError('An omission control must replace the omitted operation within the original answer computation')
    shared = (original_reachable & reduced_reachable) - set(original_outputs.values())
    if not any(expressions.nodes[value][0] in ('parameter', 'role')
               or (expressions.nodes[value][0] == 'operator'
                   and OPERATORS[expressions.nodes[value][1]].source != 'value') for value in shared):
        raise ValueError('An omission control must retain live evidence from the original computation')


def _validate_reasoning_contract(contract, program, types, result_fields, *, interactive, prompt_fields,
                                 strict=True, evidence_roles=None):
    if not isinstance(contract, dict):
        raise ValueError(f'reasoning_contract must be an object with fields {sorted(REASONING_FIELDS)}')
    problems = []
    missing = REASONING_FIELDS - contract.keys()
    unknown = contract.keys() - REASONING_FIELDS - {'required_reasoning_note'}
    if missing:
        problems.append('missing fields: ' + ', '.join(sorted(missing)))
    if unknown:
        problems.append('unknown fields: ' + ', '.join(sorted(unknown)))
    if contract.get('schema') != REASONING_SCHEMA:
        problems.append(f'set schema to "{REASONING_SCHEMA}"')
    if 'required_reasoning_note' in contract and not isinstance(contract['required_reasoning_note'], str):
        problems.append('required_reasoning_note must be explanatory text')
    if problems:
        raise ValueError('reasoning_contract: ' + '; '.join(problems))
    profile = program_profile(program)
    critical_steps = contract['critical_steps']
    if (not isinstance(critical_steps, list) or not critical_steps
            or any(not isinstance(value, str) for value in critical_steps)
            or len(set(critical_steps)) != len(critical_steps)
            or not set(critical_steps) <= set(profile['reasoning_steps'])):
        available = {step['id']: sorted(REASONING_TAGS[step['op']]) for step in program['steps']
                     if step['id'] in profile['reasoning_steps']}
        raise ValueError('Critical steps must be unique answer-contributing reasoning operators. '
                         'Set reasoning_contract.critical_steps to a nonempty array of exact program step ID strings. '
                         f'Available step IDs and reasoning tags: {available}. '
                         'Use the same IDs in shortcuts[].omits, one omission per reduced program.')
    if strict:
        expressions = _Expressions()
        original, original_outputs, effective = expressions.program(program)
        live = expressions.reachable(original_outputs)
        live_parameters = {expressions.nodes[value][2] for value in live
                           if expressions.nodes[value][0] == 'parameter'}
        if evidence_roles is not None:
            live_parameters.update((evidence_roles[expressions.nodes[value][2]].get('parameter')
                                    for value in live if expressions.nodes[value][0] == 'role'))
            for value in live:
                if expressions.nodes[value][0] != 'role':
                    continue
                role = evidence_roles[expressions.nodes[value][2]]
                if role['kind'] == 'event':
                    live_parameters.update(role['contract'][key].split('.', 1)[0]
                                           for key in ('subject_role', 'other_role') if key in role['contract'])
            live_parameters.discard(None)
        hidden = live_parameters - prompt_fields
        if hidden:
            raise ValueError('Answer program parameters must be visible in the public question: ' + ', '.join(sorted(hidden)))
        if any(name not in effective or original[name] not in live for name in critical_steps):
            raise ValueError('Identity, constant and bypassed operations cannot count as critical reasoning steps')
        if len({original[name] for name in critical_steps}) != len(critical_steps):
            raise ValueError('Duplicated operator expressions cannot count as distinct critical reasoning steps')
    required_reasoning = contract['required_reasoning']
    if (not isinstance(required_reasoning, list) or not required_reasoning
            or any(not isinstance(value, str) for value in required_reasoning)
            or len(set(required_reasoning)) != len(required_reasoning)
            or not set(required_reasoning) <= set(profile['reasoning_tags'])):
        raise ValueError('Required spatial reasoning must be present in the answer program. '
                         f'Use an array of unique required_reasoning tags from {profile["reasoning_tags"]}')
    if not set(required_reasoning) & SPATIAL_REASONING_TAGS:
        raise ValueError('A template must measure at least one registered spatial reasoning operation')
    critical_tags = {
        tag for step in program['steps'] if step['id'] in critical_steps
        for tag in REASONING_TAGS.get(step['op'], ())
    }
    if not set(required_reasoning) <= critical_tags:
        raise ValueError('Each required reasoning dimension must be bound to a critical answer step. '
                         f'Unbound tags: {sorted(set(required_reasoning) - critical_tags)}. '
                         f'Tags on selected steps: {sorted(critical_tags)}')
    shortcuts = contract['shortcuts']
    if not isinstance(shortcuts, list) or len(shortcuts) < len(critical_steps):
        raise ValueError('Each critical reasoning step needs an executable omission check')
    covered, shortcut_ids = set(), set()
    for shortcut in shortcuts:
        if (not isinstance(shortcut, dict)
                or set(shortcut) != {'id', 'omits', 'description', 'program'}
                or not isinstance(shortcut['id'], str) or not NAME.fullmatch(shortcut['id'])
                or shortcut['id'] in shortcut_ids
                or not isinstance(shortcut['description'], str) or not shortcut['description'].strip()):
            raise ValueError('Each shortcut check needs a unique ID, omitted steps, description and program')
        omitted = shortcut['omits']
        if (not isinstance(omitted, list) or not omitted
                or any(not isinstance(value, str) for value in omitted)
                or len(set(omitted)) != len(omitted)
                or not set(omitted) <= set(critical_steps)):
            raise ValueError('Shortcut checks must name critical reasoning steps they omit')
        if not isinstance(shortcut['program'], dict):
            raise ValueError('Shortcut checks require an executable operator program')
        if evidence_roles is not None and shortcut['program'].get('schema') != program['schema']:
            raise ValueError('Omission programs must use the same role-aware schema as the answer program')
        compile_program(shortcut['program'], types, result_fields, interactive=interactive,
                        **({'evidence_roles': evidence_roles} if evidence_roles is not None else {}))
        shortcut_ids_in_program = {step['id'] for step in shortcut['program']['steps']}
        if set(omitted) & shortcut_ids_in_program:
            raise ValueError('A shortcut program cannot retain a step it claims to omit')
        if strict:
            _, reduced_outputs, _ = expressions.program(shortcut['program'])
            reduced_reachable = expressions.reachable(reduced_outputs)
            _validate_reduced_program(expressions, program, original, original_outputs, shortcut, reduced_outputs,
                                      reduced_reachable)
            if expressions.reasoning_count(reduced_reachable) >= expressions.reasoning_count(live):
                raise ValueError('A shortcut program must reduce the number of answer-contributing reasoning steps')
        covered.update(omitted)
        shortcut_ids.add(shortcut['id'])
    if covered != set(critical_steps):
        raise ValueError('Every critical reasoning step must have an omission check')
    if strict:
        ancestors = {name: set(expressions.reachable({'step': original[name]})) - {original[name]}
                     for name in critical_steps}
        step_expressions = original
    else:
        ancestors = _ancestors(program)
        step_expressions = {name: name for name in critical_steps}
    critical_depths = {}
    for step in program['steps']:
        step_id = step['id']
        if step_id in critical_steps:
            critical_depths[step_id] = 1 + max(
                (depth for parent, depth in critical_depths.items()
                 if step_expressions[parent] in ancestors[step_id]),
                default=0,
            )
    critical_depth = max(critical_depths.values(), default=0)
    if critical_depth < 1:
        raise ValueError('Critical reasoning steps must contribute to the final answer')
    profile.update({
        'critical_step_count': len(critical_steps),
        'critical_dependency_depth': critical_depth,
        'critical_steps': list(critical_steps),
        'required_reasoning': list(required_reasoning),
    })
    profile['structural_band'] = structural_band(profile)
    return profile


def composed_answer_domain(program, field, parameters=None):
    """Collect only live answer branches, never strings used to compute a condition."""
    expressions = _Expressions()
    _, outputs, _ = expressions.program(program)
    pending = [outputs[field]]
    visited, labels = set(), set()
    while pending:
        index = pending.pop()
        if index in visited:
            continue
        visited.add(index)
        kind, operator, value = expressions.nodes[index]
        if kind == 'operator' and operator == 'choose_text':
            pending.extend(value[1:])
            continue
        if kind == 'parameter':
            if parameters is None:
                # A proposal can name a public target before its case is bound.
                labels.add(('parameter', value))
                continue
            value = parameters.get(value)
        elif kind != 'value':
            raise ValueError('Bind answer labels to literal or public parameter branches of choose_text')
        if not isinstance(value, str) or not value.strip() or value != value.strip() or not value.isprintable():
            raise ValueError('Each answer label must be a nonempty single-line string without surrounding whitespace')
        labels.add(value)
    if len(labels) < 2:
        raise ValueError('A label or choice program needs at least two distinct answer branches')
    return labels


def _validate_static_schema(schema, result_fields):
    for field, expected in result_fields.items():
        description = schema[field]
        if not isinstance(description, str) or not description.strip():
            raise ValueError('Provide a documented type for every answer field')
        words = set(re.findall(r'[a-z0-9_]+', description.casefold().partition(':')[0]))
        # Descriptions may include units, axis conventions, or literal label examples.
        types = {'integer', 'boolean', 'number', 'string', 'vector3', 'id_set'}
        allowed = {expected}
        if expected == 'id_set' and words & {'array', 'list', 'set', 'ids', 'id_set'}:
            allowed.add('string')
        if expected == 'vector3' and words & {'array', 'list', 'vector', 'vector3'}:
            allowed.add('number')
        if ('optional' in description.casefold() or 'or null' in description.casefold()
                or words & (types - allowed) or (expected == 'boolean' and 'boolean' not in words)):
            raise ValueError(f'output_schema.{field} must document the required {expected} program result')


def composed_candidate(base, design, *, allow_legacy=False):
    interactive = base['protocol']['interaction_required']
    if not isinstance(design, dict):
        raise ValueError('Template proposal must be an object')
    schema = design.get('schema')
    legacy = schema == LEGACY_SCHEMA
    v3 = schema == V3_SCHEMA
    if legacy and not allow_legacy:
        raise ValueError('New template proposals must include the executable reasoning contract in v2 or v3')
    fields = LEGACY_FIELDS if legacy else FIELDS
    if v3:
        fields = V3_FIELDS | base['composition_anchor'].keys()
        if interactive:
            fields |= {'controller_id'}
    required = fields if interactive else fields | {'output_kind', 'output_schema'}
    optional = V3_OPTIONAL if v3 else set()
    problems = []
    missing, unknown = required - design.keys(), design.keys() - required - optional
    if missing:
        problems.append('missing fields: ' + ', '.join(sorted(missing)))
    if unknown:
        problems.append('unknown fields: ' + ', '.join(sorted(unknown)))
    text_fields = required - {'parameters', 'program', 'output_schema', 'reasoning_contract', 'evidence_roles'}
    problems.extend(f'{key}: expected nonempty text, got {type(design[key]).__name__}'
                    for key in sorted(text_fields & design.keys())
                    if not isinstance(design[key], str) or not design[key].strip())
    parameters = design.get('parameters')
    types = {}
    if not isinstance(parameters, list) or not (0 if v3 else 1) <= len(parameters) <= 24:
        problems.append('Declare the public parameters and their types as an array of at most 24 objects')
    else:
        for index, entry in enumerate(parameters):
            path = f'parameters[{index}]'
            if not isinstance(entry, dict) or set(entry) != {'name', 'type', 'domain_or_binding'}:
                problems.append(f'{path} requires exactly name, type and domain_or_binding')
                continue
            name = entry['name']
            if not isinstance(name, str) or not NAME.fullmatch(name) or name in types:
                problems.append(f'{path}.name must be a unique identifier')
                continue
            types[name] = entry['type']
            if entry['type'] not in PARAMETER_TYPES:
                problems.append(f'{path}.type must be one of {", ".join(PARAMETER_TYPES)}')
            if not isinstance(entry['domain_or_binding'], str) or not entry['domain_or_binding'].strip():
                problems.append(f'{path}.domain_or_binding needs nonempty public binding text')
    prompt_fields = set()
    if isinstance(design.get('prompt_template'), str):
        try:
            prompt_fields = {field for _, field, _, _ in Formatter().parse(design['prompt_template'])
                             if field is not None}
        except ValueError as exc:
            problems.append(f'prompt_template: {exc}')
        undeclared = prompt_fields - types.keys()
        if undeclared:
            problems.append('prompt_template: undeclared public parameters ' + ', '.join(sorted(undeclared)))
    if missing & {'output_kind', 'output_schema'}:
        kinds = V3_OUTPUT_FIELDS if v3 else OUTPUT_FIELDS
        declared = design.get('output_kind')
        if isinstance(declared, str) and declared in kinds:
            problems.append(f'Provide output_schema with the result fields {kinds[declared]}')
        else:
            problems.append('Choose output_kind matching the program result and supply its output_schema. '
                            f'Registered kinds and fields: {kinds}')
    if problems:
        raise ValueError('Template proposal: ' + '; '.join(problems))
    if interactive and {entry['name'] for entry in base['parameters']} - types.keys():
        raise ValueError('Preserve the registered initial state, action and budget inputs')
    kind = base['output_kind'] if interactive else design['output_kind']
    output_schema = base['output_schema'] if interactive else design['output_schema']
    static_fields = V3_OUTPUT_FIELDS if v3 else OUTPUT_FIELDS
    result_fields = {'success': 'boolean'} if interactive else static_fields.get(kind) if isinstance(kind, str) else None
    if result_fields is None or not interactive and (
            not isinstance(output_schema, dict) or set(output_schema) != result_fields.keys()):
        if result_fields is None:
            raise ValueError('Select a registered output kind and its exact answer fields: ' + ', '.join(static_fields))
        raise ValueError(f'output_schema must map the exact field names to text, for example {result_fields}')
    roles = None
    requirements = None
    if v3:
        if any(not isinstance(description, str) or not description.strip() for description in output_schema.values()):
            raise ValueError(f'Provide a documented type for every answer field as text, e.g. {result_fields}')
        if kind == 'boolean' and 'boolean' not in output_schema['value'].casefold():
            raise ValueError('Document the boolean answer field as boolean')

        from capabilities.task_catalog.template_program import program_roles, validate_evidence_roles

        if not isinstance(design['program'], dict) or design['program'].get('schema') != 'benchforge.template-program/v2':
            raise ValueError('V3 proposals require benchforge.template-program/v2')
        roles = design['evidence_roles']
        validate_evidence_roles(roles, types, interactive=interactive)
        requirements = composition_requirements(design, roles, interactive=interactive)
        if requirements.get('retained_sensor_channels') and base.get('controller_id') != 'C81-T01':
            raise ValueError('Live sensor roles require the native multi-room manipulation controller (C81-T01)')
    compile_program(design['program'], types, result_fields, interactive=interactive,
                    **({'evidence_roles': roles} if v3 else {}))
    if not interactive and not allow_legacy:
        _validate_static_schema(output_schema, result_fields)
        if kind in ('choice', 'label'):
            composed_answer_domain(design['program'], next(iter(result_fields)))
    if v3 and program_roles(design['program']) != set(roles):
        unused = sorted(set(roles) - program_roles(design['program']))
        raise ValueError(f'Each declared evidence role must be used by the answer program. Unused: {unused}')
    profile = None if legacy else _validate_reasoning_contract(
        design['reasoning_contract'], design['program'], types, result_fields, interactive=interactive,
        prompt_fields=prompt_fields, strict=v3 or not allow_legacy, evidence_roles=roles,
    )
    template = {
        **base, 'title': design['title'], 'prompt_template': design['prompt_template'],
        **({} if v3 else {'base_template_id': base['id']}), 'candidate_design': design,
        'parameters': [{**entry, 'binding_type': 'runtime_parameter_not_filled_sample'} for entry in parameters],
        'output_kind': kind, 'output_schema': output_schema,
        'measurement_variant': design['measurement_gap'],
        'effective_measurement_conditions': design['evidence_requirements'],
        'effective_oracle': 'Published operator program ' + design['program']['schema'],
        'operator_program': design['program'],
    }
    if v3:
        template['evidence_roles'] = roles
        if requirements:
            template['observation_requirements'] = requirements
    if profile is not None:
        # Preserve author annotations in candidate_design only. Runtime and replay
        # consume the same four executable fields as previously admitted versions.
        template['reasoning_contract'] = {key: value for key, value in design['reasoning_contract'].items()
                                          if key in REASONING_FIELDS}
        template['reasoning_profile'] = profile
    return template


def merge_composition_observations(template_id, required, declared):
    from capabilities.task_catalog.observation_contracts import observation_channels

    if not isinstance(declared, dict):
        raise ValueError(f'{template_id}: observation requirements must be an object')
    changes = {key for key in required.keys() & declared.keys()
               if key != 'channels' and required[key] != declared[key]}
    if ('retained_sensor_channels' in declared
            and declared['retained_sensor_channels'] != required.get('retained_sensor_channels', [])):
        changes.add('retained_sensor_channels')
    if changes:
        raise ValueError(f'{template_id}: plan cannot replace frozen observation requirements: ' + ', '.join(sorted(changes)))
    requirements = {**required, **declared}
    channels = observation_channels(required.get('channels', ())) | observation_channels(declared.get('channels', ()))
    if channels:
        requirements['channels'] = sorted(channels)
    return requirements


def composition_requirements(design, roles, *, interactive=False):
    from capabilities.task_catalog.observation_contracts import MULTI_ROOM_CONTROLLER_VERSION, observation_channels

    requirements = design.get('observation_requirements', {})
    if not isinstance(requirements, dict):
        raise ValueError('observation_requirements must be an object')
    requirements = dict(requirements)
    channels = observation_channels(requirements.get('channels', ()))
    kinds = {role['kind'] for role in roles.values()}
    role_channels = {'imu': 'imu', 'contacts': 'contact', 'rgbd': 'rgbd_point_cloud'}
    retained = sorted(role_channels[kind] for kind in kinds & role_channels.keys()) if interactive else []
    if 'retained_sensor_channels' in requirements and requirements['retained_sensor_channels'] != retained:
        raise ValueError('Live sensor channels are derived from the declared evidence roles')
    if retained:
        if requirements.get('long_horizon_controller', MULTI_ROOM_CONTROLLER_VERSION) != MULTI_ROOM_CONTROLLER_VERSION:
            raise ValueError('Live sensors require the multi-room native controller')
        requirements['retained_sensor_channels'] = retained
        return requirements
    if kinds & {'view', 'rgbd'}:
        channels.add('rgb')
    if 'rgbd' in kinds:
        channels.add('rgbd_point_cloud')
    if 'imu' in kinds:
        channels.add('imu')
    if 'contacts' in kinds:
        channels.add('contact')
    if channels:
        requirements['channels'] = sorted(channels)
    events = [role['contract'] for role in roles.values() if role['kind'] == 'event']
    if events:
        if any(event != events[0] for event in events) or requirements.get('event', events[0]) != events[0]:
            raise ValueError('The frozen native event must match each event role contract')
        requirements['event'] = events[0]
    return requirements


def program_binding(template_id):
    return template_id + '/program-v1'


def program_definition(template):
    """Compare measurements without relying on prompt text, local step names or version keys."""
    parameters = {entry['name']: index for index, entry in enumerate(template['parameters'])}
    nodes = {step['id']: index for index, step in enumerate(template['operator_program']['steps'])}
    steps = []
    for step in template['operator_program']['steps']:
        arguments = []
        for argument in step['args']:
            kind, value = next(iter(argument.items()))
            normalized = nodes[value] if kind == 'step' else parameters[value] if kind == 'parameter' else value
            arguments.append((kind, normalized))
        steps.append((step['op'], arguments))
    result = {key: nodes[name] for key, name in template['operator_program']['result'].items()}
    roles = template.get('evidence_roles')
    if roles is None:
        return (template['output_kind'], steps, result)
    role_map = {}
    definitions = []

    def normalize_role(value):
        if value not in role_map:
            role_map[value] = len(definitions)
            item = dict(roles[value])
            if 'parameter' in item:
                item['parameter'] = parameters[item['parameter']]
            if item['kind'] == 'event':
                event = dict(item['contract'])
                for key in ('subject_role', 'other_role'):
                    if key in event:
                        name, _, suffix = event[key].partition('.')
                        event[key] = (parameters[name], suffix)
                item['contract'] = event
            definitions.append(item)
        return role_map[value]

    steps = [(op, [(kind, normalize_role(value) if kind == 'role' else value)
                    for kind, value in arguments]) for op, arguments in steps]
    requirements = dict(template.get('observation_requirements', {}))
    if any(item['kind'] == 'event' for item in definitions):
        requirements.pop('event', None)
    return (template['output_kind'], steps, result, definitions, template.get('controller_id'), requirements)
