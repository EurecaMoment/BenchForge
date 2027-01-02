"""Executable role declarations shared by planning, measurement and public authoring."""
from capabilities.task_catalog.observation_contracts import execution_template_id, minimum_public_views


# The prompt and native operator must give the same role to each operand.
WORLD_DIRECTION = {'subject': 'A', 'reference': 'B', 'frame': 'world XYZ'}
DISTANCE_ROLES = {'reference': 'anchor', 'candidates': 'objects'}
DISTANCE_PROGRAMS = frozenset({'C04-T01', 'C04-T02', 'C04-T03'})
SOLID_RELATION_PROGRAM = 'C69-T03'
SOLID_VOLUME_PROGRAM = 'C69-T01'
METRIC_BOX_PROGRAMS = frozenset({SOLID_RELATION_PROGRAM, SOLID_VOLUME_PROGRAM})
SOLID_BOX_ROLES = {
    SOLID_VOLUME_PROGRAM: ('A', 'B'), 'C69-T02': ('A', 'B'), SOLID_RELATION_PROGRAM: ('A', 'B'),
    'C63-T01': ('target',), 'C63-T02': ('target',),
    'C28-T01': ('object',), 'C28-T02': ('object',),
}
SHARED_VIEW_TARGETS = {
    'C22-T01': 'building', 'C22-T02': 'object', 'C22-T03': 'object',
    'C23-T01': 'building', 'C23-T02': 'views.building', 'C23-T03': 'reference.building',
    'C28-T01': 'object', 'C28-T02': 'object', 'C28-T03': 'object',
}
POSITION = 'finite XYZ vector in world metres'
DEGREES = 'finite numerical angle in degrees'
ENTITY = 'accepted entity ID'
BEAM = 'beam'
VIEW = 'zero-based public image index'
VIEW_PAIR = 'two distinct public image indices keyed by unique option IDs'
FRACTION = 'finite dimensionless fraction in [0,1)'
POLYGON = 'ordered polygon of at least three finite [x, y] points'
POINT = 'finite [x, y] point in the polygon coordinate system'
PIXEL = 'zero-based integer [column, row] on the calibrated public image'
PIXEL_CHOICES = 'public candidate IDs mapped to integer [column, row] pixels'
POLYGON_CHOICES = 'labeled polygon candidates'
OBSTACLES = 'scene.obstacles_m list of closed [lower_xyz, upper_xyz] boxes in metres'
REACH = 'finite tool reach in metres in [0.2, 2]'
TYPED_INPUTS = {
    'C10-T03': {'scene': OBSTACLES, 'base': POSITION, 'target': POSITION, 'reach': REACH},
    'C25-T03': {'position': POSITION, 'heading': DEGREES, 'turn': DEGREES, 'target': ENTITY},
    'C27-T01': {'point': PIXEL, 'markers': PIXEL_CHOICES},
    'C28-T01': {'object': ENTITY, 'viewA': VIEW, 'viewB': VIEW, 'epsilon': FRACTION},
    'C28-T02': {'object': ENTITY, 'views': VIEW_PAIR},
    'C39-T01': {'shape': POLYGON, 'center': POINT, 'angle': DEGREES, 'options': POLYGON_CHOICES},
    'C54-T01': {'bearing': DEGREES, 'target': DEGREES},
    'C47-T02': {'object': BEAM},
    'C24-T01': {'A': ENTITY, 'B': ENTITY},
    SOLID_VOLUME_PROGRAM: {'A': ENTITY, 'B': ENTITY},
    'C69-T02': {'A': ENTITY, 'B': ENTITY},
    SOLID_RELATION_PROGRAM: {'A': ENTITY, 'B': ENTITY},
}


def measurement_roles(template):
    """Use the executable program, including variants, independently of its catalog lineage."""
    program = execution_template_id(template)
    roles = {'inputs': [entry['name'] for entry in template.get('parameters', ())],
             'minimum_views': minimum_public_views(template),
             'reference_frame': (template.get('protocol') or {}).get('reference_frame_rule'),
             'domains': {entry['name']: entry['domain_or_binding']
                         for entry in template.get('parameters', ()) if entry.get('domain_or_binding')}}
    if 'operator_program' in template:
        from capabilities.task_catalog.template_program import distinct_view_groups

        roles['types'] = {entry['name']: entry['type'] for entry in template.get('parameters', ()) if 'type' in entry}
        roles['evidence'] = template.get('evidence_roles', {})
        roles['distinct_view_roles'] = distinct_view_groups(template['operator_program'])
        return roles
    if template.get('world_program'):
        from capabilities.task_catalog.catalog_source import WORLD_INPUTS

        roles['types'] = dict(WORLD_INPUTS)
        return roles
    if program in TYPED_INPUTS:
        roles['types'] = dict(TYPED_INPUTS[program])
    if program == 'C24-T01':
        roles['ordered_relation'] = dict(WORLD_DIRECTION)
    if program in DISTANCE_PROGRAMS:
        roles['distance'] = {**DISTANCE_ROLES, 'anchor_types': ['entity', 'camera_view']}
    if program in ('C47-T02', 'C47-T03'):
        roles['source_domain'] = 'calibrated_support_removal'
    if program in SOLID_BOX_ROLES:
        roles['solid_box_roles'] = list(SOLID_BOX_ROLES[program])
        roles['solid_boxes'] = len(roles['solid_box_roles'])
    if program in METRIC_BOX_PROGRAMS:
        roles['public_geometry'] = ('Provide both entity bounds in world metres in the question, e.g. '
                                    'Entity A (metres, XYZ): min = (...), max = (...), or use calibrated '
                                    'public depth showing the relevant surfaces. A lone RGB view is insufficient.')
    if program in SHARED_VIEW_TARGETS:
        roles['shared_view_target'] = SHARED_VIEW_TARGETS[program]
    if program == 'C28-T01':
        roles['visibility'] = {
            'domain': 'in-frame projected box pixels', 'threshold': 'epsilon',
            'public': ['viewA', 'viewB', 'epsilon'], 'private': ['visible_px', 'projected_px', 'fraction'],
        }
    return roles
