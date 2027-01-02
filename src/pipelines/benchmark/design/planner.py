"""Agent-owned semantic decomposition, deterministic IDs and executable recipes."""
import re
import json
from copy import deepcopy
from pathlib import Path
from storage.artifacts import read
from storage.artifacts import write
from capabilities import legacy_input as historic
from capabilities.task_catalog.benchmark import catalog_definitions
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.benchmark import capability_id
from capabilities.task_catalog.benchmark import selected_templates
from pipelines.catalog import pipeline_files
from capabilities.task_catalog.benchmark import relevance
from capabilities.task_catalog.execution_support import supports, episode_requirements, event_requirement
from capabilities.task_catalog.observation_contracts import default_observation_requirements
from capabilities.benchmark_design.assessment import validate_assessment
from pipelines.benchmark.design.plan_versions import current, plan_lock_path
from pipelines.benchmark.design.plan_versions import activate
from pipelines.benchmark.design.plan_versions import verify_application
from pipelines.benchmark.design.plan_input import resolve_request
from pipelines.benchmark.design.plan_input import inherit_revision_inputs
from pipelines.benchmark.design.plan_input import FIELDS
from pipelines.benchmark.design.plan_review import revision_review
from pipelines.benchmark.design.continuity import execution_repair_receipt
from pipelines.benchmark.design.production_steps import bind_production_steps, complete_production_steps, validate_production_steps
from storage.execution_lock import exclusive_run, RunBusyError
from pipelines.reviews.service import gate, review as review_status
from service_access.tool_names import qualify
from service_access.scene_service import environment_value
from storage.operation_outputs import operation_workspace, logical_path, publish_current


def annotation_requirements(objective, annotations):
    """Preserve structured requirements and recognize explicit trajectory-only deliverables."""
    chinese = re.fullmatch(
        f'(?:{historic.collect}|{historic.produce}|{historic.generate}|{historic.record_video}|{historic.record}|{historic.provide})\\s*(?:[0-9]+|[{historic.numerals}]+)\\s*(?:{historic.item}|{historic.segment})'
        f'(?P<subject>[^{historic.comma},{historic.semicolon};{historic.period}!?{historic.exclamation}{historic.question_mark}]*?){historic.trajectory}(?:{historic.data}|{historic.record})?[{historic.period}.!{historic.exclamation}]?', objective.strip())
    english = re.fullmatch(
        r'(?:collect|produce|record|generate|deliver)\s+\d+\s+'
        r'(?P<subject>(?:(?:native|simulated|robot dog|quadruped|robot|rover|drone|locomotion)\s+)*)'
        r'trajector(?:y|ies)(?:\s+data)?[.!]?', objective.strip(), re.I)
    trajectory_data = re.fullmatch(
        r'(?:collect|produce|record|generate|deliver)\s+\d+\s+trajectory data (?:entries|records|samples) '
        r'(?:for|of) (?P<subject>robot dogs?|quadrupeds?|robots?|rovers?|drones?)'
        r'(?: exploring (?:indoors|outdoors))?[.!]?', objective.strip(), re.I)
    requested = chinese or english or trajectory_data
    if requested and not re.search(f'{historic.question}|{historic.qa}|{historic.static}|{historic.mixed}|{historic.and_also}', requested['subject']):
        annotations['require_native_episode'] = True
        if re.search(f'{historic.robot_dog}|{historic.unmanned_dog}|{historic.robot}|{historic.rover}|{historic.drone}|\\b(?:robot|quadruped|rover|drone)s?\\b',
                     requested['subject'], re.I):
            annotations['require_robot_locomotion'] = True
    if annotations.get('require_robot_locomotion'):
        annotations['require_native_episode'] = True


def _check_sensor_endpoint(requirements, channels, config, tid):
    # Free-text legacy plans remain interpretable; structured representations govern new plans.
    description = requirements.get('model_input_format')
    if 'sensor_representations' not in requirements and isinstance(description, str) and len(channels) == 1:
        modes = set(re.findall(r'\bsensor_(?:table|files)\b', description))
        if len(modes) == 1:
            requirements['sensor_representations'] = dict.fromkeys(channels, modes.pop())
    representations = requirements.get('sensor_representations')
    if representations is None:
        return
    if (not isinstance(representations, dict) or set(representations) != channels
            or any(value not in ('sensor_table', 'sensor_files') for value in representations.values())):
        raise ValueError(f'{tid}: sensor_representations must map each planned sensor to sensor_table or sensor_files')
    models = (config or {}).get('models', {})
    names = requirements.get('models')
    from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

    if (names is None and requirements.get('sensor_mount_contract') == MOUNT_CONTRACT
            and channels <= {'imu', 'contact', 'rgbd_point_cloud'}):
        # A source-bound benchmark may publish native sensor artifacts for
        # independent file-based review without choosing an evaluation model.
        # When models are explicitly requested, their adapters remain required.
        return
    if names is not None and (not isinstance(names, list) or not names
                              or any(not isinstance(name, str) or name not in models for name in names)):
        raise ValueError(f'{tid}: select configured evaluation models for sensor input')
    candidates = [models[name] for name in names] if names else list(models.values())
    def supported(model):
        adapters = model.get('observation_adapters', {})
        return all(channel in adapters.get(mode, ())
                   and (mode != 'sensor_files' or model.get('api') == 'openai-responses')
                   for channel, mode in representations.items())
    if (names and not all(map(supported, candidates))) or (candidates and not any(map(supported, candidates))):
        raise ValueError(f'{tid}: planned sensors and representations do not match the configured model adapters')


