"""Run accepted capture and episode data through an approved composition."""
from capabilities.task_catalog.template_program import execute
from capabilities.dataset_authoring.episode_predicate import apply_episode_predicate, execute_episode_program


REASONING_AUDIT_VERSION = "benchforge.reasoning-ablation/v1"


def execute_static(template, record, base, receipt, *, program=None):
    from capabilities.dataset_authoring.fixed_constraints import shortest_grid
    from capabilities.dataset_authoring.fixed_geometry import visible
    from capabilities.dataset_authoring.fixed_temporal import Trajectory, body
    from capabilities.dataset_authoring.fixed_native import Capture, center, pixel_depth, transform
    from capabilities.task_catalog.template_program import finite_number

    capture = Capture(record, base, receipt)
    program = program or template['operator_program']

    def camera_depth(entity_id, index):
        pose = transform(capture.view(index)['camera'])
        point = center(capture.entities(), entity_id)
        return finite_number(float((pose[3, :3] - point) @ pose[2, :3]))

    trajectory = None

    def track():
        nonlocal trajectory
        if trajectory is None:
            trajectory = Trajectory(record, receipt)
            capture.dependencies.add(trajectory.path)
        return trajectory

    def tracked_body(identifier, index):
        return body(track().rows[index], identifier).tolist()

    def interval(first, last):
        episode = track()
        start, end = (episode.rows[index]['step'] for index in (first, last))
        if end <= start:
            raise ValueError('Select two trajectory views in increasing time order')
        return (end - start) * episode.dt

    def route_cost(grid, start, goal):
        if (not 1 <= len(grid) <= 128 or any(not isinstance(row, list) or not 1 <= len(row) <= 128
                                              for row in grid)):
            raise ValueError('Grid dimensions must be in the range 1–128')
        route = shortest_grid({'grid': grid, 'start': start, 'goal': goal})
        if route['path'] is None:
            raise ValueError('The declared grid goal is unreachable')
        return route['cost']

    def entity_visible(identifier, index):
        center(capture.entities(), identifier)
        return visible(capture.view(index), identifier)

    if 'evidence_roles' in template:
        from capabilities.dataset_authoring.composed_evidence import ComposedEvidence

        evidence = ComposedEvidence(capture, template, program)
        answer = execute(program, record['parameters'], roles=evidence.roles,
                         evidence=evidence.operators(), static={'grid_route_cost': route_cost})
        return answer, capture.dependencies

    operators = {
        'entity_center_m': lambda identifier: center(capture.entities(), identifier).tolist(),
        'camera_center_m': lambda index: transform(capture.view(index)['camera'])[3, :3].tolist(),
        'camera_axis_depth_m': camera_depth,
        'pixel_depth_m': lambda pixel: pixel_depth(capture, {'pixel': pixel})['value'],
        'entity_visible': entity_visible,
        'trajectory_body_center_m': tracked_body,
        'trajectory_interval_s': interval,
        'grid_route_cost': route_cost,
    }
    answer = execute(program, record['parameters'], static=operators)
    return answer, capture.dependencies


def execute_reasoning_program(template, record, base, receipt, program, *, dependencies=None):
    """Run the answer or an omission control against the same accepted evidence."""
    if template['protocol']['interaction_required']:
        from capabilities.dataset_authoring.pipeline_interaction import replay_interaction
        from capabilities.task_catalog.interactive_programs import controller_id

        derivation = record['provenance']['derivation']
        episode = replay_interaction(
            controller_id(template),
            record['parameters'], derivation, derivation.get('actions'),
        )
        return execute_episode_program(template, record['parameters'], episode, program=program)
    answer, sources = execute_static(template, record, base, receipt, program=program)
    if dependencies is not None:
        dependencies.update(sources)
    return answer


def audit_reasoning_shortcuts(template, record, base, receipt, answer, *,
                              oracle_version, source_provenance, tolerance=None, dependencies=None,
                              config=None):
    """Reject evidence instances where an omitted critical step still earns credit."""
    contract = template.get('reasoning_contract')
    if not contract:
        return []
    if record.get('retained_interaction') and 'evidence_roles' in template:
        from capabilities.dataset_authoring.retained_reasoning import retained_shortcuts

        return retained_shortcuts(template, record, config, dependencies=dependencies)
    from capabilities.dataset_authoring.answer_contracts import validate_answer
    from capabilities.dataset_authoring.answer_scoring import score

    gold = {
        'answer': answer,
        'oracle_version': oracle_version,
        'parameters': record['parameters'],
        'source_provenance': source_provenance,
        'tolerance': tolerance,
    }
    outcomes = []
    interactive = template['protocol']['interaction_required']
    if interactive:
        from capabilities.dataset_authoring.pipeline_interaction import replay_interaction
        from capabilities.task_catalog.interactive_programs import controller_id

        derivation = record['provenance']['derivation']
        alternate_actions = derivation.get('shortcut_actions')
        if (not isinstance(alternate_actions, dict)
                or set(alternate_actions) != {shortcut['id'] for shortcut in contract['shortcuts']}):
            raise ValueError('Provide one executed alternate action sequence per omitted closed-loop goal constraint')
    for shortcut in contract['shortcuts']:
        if interactive:
            actions = alternate_actions[shortcut['id']]
            episode = replay_interaction(controller_id(template),
                                         record['parameters'], derivation, actions)
            full = execute_episode_program(template, record['parameters'], episode)
            prediction = execute_episode_program(template, record['parameters'], episode, program=shortcut['program'])
            if (not episode['done'] or not episode['success'] or full['success'] or not prediction['success']):
                raise ValueError(
                    f"Critical reasoning omission {shortcut['id']} needs a successful base-task trajectory "
                    "that satisfies only the reduced goal"
                )
            outcome = {'success': False, 'metric': 'omission_episode'}
        else:
            prediction = execute_reasoning_program(
                template, record, base, receipt, shortcut['program'], dependencies=dependencies
            )
            validate_answer(template, prediction)
            outcome = score(gold, prediction, template)
            if outcome['success']:
                raise ValueError(
                    f"Critical reasoning omission {shortcut['id']} still produces an accepted answer"
                )
        outcomes.append({
            'id': shortcut['id'],
            'omits': list(shortcut['omits']),
            'answer': prediction,
            'scorer': outcome['metric'],
            'accepted': outcome['success'],
        })
    return outcomes
