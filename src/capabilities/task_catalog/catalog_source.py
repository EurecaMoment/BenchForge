"""Load the immutable built-in benchmark measurements."""
from capabilities.task_catalog.registry import ROOT, benchmark_document as document, formal_templates as builtin_templates


def composition_anchor(design, bases):
    """Resolve v3 identity and protocol independently of a fixed answer template."""
    from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS
    from capabilities.task_catalog.spatial import graph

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
    protocol = task['new_protocol'] if task else {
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
