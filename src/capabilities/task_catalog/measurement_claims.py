"""Separate searchable links, joint tasks and attributable evidence."""
from capabilities.task_catalog.interactive_programs import NATIVE_EPISODES, SYMBOLIC_EPISODES, controller_id


def driver_kind(template):
    if not template.get('protocol', {}).get('interaction_required'):
        return 'one_shot'
    controller = controller_id(template)
    if template.get('world_program') or controller in SYMBOLIC_EPISODES:
        return 'feedback_steps'
    if controller in NATIVE_EPISODES:
        return 'retained_native'
    return 'unsupported'


def claim_evidence(template, *, verified=False):
    links = template.get('catalog_capability_links', ())
    eligible = sorted({row['id'] for row in links if row.get('status') == 'has_protocol'})
    task = template.get('task_id') or template['id']
    scope = 'single' if len(eligible) == 1 else 'joint' if eligible else 'task'
    return {'scope': scope, 'task': task, 'eligible': eligible,
            'catalog_only': sorted({row['id'] for row in links} - set(eligible)),
            'score_key': eligible[0] if verified and scope == 'single' else task,
            'evidence': 'verified_instance' if verified else 'template_binding'}