def _compatible_execution(execution, prior, observation_requirements):
    # A newly available alternative controller does not change the already
    # frozen native CPU program. Preserve the snapshot for an existing plan.
    retained = execution.get('retained_interaction')
    if (isinstance(retained, dict)
            and not (observation_requirements or {}).get('long_horizon_controller')
            and prior == {key: value for key, value in execution.items() if key != 'retained_interaction'}):
        return prior
    return execution


def _validate_instance_supply(quotas, scenes, contracts, catalog):
    templates = {contract['id']: contract for contract in contracts}
    designs = scenes.get('designs') or ()
    selected = scenes.get('selected_scenes') or ()
    known = len(designs) + len(selected)
    problems = []
    max_states = scenes.get('target_scene_count')
    for tid, quota in quotas.items():
        template = {**catalog[tid], **templates[tid]}
        episode = episode_requirements(template, {})
        if quota['conditions'].get('interactive') and not episode['interactive_episode']:
            problems.append(f'{tid}: interactive instance quota needs an interactive template')
        if quota['conditions'].get('native_motion') and not episode['registered_trajectory']:
            problems.append(f'{tid}: native_motion instance quota needs registered trajectory evidence')
        items, cap = quota['items'], quota['max_items_per_instance']
        min_instances = max(quota['instances'], (items + cap - 1) // cap, *quota['conditions'].values())
        if (type(max_states) is int and quota.get('instance_kind', 'state') == 'state'
                and not episode['registered_trajectory'] and not episode['interactive_episode']
                and min_instances > max_states):
            problems.append(f'{tid}: {min_instances} independent states exceed the planned {max_states} '
                            'scenes. Allocate distinct states or use instance_kind=observation for '
                            'templates that measure distinct calibrated multi-view relationships.')
        if (known and not scenes.get('allow_new_scenes', True) and quota['layouts'] > known):
            problems.append(f'{tid}: layouts={quota["layouts"]} exceeds {known} authorized scene designs')
    if problems:
        raise ValueError('; '.join(problems))


# Lock plan saving for the same session, verifying that queries can still run in parallel; activation and review publication are completed uniformly within the lock.
def plan(args, directory, config=None):
    args, authoring_sources = resolve_request(args, operation_workspace(directory))
    session = args.get('_dsh_context', {}).get('session_id')
    if not session or args.get('validate_only'):
        return _plan(args, directory, config, authoring_sources)
    # Serialize only saves in this conversation, including activation and gate
    # publication. Parallel conversations and read-only validation remain free.
    lock = plan_lock_path(operation_workspace(directory), session)
    try:
        with exclusive_run(lock):
            return _plan(args, directory, config, authoring_sources)
    except RunBusyError as error:
        raise ValueError('Another plan revision is being saved in this conversation. Retry after it finishes.') from error


# Parse task selection, assessment plans, and execution steps, validate the production contract, and save the plan, version, and review receipt.
def _plan(args, directory, config, authoring_sources):
    if type(args.get('new_task', False)) is not bool:
        raise ValueError('new_task must be a boolean')
    session = args.get('_dsh_context', {}).get('session_id')
    from capabilities.task_catalog.template_admission import planned_template_scope

    active = current(operation_workspace(directory), session) if session else None
    prior = read(active['plan']) if active and not args.get('new_task') else {}
    declarations = args.get('inputs', {}).get('template_candidates', prior.get('inputs', {}).get('template_candidates', []))
    with planned_template_scope(declarations, catalog_definitions()):
        return _plan_with_templates(args, directory, config, authoring_sources, session, active)


def _plan_with_templates(args, directory, config, authoring_sources, session, active):
    workspace = operation_workspace(directory)
    previous = read(active['plan']) if active else None
    from pipelines.benchmark.design.evidence_work import evidence_requirements, planning_work
    request_context = args.get('_dsh_context', {})
    request_seq = request_context.get('production_request_seq')
    request_action = request_context.get('production_request_action')
    prior_seq = (previous or {}).get('user_production_request_seq', -1)
    append_request = bool(previous and request_action == 'append' and request_seq is not None
                          and request_seq > prior_seq and not args.get('_plan_edit') and not args.get('applies_edit'))
    if not previous and request_action == 'append':
        raise ValueError('Save the initial production plan before appending requirements.')
    if request_seq is not None and request_seq >= 0 and request_seq < prior_seq:
        raise ValueError('This user production request has already been superseded.')
    new_user_round = (not append_request and request_seq is not None and request_seq > prior_seq
                      and not args.get('_plan_edit') and not args.get('applies_edit'))
    if request_seq is not None:
        args = {**args, 'new_task': new_user_round}
    args, inherited = inherit_revision_inputs(args, previous)
    catalog = {t['id']: t for t in all_templates()}
    objective = args.get('objective', '')
    if objective is None:
        objective = ''
    if not isinstance(objective, str):
        raise ValueError('objective must be a text string')
    selectors = {k: args[k] for k in ('capability', 'capabilities', 'template_ids', 'task_ids') if args.get(k)}
    selections = deepcopy(args.get('selections', []))
    if not selectors and not selections:
        explicit_ids = re.findall(
            r'(?<![\w-])(?:C\d{2}|P\d{3}|N\d{2})(?:-T\d{2})?(?:-T-[\w-]+|-T\d{2})(?![\w-])',
            objective, re.I)
        ids_by_fold = {tid.casefold(): tid for tid in catalog}
        explicit_ids.extend(identity for identity in re.findall(r'(?<![\w.])N\d{2}\.[\w-]+', objective, re.I)
                            if identity.casefold() in ids_by_fold)
        tids = [tid if tid in catalog else ids_by_fold.get(tid.casefold(), tid) for tid in explicit_ids]
        tasks = re.findall(r'\b(?:C\d{2}|P\d{3})\b(?!-T)', objective, re.I)
        caps = re.findall(r'\bN\d{1,2}\b', objective, re.I)
        if tids:
            selectors['template_ids'] = tids
        elif tasks:
            selectors['task_ids'] = [t.upper() for t in tasks]
        elif caps:
            selectors['capabilities'] = [capability_id(c) for c in caps]
    recipe = args.get('pipeline_id')
    if not recipe:
        recipe = 'data.capability'
    definitions = {p['id']: p for p in pipeline_files()}
    if recipe not in definitions:
        raise ValueError(f'Unknown pipeline {recipe}')
    from service_access.production_receipts import production_fields

    selections = production_fields(selections)
    inputs = deepcopy(args.get('inputs', {}))
    if new_user_round or append_request or (request_action == 'new' and request_seq == prior_seq
                                            and not args.get('_plan_edit') and not args.get('applies_edit')):
        inputs.update(request_context.get('production_request_settings', {}))
    from pipelines.benchmark.design.plan_input import complete_scene_selection

    if 'assessment' in args:
        args = {**args, 'assessment': production_fields(args['assessment'])}
    complete_scene_selection(inputs, workspace, session, assessment=args.get('assessment'))
    inputs = production_fields(inputs)
    inputs.update({k: args[k] for k in ('evidence', 'seed', 'service_config') if k in args})
    # Bind a declared seed before applying defaults. Preserve conflicting declarations for validation.
    assessment = args.get('assessment')
    dataset = assessment.get('dataset') if isinstance(assessment, dict) else None
    if isinstance(dataset, dict) and 'seed' in dataset:
        inputs.setdefault('seed', dataset['seed'])
    if (type(inputs.get('measurement_pilot', False)) is not bool or inputs.get('measurement_pilot')
            and (inputs.get('purpose') == 'training' or not args.get('assessment'))):
        raise ValueError('inputs.measurement_pilot requires a structured evaluation plan')
    if 'target_items' in args:
        inputs.setdefault('target_items', args['target_items'])
    if not inputs.get('service_config') and environment_value('BENCHFORGE_SERVICE_CONFIG'):
        inputs['service_config'] = environment_value('BENCHFORGE_SERVICE_CONFIG')
    pipeline = deepcopy(definitions[recipe])
    if args.get('steps'):
        pipeline['steps'] = deepcopy(args['steps'])
        if assessment:
            for step in pipeline['steps']:
                if isinstance(step, dict) and 'arguments' in step:
                    step['arguments'] = production_fields(step['arguments'])
    candidates = []
    if recipe == 'data.capability' and not args.get('steps'):
        if not selections and selectors:
            chosen = selected_templates(selectors)
            if not selectors.get('template_ids'):
                from capabilities.task_catalog.template_admission import approved_templates, planned_templates

                pending = set(planned_templates())
                if pending:
                    approved = {row['id'] for row in approved_templates(catalog_definitions())}
                    chosen = [row for row in chosen if row['id'] not in pending or row['id'] in approved]
                from capabilities.dataset_authoring.answer_contracts import production_binding_issue

                runnable = [row for row in chosen if production_binding_issue(row, supports(row['id'])) is None]
                if chosen and not runnable:
                    raise ValueError('Matching tasks have no executable templates. Inspect their production readiness '
                                     'in the template catalog, or admit a new executable version.')
                chosen = runnable
            if not chosen:
                raise ValueError('No document templates match the explicit selection')
            ids = [t['id'] for t in chosen]
            selections = [{'template_ids': ids, 'count': args.get('target_items', max(30, len(ids))),
                           'reason': 'Explicit user capability/task/template selection; catalog links retained.'}]
        if not selections:
            from capabilities.dataset_authoring.answer_contracts import production_binding_issue
            from capabilities.task_catalog.measurement_claims import claim_evidence, driver_kind

            candidates = []
            if not objective.strip():
                return {'state': 'needs_template_selection', 'objective': objective, 'candidates': [],
                        'retrieval_status': 'missing_objective', 'catalog_count': len(catalog),
                        'next': qualify('No search was run. Supply the user measurement objective in objective or '
                                'inspect pipeline_catalog and pass explicit selections=[{template_ids,count,reason}] '
                                'to pipeline_plan.')}
            for template in catalog.values():
                rank = relevance(template, objective)
                if not rank:
                    continue
                execution = supports(template['id'])
                issue = production_binding_issue(template, execution)
                candidates.append({'id': template['id'], 'task': template['task_name'],
                                   'title': template['title'], 'conditions': template['effective_measurement_conditions'],
                                   'execution': execution, 'binding_issue': issue, 'relevance': rank,
                                   'driver': driver_kind(template), 'measurement': claim_evidence(template)})
            if not candidates:
                return {'state': 'needs_template_selection', 'objective': objective, 'candidates': [],
                        'retrieval_status': 'no_lexical_match', 'catalog_count': len(catalog),
                        'next': qualify('No lexical matches. Inspect pipeline_catalog for the requested capability and '
                                'verify its measurement conditions before passing selections=[{template_ids,count,reason}] '
                                'to pipeline_plan. Preserve the original objective.')}
            candidates.sort(key=lambda row: (bool(row['binding_issue']), -row['relevance']))
            candidates = candidates[:12]
            if inputs.get('purpose') != 'training':
                from pipelines.benchmark.design.measurement_feedback import feedback_for_plan, feedback_summary

                executable = {row['id']: catalog[row['id']] for row in candidates if not row['binding_issue']}
                if executable:
                    measurement = feedback_for_plan(executable)
                    if measurement:
                        by_template = feedback_summary(measurement)['template_guidance']
                        for row in candidates:
                            guidance = by_template.get(row['id'])
                            if guidance:
                                row['measurement_guidance'] = guidance
            # The caller is the DSH semantic agent; lexical search only retrieves candidates.
            return {'state': 'needs_template_selection', 'objective': objective,
                    'candidates': candidates,
                    'next': 'DSH interprets the objective, reads exact template contracts and calls pipeline_plan again with selections=[{template_ids,count,reason}]. Retrieval scores do not define capability or authorize a measurement substitute.'}
        for selection in selections:
            if not selection.get('reason'):
                raise ValueError('Record why each template set answers the user objective')
            for tid in selection['template_ids']:
                if tid not in catalog:
                    raise ValueError(f'Unknown template {tid}')
        # Older DSH hosts can still express quotas through the existing inputs
        # dictionary. Normalize to the same frozen selection contract once.
        declared = inputs.pop('instance_quotas', {})
        if not isinstance(declared, dict):
            raise ValueError('inputs.instance_quotas must map exact template IDs to quotas')
        for selection in selections:
            ids = selection['template_ids']
            if len(ids) == 1 and ids[0] in declared:
                quota = declared.pop(ids[0])
                if selection.setdefault('instance_quota', quota) != quota:
                    raise ValueError(f'{ids[0]}: conflicting instance quota declarations')
        if declared:
            raise ValueError('Declare the matching single-template selections for inputs.instance_quotas')
        purpose = inputs.setdefault('purpose', 'evaluation')
        inputs.update(selections=selections, seed=inputs.get('seed', 20261013))
        from capabilities.dataset_authoring.dataset_bank import validate_publication_purpose

        validate_publication_purpose(purpose)
    from capabilities.task_catalog.allocation import instance_quotas
    from capabilities.task_catalog.composed_templates import (
        merge_composition_observations, planned_difficulty, structural_band,
    )

    coverage = instance_quotas(inputs.get('selections', selections))
    for tid, band in planned_difficulty(inputs.get('selections', selections)).items():
        template = catalog.get(tid) or {}
        profile = template.get('reasoning_profile')
        if not template.get('reasoning_contract') or not profile or structural_band(profile) != band:
            actual = structural_band(profile) if profile and template.get('reasoning_contract') else 'unverified'
            raise ValueError(f'{tid}: {band} requires an admitted template or registered candidate with that '
                             f'executable reasoning band. Current band={actual}. Inspect template_inventory for '
                             'the same measurement or propose a candidate with the required reasoning contract.')
    value = {'schema': 'benchforge.pipeline/v1', 'version': 1, 'pipeline_id': recipe,
             'objective': objective, 'inputs': inputs, 'steps': pipeline['steps'], 'selections': selections,
             'template_contracts': []}
    from capabilities.dataset_authoring.production import collection_replay_contract, generator_dependencies
    template_ids = dict.fromkeys(tid for selection in selections for tid in selection['template_ids'])
    declared_observations = inputs.get('observation_requirements', {})
    if not isinstance(declared_observations, dict) or declared_observations.keys() - template_ids.keys():
        raise ValueError('Plan observation requirements must be keyed by an allocated template ID')
    prior_contracts = {row['id']: row for row in (previous or {}).get('template_contracts', ())}
    for tid in template_ids:
        template = catalog[tid]
        prior = prior_contracts.get(tid, {})
        contract = {key: template[key] for key in ('id', 'task_id', 'task_name', 'protocol_id', 'parameters',
                    'effective_measurement_conditions', 'output_schema', 'catalog_capability_links')}
        template_requirements = template.get('observation_requirements')
        declared = declared_observations.get(tid, template_requirements)
        if not previous or new_user_round or not prior:
            declared = default_observation_requirements(tid, declared)
        if 'composition_anchor' in template:
            for key in ('composition_anchor', 'controller_id', 'evidence_roles'):
                if key in template:
                    contract[key] = deepcopy(template[key])
            if tid in declared_observations:
                declared = merge_composition_observations(tid, template_requirements or {}, declared)
        if ('composition_anchor' not in template and template.get('base_template_id', tid) == 'C75-T03'
                and (not previous or new_user_round)):
            declared = {**(declared or {}), 'native_object_lifecycle': True}
        controller = (declared or {}).get('long_horizon_controller') if isinstance(declared, dict) else None
        if controller is not None:
            from capabilities.dataset_authoring import multi_room_control, retained_control

            eligible = {
                'C81-T01': {retained_control.VERSIONS['gripper'], multi_room_control.VERSION},
                'C83-T01': {retained_control.VERSIONS['gripper_joint']},
            }
            from capabilities.task_catalog.interactive_programs import controller_id

            adapter = controller_id(template)
            if not isinstance(controller, str) or controller not in eligible.get(adapter, ()):
                raise ValueError(f'{tid}: long_horizon_controller must select a supported native skill controller')
        event = event_requirement(template, declared)
        if event_requirement(template) not in (None, event):
            raise ValueError(f'{tid}: plan observation requirements cannot replace the template native event')
        if declared is not None:
            from capabilities.dataset_authoring.observation_inputs import sensor_channels

            declared = deepcopy(declared)
            channels = sensor_channels(declared.get('channels', ()))
            prior_observations = prior.get('observation_requirements') or {}
            from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

            new_sensor_contract = not previous or new_user_round or not prior
            # Rendered depth, segmentation and normals also come from calibrated
            # fixed cameras. Modalities alone do not request embodied motion.
            explicit_mount = (declared.get('sensor_mount') == 'rigid_camera_carrier'
                              or declared.get('sensor_mount_contract') == MOUNT_CONTRACT)
            prior_mount = prior_observations.get('sensor_mount_contract') == MOUNT_CONTRACT
            if explicit_mount or (prior_mount and not new_sensor_contract) or (channels and new_sensor_contract):
                declared['sensor_mount'] = 'rigid_camera_carrier'
                declared['sensor_mount_contract'] = MOUNT_CONTRACT
            if channels:
                _check_sensor_endpoint(declared, channels, config, tid)
            live_channels = declared.get('retained_sensor_channels', ())
            if live_channels:
                live_input = {'sensor_representations': dict.fromkeys(live_channels, 'sensor_table')}
                if 'models' in declared:
                    live_input['models'] = declared['models']
                _check_sensor_endpoint(live_input, set(live_channels), config, tid)
            contract['observation_requirements'] = declared
            inputs.setdefault('observation_requirements', {})[tid] = deepcopy(declared)
        execution = supports(tid, observation_requirements=declared)
        if previous and not new_user_round and not args.get('new_task'):
            execution = _compatible_execution(execution, prior.get('execution'), declared)
        contract.update(execution=execution, replay_contract=collection_replay_contract(template),
                        generator_dependencies=generator_dependencies(template, execution))
        value['template_contracts'].append(contract)
    program_allocations = {}
    if args.get('assessment') is not None:
        try:
            # Explicit steps need the same allocation as the generated production graph.
            if 'selections' in inputs and inputs['selections'] != selections:
                raise ValueError('inputs.selections conflicts with the top-level template allocations')
            inputs['selections'] = selections
            value['assessment'] = validate_assessment(args['assessment'], selections, inputs)
            # Materialize the optional brief default for readers from earlier releases.
            for design in value['assessment']['scenes'].get('designs', []):
                design.setdefault('physical_assumptions', [])
            annotation_requirements(objective, value['assessment'].setdefault('annotations', {}))
            # Normalize the derived quantity on both initial plans and revisions.
            # Missing redundant inputs must not change the review identity.
            inputs.setdefault('target_items', value['assessment']['dataset']['target_items'])
            from capabilities.benchmark_design.assessment import AssessmentValidationError
            from capabilities.benchmark_design.requirements import compile_request, validate_measurement

            inputs.setdefault('quantity_contract', 'exact')
            kinds = {tid: catalog[tid]['output_kind'] for tid in template_ids}
            issues = validate_measurement(value['assessment'], kinds)
            if issues:
                raise AssessmentValidationError(issues)
            worlds = value['assessment']['scenes'].get('program_worlds')
            if worlds:
                from capabilities.scene_library.program_scenes import program_sources

                allocated = {row['id']: {**catalog[row['id']], **row} for row in value['template_contracts']}
                program_allocations = program_sources(worlds, allocated)
                for tid in set(program_allocations.values()):
                    requirements = episode_requirements(allocated[tid], value['assessment']['annotations'])
                    if requirements['registered_trajectory']:
                        raise ValueError(f'{tid} requires native evidence. A program world cannot certify it.')
            value['requirement_contract'] = compile_request(value['assessment'], inputs, catalog)
            from pipelines.benchmark.design.measurement_slots import assign_slots

            prior_slots = None if new_user_round else (previous or {}).get('measurement_slots')
            value['measurement_slots'] = assign_slots(value['requirement_contract'], prior_slots)
            if not previous or new_user_round:
                _validate_instance_supply(coverage, value['assessment']['scenes'],
                                          value['template_contracts'], catalog)
            value['scene_object_contract'] = 'scene-program-object-ids/v1'
            if session:
                from capabilities.dataset_authoring.answer_contracts import production_binding_issue

                unavailable = []
                value['evidence_supply'] = {}
                for entry in value['template_contracts']:
                    tid = entry['id']
                    template = catalog[tid]
                    if 'observation_requirements' in entry:
                        template = {**template, 'observation_requirements': entry['observation_requirements']}
                    execution = entry['execution']
                    issue = production_binding_issue(template, execution)
                    if issue:
                        unavailable.append(f'{tid} ({issue})')
                        continue
                    from capabilities.dataset_authoring.source_binding import executable_replay

                    derivation = execution['native_derivation']
                    if not executable_replay(template, derivation):
                        unavailable.append(f'{tid} (missing registered replay implementation)')
                        continue
                    value['evidence_supply'][tid] = {
                        'answer_program': derivation['oracle'],
                        'inputs': derivation['inputs'],
                        'source_scope': execution.get('scope', 'approved template evidence'),
                        **({'evidence_roles': entry['evidence_roles']} if 'evidence_roles' in entry else {}),
                        **evidence_requirements(template, value['assessment']['annotations']),
                    }
                if unavailable:
                    raise ValueError('S1 cannot allocate templates with incomplete production bindings: '
                                     + ', '.join(unavailable)
                                     + '. Select an executable template of the same task, or admit a new version.')
            from capabilities.scene_authoring.contracts.requirements import validate_asset_requirements
            validate_asset_requirements(value['assessment'].get('scenes', {}),
                robot_locomotion=value['assessment'].get('annotations', {}).get('require_robot_locomotion', False))
            inputs.setdefault('scene_sources', [])
            groups = []
            if 'question_groups' in inputs:
                from capabilities.dataset_authoring.question_group_receipts import planned_question_groups
                from capabilities.task_catalog.allocation import counts_for

                groups = planned_question_groups(inputs['question_groups'], counts_for(inputs['selections']))
            if recipe == 'data.capability' and not args.get('steps'):
                from pipelines.benchmark.design.supply_solver import shared_supply

                contract = value['requirement_contract']
                use_shared_supply = len(template_ids) > 1 and shared_supply(contract)
                value['steps'] = complete_production_steps(
                    value['steps'], inputs['selections'], groups=groups,
                    shared_supply=use_shared_supply,
                    coupled_templates=({tid for tid, entry in catalog.items() if entry.get('reasoning_profile')}
                                       | set(contract['label_counts']) | set(contract['quantity']['per_template'])
                                       | (set(template_ids) if contract['limits'] or shared_supply(contract) else set())))
                if use_shared_supply:
                    value['collection_dispatch'] = 'template-deficits/v1'
            else:
                if coverage:
                    raise ValueError('Instance quotas require the standard data.capability recipe')
                value['steps'] = bind_production_steps(value['steps'])
            validate_production_steps(value['steps'], inputs['selections'],
                                      budget=value['requirement_contract']['budget'])
            if groups:
                from pipelines.benchmark.design.production_allocation import step_allocations

                allocations = step_allocations(value['steps'], inputs['selections'])
                if any(sum(group['template_id'] in allocations[step['id']] and (
                        'question_group_ids' not in step or group['id'] in step['question_group_ids'])
                        for step in value['steps'] if step['uses'] == 'templates.produce') != 1 for group in groups):
                    raise ValueError('All members of a planned question group must fit one S4 template shard')
            from pipelines.benchmark.design.candidate_supply import shard_candidate_supply

            value['candidate_supply'] = shard_candidate_supply(
                value['steps'], inputs['selections'], value['assessment']['scenes'].get('selected_scenes', []))
            value['production_contract'] = 'benchforge.production-stages/v1'
            if any(step.get('arguments', {}).get('evidence_template') for step in value['steps']):
                value['collection_dispatch'] = 'template-deficits/v1'
        except ValueError as error:
            if not authoring_sources:
                draft = Path(directory) / 'plan-request-draft.json'
                write(draft, {key: value for key, value in args.items() if key in FIELDS})
                authoring_sources['request_path'] = str(draft.resolve())
            if not args.get('validate_only'):
                raise ValueError(str(error) + '\nSaved authoring sources: ' + json.dumps(authoring_sources)
                                 + '\nPatch the source file and resubmit its path.') from error
            return {'state': 'needs_plan_revision', 'issues': getattr(error, 'issues', [str(error)]),
                    'authoring_sources': authoring_sources,
                    'next': 'Edit only the listed fields in the existing source file. Validate again using the same path; do not regenerate the whole document.'}
    elif inputs.get('question_groups'):
        raise ValueError('Question groups require a formal production assessment')
    elif args.get('validate_only'):
        return {'state': 'needs_plan_revision', 'issues': ['Provide assessment_path or assessment for validation']}
    if authoring_sources:
        value['authoring_sources'] = authoring_sources
    edit=args.get('_plan_edit')
    application_resolution=None
    if not edit:
        application_resolution=verify_application(active,args)
        if active and active['pending']:
            edit_plan=json.loads(Path(active['plan']).read_text(encoding='utf-8'))
            value['edit_revision']=deepcopy(edit_plan.get('edit_revision',{}))
            if application_resolution is not None:
                value['edit_revision']['markdown_resolution']=deepcopy(application_resolution)
                value['markdown_resolution']=deepcopy(application_resolution)
    if edit:value['edit_revision']=deepcopy(edit)
    markdown=args.get('_user_markdown',args.get('user_markdown'))
    if markdown is not None and (not isinstance(markdown,str) or not markdown.strip() or len(markdown)>512_000):
        raise ValueError('user_markdown must be a non-empty document no larger than 512 KB')
    if markdown is not None:
        value['user_markdown'] = markdown
    target = Path(directory)/'plan.json'
    applied_edit = bool(active and active['pending'] and args.get('applies_edit') == active['plan'])
    base_plan = value.get('edit_revision', {}).get('base_plan') if applied_edit else active['plan'] if active else None
    previous = read(base_plan) if base_plan else None
    if value.get('requirement_contract') and inputs.get('purpose') != 'training':
        from pipelines.benchmark.design.measurement_feedback import feedback_for_plan, feedback_summary, retain_feedback

        observations = inputs.get('observation_requirements', {})
        selected_templates_by_id = {tid: {**catalog[tid], **(
            {'observation_requirements': observations[tid]} if tid in observations else {})} for tid in template_ids}
        feedback_id = args.get('measurement_feedback_id')
        if feedback_id is not None or not previous or new_user_round or args.get('new_task'):
            measurement = feedback_for_plan(selected_templates_by_id, feedback_id)
        else:
            measurement = retain_feedback(previous.get('requirement_contract', {}).get('measurement', {}),
                                          selected_templates_by_id)
        if measurement:
            value['requirement_contract']['measurement'] = measurement
            value['measurement_feedback'] = feedback_summary(measurement)
    elif args.get('measurement_feedback_id') is not None:
        raise ValueError('Measurement feedback requires a structured evaluation production plan')
    if (not value.get('production_contract') and (
            append_request or (previous or {}).get('production_contract') and not new_user_round)):
        raise ValueError('A production revision must retain the structured S1 assessment. '
                         'Resume the existing plan to repair execution, or supply assessment_path for revised requirements.')
    value['stage_review_key'], value['review_revision'] = revision_review(
        value, logical_path(target), previous, base_plan, new_task=args.get('new_task', False), applied_edit=applied_edit,
        draft_edit=bool(edit))
    if 'requirement_contract' in value:
        prior_rev = (previous or {}).get('requirement_contract', {}).get('revision', 0)
        changed = bool(value['review_revision']['changed_fields']) and not value['review_revision'].get('approved_source_extension')
        value['requirement_contract']['revision'] = max(1, prior_rev + int(changed))
    if (request_seq is not None and prior_seq >= 0 and not new_user_round and not append_request and not edit and not applied_edit
            and value['review_revision']['kind'] == 'contract_change'):
        raise ValueError('This production round already has S1. Apply a user workbench edit to change the contract.')
    if new_user_round and not value.get('production_contract'):
        raise ValueError('A new user production request requires a structured production assessment for S1.')
    if new_user_round:
        value['review_revision']['user_request_seq'] = request_seq
    if append_request:
        value['review_revision'].update(kind='user_edit', user_request_action='append', user_request_seq=request_seq)
    if new_user_round or append_request or prior_seq >= 0:
        value['user_production_request_seq'] = request_seq if new_user_round or append_request else prior_seq
    repair = execution_repair_receipt(workspace, session, active, previous, value['review_revision'],
                                      user_edit=bool(edit) or applied_edit or append_request, user_request=new_user_round)
    if repair:
        return {**repair, 'authoring_sources': authoring_sources}
    supply = item_supply = None
    accepted = []
    scene_plan = value.get('assessment', {}).get('scenes')
    if (session and not edit and scene_plan and
            (scene_plan.get('selection_path') or scene_plan.get('selected_scenes')
             or scene_plan.get('theme_quotas') or scene_plan.get('target_scene_count') is not None
             or program_allocations or inputs.get('question_groups'))):
        from pipelines.benchmark.design.scene_supply import reconcile_scene_supply
        supply, accepted = reconcile_scene_supply(scene_plan, inputs.get('service_config'),
                                                 include_receipts=True,
                                                 program_sources=program_allocations,
                                                 question_groups=inputs.get('question_groups', ()))
        if supply.get('question_group_plan_gaps'):
            return {'state': 'needs_plan_revision', 'issues': supply['issues'],
                    'evidence_work': planning_work(value, authoring_sources, scene_supply=supply),
                    'scene_supply': supply, 'authoring_sources': authoring_sources,
                    'next': 'Bind each planned question-group state to an allowed accepted source, or set '
                            'assessment.scenes.designs[].state_key for its planned capture. Group members must '
                            'share a layout. Retain the requested measurement and question count.'}
        if supply['issues'] and (not supply['can_add_scenes'] or not scene_plan.get('designs')):
            return {'state': 'needs_plan_revision', 'issues': supply['issues'],
                    'evidence_work': planning_work(value, authoring_sources, scene_supply=supply),
                    'scene_supply': supply, 'authoring_sources': authoring_sources,
                    'next': 'Preserve the requested quota. Repair the listed scene references or add planned supply before S1 review.'}
    if session and not edit and scene_plan and selections:
        from pipelines.benchmark.design.item_supply import estimate_item_supply

        item_supply = estimate_item_supply(value, catalog, accepted,
                                           len(scene_plan.get('designs') or ())
                                           if scene_plan.get('allow_new_scenes') else 0,
                                           program_sources=program_allocations)
        if item_supply.get('infeasible_templates'):
            issues = [f"{row['template_id']} has no admissible {row['parameter']} value in the selected scenes."
                      for row in item_supply['infeasible_templates']]
            return {'state': 'needs_plan_revision', 'issues': issues, 'item_supply': item_supply,
                    'evidence_work': planning_work(value, authoring_sources, supply=item_supply),
                    'scene_supply': supply, 'authoring_sources': authoring_sources,
                    'next': 'Preserve the user requirements and quantity. Where the template is discretionary, '
                            'choose an executable template for the intended capability. Otherwise use an '
                            'authorized source with a valid target, or plan an eligible new scene if allowed.'}
    if args.get('validate_only'):
        next_step = 'Submit the same file path with validate_only=false. Execution repairs retain the current review and production stage.'
        if value['review_revision']['kind'] == 'contract_change':
            next_step = ('This revision requires a new S1 review. Resolve any active user pause '
                         'or pending instruction before saving it with validate_only=false.')
        return {'state': 'validated', 'authoring_sources': authoring_sources,
                'inherited_fields': inherited, 'review_revision': value['review_revision'],
                'target_items': value['assessment']['dataset']['target_items'],
                **({'measurement_feedback': value['measurement_feedback']} if 'measurement_feedback' in value else {}),
                'candidate_supply': value.get('candidate_supply', {}),
                **({'scene_supply': supply} if supply is not None else {}),
                **({'item_supply': item_supply} if item_supply is not None else {}),
                'next': next_step}
    replay_review = None
    if (request_seq is not None and previous and not new_user_round and not append_request and not edit and not applied_edit
            and previous.get('review_revision', {}).get('user_request_seq') is not None
            and all(previous.get(key) == item for key, item in value.items()
                    if key not in ('stage_review_key', 'review_revision'))):
        # An identical retry keeps the original plan, review deadline and operation audit trail.
        original_target = Path(active['plan'])
        prior_review = review_status(workspace, session)
        same_review = (prior_review.get('key'), prior_review.get('stage')) == (previous['stage_review_key'], 'S1')
        interrupted_before_gate = (request_seq == prior_seq
            and prior_review.get('review_id', 0) == previous['review_revision'].get('previous_review_id'))
        if same_review or interrupted_before_gate:
            target = original_target
            # Recover activation committed before the original S1 gate opened.
            if not same_review:
                prior_review = gate(workspace, session, 'S1', previous['stage_review_key'], str(target))
            replay_review = prior_review
            if request_seq == prior_seq:
                value['review_revision'] = previous['review_revision']
    if replay_review is None:
        review = None
        if markdown is not None:
            value['user_markdown']=markdown
            markdown_path=Path(directory)/'assessment-plan.md'
            markdown_path.write_text(markdown,encoding='utf-8',newline='')
            value['user_markdown_path']=str(markdown_path.resolve())
            if edit:
                value['edit_revision']['markdown_path']=str(markdown_path.resolve())
        if args.get('applies_edit'):value['applies_edit']=args['applies_edit']
        if session and not edit:
            pending = review_status(workspace, session)
            if new_user_round or append_request:
                value['review_revision']['previous_review_id'] = pending.get('review_id', 0)
            if (pending['state'] in ('paused', 'needs_input')
                    and (pending.get('stage'), pending.get('key')) != ('S1', value['stage_review_key'])):
                raise ValueError('Resolve the paused review or saved user instruction before replacing its production contract.')
        # The observation snapshot informs review without defining its frozen identity.
        if item_supply is not None:
            value['item_supply'] = item_supply
        write(target, value)
        publish_current([target, *([markdown_path] if markdown is not None else [])])
        if session:
            activate(workspace,session,str(logical_path(target)),expected=edit['base_plan'] if edit else active['plan'] if active else None,
                     pending=bool(edit),changes=edit['changes'] if edit else ())
        # A saved edit still needs executable application. Its final applied plan
        # owns S1; opening a draft window here would make the user wait twice.
        if session and not edit:
            review = gate(workspace, session, 'S1', value['stage_review_key'], str(logical_path(target)))
    else:
        review = replay_review
    unsupported = [t['id'] for t in value['template_contracts'] if not t['execution']['program_generator']]
    return {'state': 'planned', 'plan': str(target.resolve()), 'pipeline_id': recipe,
            'production_contract': value.get('production_contract'), 'total_steps': len(value['steps']),
            **({'measurement_feedback': value['measurement_feedback']} if 'measurement_feedback' in value else {}),
            'candidate_supply': value.get('candidate_supply', {}),
            'stage_review': review,
            **({'scene_supply': supply} if supply is not None else {}),
            **({'item_supply': item_supply} if item_supply is not None else {}),
            'review_revision': value['review_revision'],
            'inherited_fields': inherited,
            'assessment_status': 'structured' if value.get('assessment') else 'legacy_summary',
            'selections': selections, 'evidence_required_for': unsupported,
            'next': qualify('Apply the saved user edit with pipeline_plan(applies_edit=plan) before pipeline_run. S1 review opens after the executable application is validated.'
                     if edit else (review['next'] if review else 'Continue with pipeline_run.') +
                     ' S2 selects or creates scenes and requires service-issued scene_sources. After S2 review, S3 collects observations, trajectories and annotations, validated by collection.validate through native-source evidence JSONL. Resume this production and present each saved stage artifact. Execution repairs reuse S1; changed requirements are listed in review_revision.changed_fields.')}
