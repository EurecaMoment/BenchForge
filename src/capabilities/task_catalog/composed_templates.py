"""Build versioned templates whose answers and reasoning checks are executable."""
import re

from capabilities.task_catalog.public_parameters import public_value
from capabilities.task_catalog.template_program import (
    NAME, REASONING_TAGS, SPATIAL_REASONING_TAGS, compile_program, program_profile,
)

LEGACY_SCHEMA = 'benchforge.template-proposal/v1'
SCHEMA = 'benchforge.template-proposal/v2'
REASONING_SCHEMA = 'benchforge.reasoning-contract/v1'
BASE_FIELDS = {'schema', 'base_template_id', 'title', 'prompt_template', 'measurement_gap',
               'evidence_requirements', 'difficulty_controls', 'rejection_rules', 'parameters', 'program'}
LEGACY_FIELDS = BASE_FIELDS
FIELDS = BASE_FIELDS | {'reasoning_contract'}
OUTPUT_FIELDS = {
    'boolean': {'value': 'boolean'},
    'integer': {'value': 'integer'},
    'numeric': {'value': 'number', 'unit': 'string'},
    'choice': {'choice_id': 'string'},
    'label': {'label': 'string'},
    'vector3': {'vector': 'vector3', 'unit': 'string', 'frame': 'string'},
}
REASONING_FIELDS = {'schema', 'critical_steps', 'required_reasoning', 'shortcuts'}


STRUCTURAL_BANDS = ('基础', '进阶', '高级', '挑战')


def planned_difficulty(selections):
    """Read explicit band requirements from the saved selection rows."""
    bands = {}
    for selection in selections:
        if 'difficulty_band' not in selection:
            continue
        band = selection['difficulty_band']
        if band not in STRUCTURAL_BANDS:
            raise ValueError('difficulty_band must be 基础, 进阶, 高级 or 挑战')
        for template_id in selection['template_ids']:
            if bands.setdefault(template_id, band) != band:
                raise ValueError(f'{template_id}: use a different admitted template version for each band')
    return bands


def structural_band(profile):
    count = profile['critical_step_count']
    depth = profile['critical_dependency_depth']
    if count >= 8 and depth >= 4:
        return '挑战'
    if count >= 5 and depth >= 3:
        return '高级'
    if count >= 3 and depth >= 2:
        return '进阶'
    return '基础'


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


def _structural_steps(program, intern):
    """Identify operator expressions independently of local step names."""
    commutative = {'add', 'multiply', 'integer_add', 'minimum', 'maximum',
                   'equal', 'and', 'or', 'distance_m'}
    expressions = {}
    for step in program['steps']:
        arguments = []
        for argument in step['args']:
            kind, value = next(iter(argument.items()))
            arguments.append(('expression', expressions[value]) if kind == 'step'
                             else (kind, type(value).__name__, value))
        if step['op'] in commutative:
            arguments.sort(key=repr)
        expression = (step['op'], tuple(arguments))
        expressions[step['id']] = intern.setdefault(expression, len(intern))
    return expressions


