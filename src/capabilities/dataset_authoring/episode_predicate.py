"""Apply a registered goal predicate to an executed base episode."""
from capabilities.task_catalog.template_program import execute_episode_program as execute_goal, program_roles


def execute_episode_program(template, parameters, episode, *, program=None):
    """Bind the program's sensor roles to this executed episode's checkpoints."""
    program = program or template['operator_program']
    definitions = template.get('evidence_roles', {})
    sensors = {name: definitions[name]['kind'] for name in program_roles(program)
               if definitions[name]['kind'] != 'episode'}
    if not sensors:
        return execute_goal(template, parameters, episode, program=program)

    from capabilities.dataset_authoring.composed_evidence import ComposedEvidence, EpisodeSensor

    roles = {name: EpisodeSensor(episode, kind) for name, kind in sensors.items()}
    return execute_goal(template, parameters, episode, program=program, roles=roles,
                        evidence=ComposedEvidence.sensor_operators())


def apply_episode_predicate(template, parameters, episode):
    predicate = execute_episode_program(template, parameters, episode)
    return {**episode, 'base_success': episode['success'],
            'success': bool(episode['done'] and episode['success'] and predicate['success'])}
