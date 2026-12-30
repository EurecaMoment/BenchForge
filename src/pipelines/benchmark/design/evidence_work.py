"""Compile source deficits into bounded work using the admitted template contract."""
from capabilities.task_catalog.execution_support import episode_requirements
from capabilities.task_catalog.observation_contracts import minimum_public_views, observation_channels


def evidence_requirements(template, annotations):
    observation = template.get('observation_requirements') or {}
    return {
        'minimum_views': minimum_public_views(template),
        'channels': sorted(observation_channels(observation.get('channels', ()))),
        **episode_requirements(template, annotations),
    }


def _action(operation, tool, **arguments):
    return {'operation': operation, 'tool': 'benchforge_' + tool, 'arguments': arguments}


def _can_design(plan):
    scenes = (plan.get('assessment') or {}).get('scenes') or {}
    selection = plan.get('inputs', {}).get('scene_selection') or {}
    return (scenes.get('allow_new_scenes') is True
            and selection.get('allow_new_scenes', True) is True)


def planning_work(plan, sources, *, supply=None, scene_supply=None):
    """Draft actions have no run handle. They can only inspect or revalidate a draft."""
    missing = (supply or {}).get('infeasible_templates', [])
    tasks = []
    for gap in missing:
        tid = gap['template_id']
        contract = plan['evidence_supply'][tid]
        row = supply['per_template'][tid]
        options = row.get('source_parameter_options') or {}
        tasks.append({'template_id': tid, 'required': row['required_items'],
                      'parameter': gap['parameter'], 'inputs': contract['inputs'],
                      'checked_sources': len(options.get('sources', [])),
                      'missing_geometry': len(row.get('sources_without_native_geometry', []))})
    actions = []
    if _can_design(plan):
        actions.append(_action('design_compatible_scene', 'scene_catalog', section='scene_schema'))
    if tasks:
        affected = {row['template_id'] for row in tasks}
        task_ids = sorted({t['task_id'] for t in plan['template_contracts']
                           if t['id'] in affected and t.get('task_id')})
        actions.append(_action('find_equivalent_measurement', 'pipeline_catalog',
                               section='template_inventory', executable_only=True,
                               **({'task_ids': task_ids} if task_ids else {})))
    if scene_supply and scene_supply.get('issues'):
        actions.append(_action('reconcile_selected_revisions', 'pipeline_catalog', section='plan_template'))
    paths = {k: v for k, v in sources.items() if k in ('request_path', 'assessment_path') and v}
    # A request document already references its assessment.
    if paths:
        key = 'request_path' if 'request_path' in paths else 'assessment_path'
        actions.append(_action('validate_revised_plan', 'pipeline_plan', **{key: paths[key]}, validate_only=True))
    return {'schema': 'benchforge.evidence-work/v1', 'stage': 'S1', 'tasks': tasks,
            'target_items': plan['inputs']['target_items'], 'allow_new_scenes': _can_design(plan),
            'selection_version': (plan['inputs'].get('scene_selection') or {}).get('version'),
            'actions': actions}


def unmet_source_domains(supply, accepted):
    """Reprobe actual S2 sources after construction. Unknown targets still require a pilot."""
    from pipelines.benchmark.design.item_supply import _target_values

    inventory = {}
    gaps = {}
    for tid, row in (supply or {}).get('per_template', {}).items():
        options = row.get('source_parameter_options') or {}
        attribute = options.get('attribute')
        minimum = options.get('minimum_distinct_values', 1)
        program = (row.get('production_route') or {}).get('world_program')
        if program and not any(scene.get('world_program') == program for scene in accepted):
            gaps[tid] = 'world program ' + str(program)
        if not attribute:
            continue
        if attribute not in inventory:
            inventory[attribute] = [_target_values(scene, attribute) for scene in accepted]
        if all(values is not None and len(values) < minimum for values in inventory[attribute]):
            gaps[tid] = options['parameter']
    return gaps


def attach_source_actions(task, plan, state):
    """Use current S2 receipts, never historical S1 estimates, to propose source changes."""
    if not plan.get('evidence_supply'):
        return
    completion = task['completion']
    step = next((s for s in plan['steps'] if s['id'] == task['target_step']), {})
    tid = step.get('arguments', {}).get('evidence_template')
    templates = list(task['scope']['missing']) or ([tid] if tid else [])
    contracts = [plan['evidence_supply'][key] for key in templates if key in plan['evidence_supply']]
    actions = []
    if task['operation'] == 'revise_execution_plan':
        if _can_design(plan):
            actions.append(_action('design_compatible_scene', 'scene_catalog', section='scene_schema'))
        actions.append(_action('find_equivalent_measurement', 'pipeline_catalog',
                               section='template_inventory', executable_only=True))
    elif task['operation'] in ('collect_evidence', 'replace_collection_evidence',
                               'resolve_question_evidence', 'revise_question_evidence'):
        accepted = next(((state['steps'].get(s['id'], {}).get('result') or {}).get('scene_sources', [])
                         for s in plan['steps'] if s.get('uses') == 'scene.acceptance'), [])
        inventory = (plan.get('item_supply') or {}).get('per_template', {})
        incompatible = set()
        if len(templates) == 1:
            options = inventory.get(templates[0], {}).get('source_parameter_options') or {}
            incompatible = {(row['task_id'], row['revision']) for row in options.get('sources', [])
                            if row.get('values') is not None
                            and len(row['values']) < options.get('minimum_distinct_values', 1)}
        for ref in accepted:
            if not ref.get('task_id') or type(ref.get('revision')) is not int:
                continue
            if (ref['task_id'], ref['revision']) in incompatible:
                continue
            actions.append(_action('inspect_source', 'scene_evidence',
                                   task_id=ref['task_id'], revision=ref['revision']))
        if contracts:
            completion['capture_requirements'] = [
                {key: contract[key] for key in ('inputs', 'minimum_views', 'channels', 'registered_trajectory',
                                                'interactive_episode', 'require_physical_interaction', 'event')
                 if key in contract} for contract in contracts]
    if actions:
        completion['source_actions'] = actions