def _validate_reasoning_contract(contract, program, types, result_fields, *, interactive, strict=True):
    if not isinstance(contract, dict) or set(contract) != REASONING_FIELDS:
        raise ValueError('reasoning_contract requires schema, critical_steps, required_reasoning and shortcuts')
    if contract['schema'] != REASONING_SCHEMA:
        raise ValueError('Use the registered reasoning-contract schema')
    profile = program_profile(program)
    critical_steps = contract['critical_steps']
    if (not isinstance(critical_steps, list) or not critical_steps
            or any(not isinstance(value, str) for value in critical_steps)
            or len(set(critical_steps)) != len(critical_steps)
            or not set(critical_steps) <= set(profile['reasoning_steps'])):
        raise ValueError('Critical steps must be unique answer-contributing reasoning operators')
    expressions = {}
    original = _structural_steps(program, expressions)
    if strict and len({original[name] for name in critical_steps}) != len(critical_steps):
        raise ValueError('Duplicated operator expressions cannot count as distinct critical reasoning steps')
    required_reasoning = contract['required_reasoning']
    if (not isinstance(required_reasoning, list) or not required_reasoning
            or any(not isinstance(value, str) for value in required_reasoning)
            or len(set(required_reasoning)) != len(required_reasoning)
            or not set(required_reasoning) <= set(profile['reasoning_tags'])):
        raise ValueError('Required spatial reasoning must be present in the answer program')
    if not set(required_reasoning) & SPATIAL_REASONING_TAGS:
        raise ValueError('A template must measure at least one registered spatial reasoning operation')
    critical_tags = {
        tag for step in program['steps'] if step['id'] in critical_steps
        for tag in REASONING_TAGS.get(step['op'], ())
    }
    if not set(required_reasoning) <= critical_tags:
        raise ValueError('Each required reasoning dimension must be bound to a critical answer step')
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
        compile_program(shortcut['program'], types, result_fields, interactive=interactive)
        shortcut_ids_in_program = {step['id'] for step in shortcut['program']['steps']}
        if set(omitted) & shortcut_ids_in_program:
            raise ValueError('A shortcut program cannot retain a step it claims to omit')
        if strict:
            reduced = set(_structural_steps(shortcut['program'], expressions).values())
            if any(original[name] in reduced for name in omitted):
                raise ValueError('A shortcut program cannot recreate an omitted expression under a different step name')
            if program_profile(shortcut['program'])['reasoning_step_count'] >= profile['reasoning_step_count']:
                raise ValueError('A shortcut program must reduce the number of answer-contributing reasoning steps')
        covered.update(omitted)
        shortcut_ids.add(shortcut['id'])
    if covered != set(critical_steps):
        raise ValueError('Every critical reasoning step must have an omission check')
    ancestors = _ancestors(program)
    critical_depths = {}
    for step in program['steps']:
        step_id = step['id']
        if step_id in critical_steps:
            critical_depths[step_id] = 1 + max(
                (critical_depths[parent] for parent in ancestors[step_id] if parent in critical_depths),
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


def composed_candidate(base, design, *, allow_legacy=False):
    interactive = base['protocol']['interaction_required']
    schema = design.get('schema') if isinstance(design, dict) else None
    legacy = schema == LEGACY_SCHEMA
    if legacy and not allow_legacy:
        raise ValueError('New template proposals must include the executable reasoning contract in v2')
    fields = LEGACY_FIELDS if legacy else FIELDS
    required = fields if interactive else fields | {'output_kind', 'output_schema'}
    if not isinstance(design, dict):
        raise ValueError('Template proposal must be an object')
    problems = []
    missing, unknown = required - design.keys(), design.keys() - required
    if missing:
        problems.append('missing fields: ' + ', '.join(sorted(missing)))
    if unknown:
        problems.append('unknown fields: ' + ', '.join(sorted(unknown)))
    text_fields = required - {'parameters', 'program', 'output_schema', 'reasoning_contract'}
    problems.extend(f'{key}: expected nonempty text, got {type(design[key]).__name__}'
                    for key in sorted(text_fields & design.keys())
                    if not isinstance(design[key], str) or not design[key].strip())
    if problems:
        raise ValueError('Template proposal: ' + '; '.join(problems))
    parameters = design['parameters']
    if not isinstance(parameters, list) or not 1 <= len(parameters) <= 24:
        raise ValueError('Declare the public parameters and their types')
    types = {}
    for entry in parameters:
        if (not isinstance(entry, dict) or set(entry) != {'name', 'type', 'domain_or_binding'}
                or not isinstance(entry['name'], str) or not NAME.fullmatch(entry['name'])
                or entry['name'] in types or entry['type'] not in
                ('string', 'number', 'integer', 'boolean', 'vector3', 'object', 'array')
                or not isinstance(entry['domain_or_binding'], str) or not entry['domain_or_binding'].strip()):
            raise ValueError('Parameter declarations need unique name, registered type and public binding')
        types[entry['name']] = entry['type']
    undeclared = set(re.findall(r'\{(\w+)\}', design['prompt_template'])) - types.keys()
    if undeclared:
        raise ValueError('prompt_template: undeclared public parameters ' + ', '.join(sorted(undeclared)))
    if interactive and {entry['name'] for entry in base['parameters']} - types.keys():
        raise ValueError('Preserve the registered initial state, action and budget inputs')
    kind = base['output_kind'] if interactive else design['output_kind']
    output_schema = base['output_schema'] if interactive else design['output_schema']
    result_fields = {'success': 'boolean'} if interactive else OUTPUT_FIELDS.get(kind)
    if result_fields is None or not interactive and (
            not isinstance(output_schema, dict) or set(output_schema) != result_fields.keys()):
        raise ValueError('Select a registered output kind and its exact answer fields')
    compile_program(design['program'], types, result_fields, interactive=interactive)
    profile = None if legacy else _validate_reasoning_contract(
        design['reasoning_contract'], design['program'], types, result_fields, interactive=interactive,
        strict=not allow_legacy
    )
    template = {
        **base, 'title': design['title'], 'prompt_template': design['prompt_template'],
        'base_template_id': base['id'], 'candidate_design': design,
        'parameters': [{**entry, 'binding_type': 'runtime_parameter_not_filled_sample'} for entry in parameters],
        'output_kind': kind, 'output_schema': output_schema,
        'measurement_variant': design['measurement_gap'],
        'effective_measurement_conditions': design['evidence_requirements'],
        'effective_oracle': 'Published operator program ' + design['program']['schema'],
        'operator_program': design['program'],
    }
    if profile is not None:
        template['reasoning_contract'] = design['reasoning_contract']
        template['reasoning_profile'] = profile
    return template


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
    return (template['output_kind'], steps,
            {key: nodes[name] for key, name in template['operator_program']['result'].items()})
