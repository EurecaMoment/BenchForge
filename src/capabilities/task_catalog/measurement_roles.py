"""Executable role declarations shared by planning, measurement and public authoring."""
from capabilities.task_catalog.observation_contracts import execution_template_id


# The prompt and native operator must give the same role to each operand.
WORLD_DIRECTION = {'subject': 'A', 'reference': 'B', 'frame': 'world XYZ'}
DISTANCE_ROLES = {'reference': 'anchor', 'candidates': 'objects'}
DISTANCE_PROGRAMS = frozenset({'C04-T01', 'C04-T02', 'C04-T03'})
SOLID_BOX_COUNTS = {'C69-T01': 2, 'C69-T02': 2, 'C69-T03': 2, 'C63-T01': 1, 'C63-T02': 1}
POSITION = 'finite XYZ vector in world metres'
DEGREES = 'finite numerical angle in degrees'
ENTITY = 'accepted entity ID'
BEAM = 'beam'
TYPED_INPUTS = {
    'C25-T03': {'position': POSITION, 'heading': DEGREES, 'turn': DEGREES, 'target': ENTITY},
    'C54-T01': {'bearing': DEGREES, 'target': DEGREES},
    'C47-T02': {'object': BEAM},
    'C24-T01': {'A': ENTITY, 'B': ENTITY},
    'C69-T01': {'A': ENTITY, 'B': ENTITY},
    'C69-T02': {'A': ENTITY, 'B': ENTITY},
    'C69-T03': {'A': ENTITY, 'B': ENTITY},
}


def measurement_roles(template):
    """Use the executable program, including variants, independently of its catalog lineage."""
    program = execution_template_id(template)
    roles = {'inputs': [entry['name'] for entry in template.get('parameters', ())]}
    if 'operator_program' in template:
        roles['types'] = {entry['name']: entry['type'] for entry in template.get('parameters', ()) if 'type' in entry}
        roles['evidence'] = template.get('evidence_roles', {})
        return roles
    if program in TYPED_INPUTS:
        roles['types'] = dict(TYPED_INPUTS[program])
    if program == 'C24-T01':
        roles['ordered_relation'] = dict(WORLD_DIRECTION)
    if program in DISTANCE_PROGRAMS:
        roles['distance'] = {**DISTANCE_ROLES, 'anchor_types': ['entity', 'camera_view']}
    if program in ('C47-T02', 'C47-T03'):
        roles['source_domain'] = 'calibrated_support_removal'
    if program in SOLID_BOX_COUNTS:
        roles['solid_boxes'] = SOLID_BOX_COUNTS[program]
    return roles
