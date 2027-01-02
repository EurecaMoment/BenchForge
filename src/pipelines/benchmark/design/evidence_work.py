"""Compile source deficits into bounded work using the admitted template contract."""
from capabilities.task_catalog.execution_support import episode_requirements
from capabilities.scene_library.operation_access import can_supply_episode
from capabilities.task_catalog.measurement_roles import measurement_roles
from capabilities.task_catalog.observation_contracts import observation_channels


def evidence_requirements(template, annotations):
    from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template

    observation = template.get('observation_requirements') or {}
    policy = contract_for_template(template['id'])
    roles = measurement_roles(template)
    if template.get('output_kind'):
        roles['answer_contract'] = validate_contract_declaration(template)
    return {
        'minimum_views': roles['minimum_views'],
        'measurement_roles': roles,
        'channels': sorted(observation_channels(observation.get('channels', ()))),
        **({'public_inputs': {key: policy[key] for key in ('required_roles', 'allowed_roles')}} if policy else {}),
        **episode_requirements(template, annotations),
    }


def _action(operation, tool, **arguments):
    return {'operation': operation, 'tool': 'benchforge_' + tool, 'arguments': arguments}


def _can_design(plan):
    scenes = (plan.get('assessment') or {}).get('scenes') or {}
    selection = plan.get('inputs', {}).get('scene_selection') or {}
    return (scenes.get('allow_new_scenes') is True
            and selection.get('allow_new_scenes', True) is True)


def reserve_sources(plan):
    """Return only exact, unused revisions from the frozen workbench selection."""
    selection = plan.get('inputs', {}).get('scene_selection') or {}
    scenes = (plan.get('assessment') or {}).get('scenes') or {}
    if (not selection.get('selection_path') or selection['selection_path'] != scenes.get('selection_path')
            or selection.get('schema') != 'benchforge.scene-selection/v1'
            or type(selection.get('version')) is not int):
        return []
    fields = [key for key in ('selected', 'selected_scenes', 'sources') if key in selection]
    if len(fields) != 1:
        return []
    used = {(row.get('task_id', row.get('id')), row['revision']) for row in scenes.get('selected_scenes', [])}
    reserves = []
    for row in selection[fields[0]]:
        task, revision = row.get('task_id', row.get('id')), row.get('revision')
        if (isinstance(task, str) and task and type(revision) is int and revision >= 0
                and (task, revision) not in used):
            reserves.append({'task_id': task, 'revision': revision})
            used.add((task, revision))
    return reserves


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
                      'missing_geometry': len(row.get('sources_without_native_geometry', [])),
                      **({'operation_gaps': row['operation_gaps']} if row.get('operation_gaps') else {})})
    actions = []
    if _can_design(plan):
        actions.append(_action('design_compatible_scene', 'scene_catalog', section='scene_schema'))
    if tasks:
        actions.extend(_action('inspect_reserve', 'scene_evidence', **row) for row in reserve_sources(plan))
        affected = {row['template_id'] for row in tasks}
        task_ids = sorted({t['task_id'] for t in plan['template_contracts']
                           if t['id'] in affected and t.get('task_id')})
        actions.append(_action('find_equivalent_measurement', 'pipeline_catalog',
                               section='template_inventory', executable_only=True,
                               **({'task_ids': task_ids} if task_ids else {})))
        if task_ids:
            actions.append(_action('inspect_program_contract', 'template_review', action='guide'))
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


def probe_source_domains(supply, accepted):
    """Keep the S2 decision and the source suggestions on the same accepted revisions."""
    from pipelines.benchmark.design.item_supply import _target_values

    inventory = {}
    gaps = {}
    targets = {}
    for tid, row in (supply or {}).get('per_template', {}).items():
        options = row.get('source_parameter_options') or {}
        attribute = options.get('attribute')
        minimum = options.get('minimum_distinct_values', 1)
        program = (row.get('production_route') or {}).get('world_program')
        if program:
            targets[tid] = [{'task_id': scene['task_id'], 'revision': scene['revision']}
                            for scene in accepted if scene.get('world_program') == program
                            and scene.get('task_id') and 'revision' in scene]
            if not any(scene.get('world_program') == program for scene in accepted):
                gaps[tid] = 'world program ' + str(program)
            continue
        eligible = accepted
        if row.get('requires_episode_source'):
            eligible = [scene for scene in accepted if can_supply_episode(scene)]
            targets[tid] = [{'task_id': scene['task_id'], 'revision': scene['revision']} for scene in eligible]
            if not eligible:
                gaps[tid] = 'authorized native trajectory or replay'
                continue
        if not attribute:
            continue
        if attribute not in inventory:
            inventory[attribute] = [_target_values(scene, attribute) for scene in accepted]
        # Retain a few examples for authoring. S3 independently checks visibility
        # and the complete target set, including values outside the preview.
        targets[tid] = [
            {'task_id': scene['task_id'], 'revision': scene['revision'],
             'values': None if values is None else values[:4]}
            for scene, values in zip(accepted, inventory[attribute])
            if (values is None or len(values) >= minimum)
            and (not row.get('requires_episode_source') or can_supply_episode(scene))]
        if not targets[tid]:
            gaps[tid] = options['parameter']
    return gaps, targets


def unmet_source_domains(supply, accepted):
    return probe_source_domains(supply, accepted)[0]


