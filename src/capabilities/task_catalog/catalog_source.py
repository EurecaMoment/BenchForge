"""Immutable definitions for versioned tasks and their shared generation parameters."""

import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path


ROOT = Path(__file__).with_name('resources')
WORLD_INPUTS = {'profile_id': 'str', 'seed': 'int', 'difficulty': 'int'}


@lru_cache(maxsize=1)
def _graph():
    return json.loads((ROOT / 'capability_graph.json').read_text(encoding='utf-8'))


def graph():
    return deepcopy(_graph())


def _expand_programs(task, defaults):
    """Materialize the shared protocol and per-program contract from compact task records."""
    version = str(defaults['version'])
    mode = task['input_mode']
    protocol = {
        'id': f"{task['id']}/world-v{version}", 'version': version,
        'measurement_scope': task['name'],
        'input_conditions': f"Generate the registered {mode} input from a frozen profile, seed and difficulty.",
        'provided_information_policy': {'model_visible': defaults['student_view'],
                                        'verifier_private': defaults['authority_view']},
        'reference_frame_rule': defaults['answer_spec']['frame'],
        'oracle_contract': 'Reproduce the registered query on its frozen world state.',
        'scoring_contract': defaults['answer_spec']['metric'],
        'difficulty_axes': defaults['difficulty_axes'],
        'interaction_required': mode == 'interactive',
        'history_access_required': False,
    }
    task['protocol'] = protocol
    for template in task['templates']:
        key = template['world_program']
        title = key.partition('.')[2].replace('_', ' ')
        template.update(
            task_id=task['id'], title=f"{task['name']} / {title}",
            protocol_id=protocol['id'], protocol_inheritance='Registered task and query',
            input_mode=mode, scene_family=task['scene_family'], program_version=version,
            prompt_template=f"Generate {title} with profile {{profile_id}}, seed {{seed}}, difficulty {{difficulty}}.",
            parameters=[{'name': name, 'domain_or_binding': kind,
                         'binding_type': 'runtime_parameter_not_filled_sample'}
                        for name, kind in WORLD_INPUTS.items()],
            measurement_variant=title,
            effective_measurement_conditions=protocol['input_conditions'],
            effective_oracle=f"{key}.v{version}",
            effective_scoring=protocol['scoring_contract'],
            output_kind='world_result', output_schema={'answer': 'json'},
        )


@lru_cache(maxsize=1)
def _document():
    document = json.loads((ROOT / 'benchmark_templates.json').read_text(encoding='utf-8'))
    defaults = document['generation_profiles']['defaults']
    for task in document['tasks']:
        if any('world_program' in row for row in task['templates']):
            _expand_programs(task, defaults)
    return document


def document():
    return deepcopy({key: value for key, value in _document().items() if key != 'generation_profiles'})


@lru_cache(maxsize=1)
def _templates():
    return {
        template['id']: {
            **template,
            'task_name': task['name'],
            'operation': task['operation'],
            'catalog_capability_links': task['catalog_capability_links'],
            'protocol': task['protocol'],
        }
        for task in _document()['tasks'] for template in task['templates']
    }


def catalog_definitions(capability=None):
    return deepcopy([row for row in _templates().values()
                     if capability is None or any(link['id'] == capability for link in row['catalog_capability_links'])])


def composition_anchor(design, bases):
    """Resolve v3 identity and protocol independently of a fixed answer template."""
    from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS

    selectors = {'task_id', 'capability_id'} & design.keys()
    if len(selectors) != 1:
        raise ValueError('Select exactly one registered task_id or capability_id')
    key = next(iter(selectors))
    anchor = design[key]
    if not isinstance(anchor, str) or not anchor:
        raise ValueError(f'{key} must be a registered identifier')
    task = next((row for row in document()['tasks'] if row['id'] == anchor), None) if key == 'task_id' else None
    capability = next((row for row in graph()['nodes'] if row['id'] == anchor), None) if key == 'capability_id' else None
    if task is None and capability is None:
        raise ValueError(f'Unknown registered {key}: {anchor}')

    indexed = {row['id']: row for row in bases}
    def linked(row):
        if task:
            return row['task_id'] == anchor
        return any(link['id'] == anchor for link in row['catalog_capability_links'])

    parent, controller = None, None
    if 'base_template_id' in design:
        value = design['base_template_id']
        parent = indexed.get(value) if isinstance(value, str) else None
        if parent is None or not linked(parent):
            raise ValueError('Optional base_template_id must be a registered template linked to the selected anchor')
    if 'controller_id' in design:
        value = design['controller_id']
        controller = indexed.get(value) if isinstance(value, str) and value in INTERACTIVE_PROGRAM_IDS else None
        if controller is None or not linked(controller):
            raise ValueError('controller_id must select a registered closed-loop adapter linked to the selected anchor')
    protocol = task['protocol'] if task else {
        **(controller['protocol'] if controller else {}),
        'id': f'{anchor}/composition-v1', 'version': '1.0.0',
        'measurement_scope': capability['name'], 'interaction_required': controller is not None,
        'history_access_required': bool(controller and controller['protocol']['history_access_required']),
        'scoring_contract': 'Score against the versioned composed answer program and frozen scoring contract',
    }
    if protocol['interaction_required'] != (controller is not None):
        raise ValueError('Interactive task proposals require controller_id; static task proposals omit it')
    if parent and parent['protocol']['interaction_required'] != protocol['interaction_required']:
        raise ValueError('Optional parent and composed proposal must use the same interaction mode')
    return {
        'id': anchor, 'task_id': anchor, 'task_name': (task or capability)['name'],
        'operation': task['operation'] if task else capability['name'],
        'catalog_capability_links': (task['catalog_capability_links'] if task else
                                     [{'id': anchor, 'status': 'has_protocol'}]),
        'protocol_id': protocol['id'], 'protocol': protocol,
        'protocol_inheritance': 'registered task/capability contract and composed program',
        'effective_scoring': protocol['scoring_contract'], 'composition_anchor': {key: anchor},
        **({'base_template_id': parent['id']} if parent else {}),
        **({'controller_id': controller['id'], 'parameters': controller['parameters'],
            'output_kind': controller['output_kind'], 'output_schema': controller['output_schema']}
           if controller else {}),
    }