def _source_options(templates, scene_receipt, inventory):
    """Prune a source only if it cannot serve any of the missing templates."""
    targets = scene_receipt.get('source_targets', {})
    eligible = {}
    for tid in templates:
        if tid in targets:
            sources = targets[tid]
        else:
            options = inventory.get(tid, {}).get('source_parameter_options') or {}
            sources = options.get('sources')
            if not sources:
                return None
            minimum = options.get('minimum_distinct_values', 1)
            # A newly accepted scene is unprobed until S2 supplies its target set.
            known = {(row['task_id'], row['revision']) for row in sources}
            for row in scene_receipt.get('scene_sources', []):
                key = row.get('task_id'), row.get('revision')
                if key not in known:
                    eligible.setdefault(key, {})
            sources = [row for row in sources if row.get('values') is None or len(row['values']) >= minimum]
        for row in sources:
            eligible.setdefault((row['task_id'], row['revision']), {})[tid] = row.get('values')
    return eligible if templates else None


def source_frontier(plan, state, templates, receipt):
    """Return eligible accepted revisions without certified coverage first.

    A recommendation or a rejected draft does not prove that a scene was
    searched exhaustively. Only native acceptance can close a source domain.
    """
    scenes = next((state['steps'].get(step['id'], {}).get('result') or {}
                   for step in plan['steps'] if step.get('uses') == 'scene.acceptance'), {})
    inventory = (plan.get('item_supply') or {}).get('per_template', {})
    domains = _source_options(templates, scenes, inventory)
    used = {(row['task_id'], row['revision']) for row in receipt.get('used_scene_sources', ())}
    available = {}
    for row in scenes.get('scene_sources') or ():
        key = row.get('task_id'), row.get('revision')
        if key[0] and type(key[1]) is int and (domains is None or key in domains):
            available[key] = row
    order = sorted(available, key=lambda key: key in used)
    return [available[key] for key in order], domains, len(available.keys() - used)


def attach_source_actions(task, plan, state):
    """Use current S2 receipts, never historical S1 estimates, to propose source changes."""
    if not plan.get('evidence_supply'):
        return
    completion = task['completion']
    step = next((s for s in plan['steps'] if s['id'] == task['target_step']), {})
    tid = step.get('arguments', {}).get('evidence_template')
    templates = list(task['scope']['missing']) or ([tid] if tid else [])
    if not templates:
        templates = sorted({sample['template_id'] for sample in task.get('corrections', ())
                            if isinstance(sample.get('template_id'), str)})
    contracts = {key: plan['evidence_supply'][key] for key in templates if key in plan['evidence_supply']}
    actions = []
    plan_revision = task['operation'] == 'revise_execution_plan' and completion.get('binding') == 'request_path'
    if plan_revision:
        reserves = reserve_sources(plan)
        if reserves:
            completion['value'] = (
                'Inspect saved reserves and append compatible id/revision pairs to assessment.scenes.selected_scenes. '
                'Preserve the existing roster, measurement, quotas and checks. Validate the revised request '
                'before saving. Resume the same run with the returned plan. ' + completion.get('value', ''))
            actions.extend(_action('inspect_reserve', 'scene_evidence', **ref) for ref in reserves)
        if _can_design(plan):
            actions.append(_action('design_compatible_scene', 'scene_catalog', section='scene_schema'))
        tasks = sorted({row['task_id'] for row in plan.get('template_contracts', ())
                        if row.get('id') in templates and row.get('task_id')})
        actions.append(_action('find_equivalent_measurement', 'pipeline_catalog',
                               section='template_inventory', executable_only=True,
                               **({'task_ids': tasks} if tasks else {})))
    if completion.get('alternatives') or task['operation'] in ('collect_evidence', 'replace_collection_evidence', 'author_questions',
                             'repair_questions', 'resolve_question_evidence', 'revise_question_evidence',
                             'revise_execution_plan'):
        source = (task.get('source_replacement') or {}).get('step', task['target_step'])
        receipt = state['steps'].get(source, {}).get('result') or {}
        accepted, domains, unused = source_frontier(plan, state, templates, receipt)
        if domains is None and (plan_revision or task['operation'] in ('author_questions', 'repair_questions')
                                and not task.get('source_replacement')):
            accepted = []
        if accepted and unused:
            completion['source_coverage'] = {'eligible': len(accepted), 'without_certified_rows': unused}
            completion['value'] = (
                f'{unused} eligible scene revisions have no certified rows on this step. '
                'Inspect unused sources first or choose another authorized route. '
                'A failed selection only rules out that candidate set. ' + completion.get('value', ''))
        examples = []
        for ref in accepted:
            if not ref.get('task_id') or type(ref.get('revision')) is not int:
                continue
            key = ref['task_id'], ref['revision']
            if domains is not None and key not in domains:
                continue
            for template, values in (domains or {}).get(key, {}).items():
                if values and len(examples) < 3:
                    examples.append(f"{template} {ref['task_id']}@{ref['revision']}: " + ', '.join(map(str, values[:4])))
            actions.append(_action('inspect_source', 'scene_evidence',
                                   task_id=ref['task_id'], revision=ref['revision']))
        if examples:
            # Suggestions only. The native oracle must verify the actual target
            # against the bound public view and the same frozen scene revision.
            hint = ('Use exact source parameter values for the bound task_id@revision. Keep display labels '
                    'in the public question. Verify visibility on the selected view. Examples: '
                    + ' | '.join(examples)[:260])
            completion['value'] = hint + '. ' + completion.get('value', '')
        if contracts:
            completion['capture_requirements'] = [
                {'template_id': template, **{key: contract[key] for key in (
                    'inputs', 'answer_program', 'measurement_roles', 'minimum_views', 'channels',
                    'public_inputs', 'evidence_roles', 'registered_trajectory', 'interactive_episode',
                    'history_access', 'robot_locomotion',
                    'require_physical_interaction', 'event') if key in contract}}
                for template, contract in contracts.items()]
    if actions:
        completion['source_actions'] = actions
