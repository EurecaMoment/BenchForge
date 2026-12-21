"""Agent-owned semantic decomposition, deterministic IDs and executable recipes."""
import re
import json
from hashlib import sha256
from copy import deepcopy
from pathlib import Path
from storage.artifacts import read
from storage.artifacts import write
from capabilities.task_catalog.benchmark import builtin_templates
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.benchmark import capability_id
from capabilities.task_catalog.benchmark import selected_templates
from pipelines.catalog import pipeline_files
from capabilities.task_catalog.benchmark import relevance
from capabilities.task_catalog.execution_support import supports, episode_requirements, event_requirement
from capabilities.benchmark_design.assessment import assessment_with_current_schema
from capabilities.benchmark_design.assessment import validate_assessment
from pipelines.benchmark.design.plan_versions import current
from pipelines.benchmark.design.plan_versions import activate
from pipelines.benchmark.design.plan_versions import verify_application
from pipelines.benchmark.design.plan_input import resolve_request
from pipelines.benchmark.design.plan_input import inherit_revision_inputs
from pipelines.benchmark.design.plan_input import FIELDS
from pipelines.benchmark.design.plan_review import revision_review
from pipelines.benchmark.design.continuity import execution_repair_receipt
from pipelines.benchmark.design.production_steps import complete_production_steps, validate_production_steps
from storage.execution_lock import exclusive_run, RunBusyError
from pipelines.reviews.service import gate, review as review_status
from service_access.tool_names import qualify
from service_access.scene_service import environment_value
from storage.operation_outputs import operation_workspace, logical_path, publish_current


def annotation_requirements(objective, annotations):
    """Preserve structured requirements and recognize explicit trajectory-only deliverables."""
    chinese = re.fullmatch(
        r'(?:采集|生产|生成|录制|记录|提供)\s*(?:[0-9]+|[一二三四五六七八九十百千万]+)\s*(?:条|段)'
        r'(?P<subject>[^，,；;。!?！？]*?)轨迹(?:数据|记录)?[。.!！]?', objective.strip())
    english = re.fullmatch(
        r'(?:collect|produce|record|generate|deliver)\s+\d+\s+'
        r'(?P<subject>(?:(?:native|simulated|robot dog|quadruped|robot|rover|drone|locomotion)\s+)*)'
        r'trajector(?:y|ies)(?:\s+data)?[.!]?', objective.strip(), re.I)
    requested = chinese or english
    if requested and not re.search(r'题目|问答|静态|混合|以及', requested['subject']):
        annotations['require_native_episode'] = True
        if re.search(r'机器狗|无人狗|机器人|无人车|无人机|\b(?:robot|quadruped|rover|drone)\b',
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
        if (type(max_states) is int and quota.get('instance_kind', 'state') == 'state'
                and not episode['registered_trajectory'] and not episode['interactive_episode']
                and quota['instances'] > max_states):
            problems.append(f'{tid}: {quota["instances"]} independent states exceed the planned {max_states} '
                            'scenes. Allocate distinct states or use instance_kind=observation for '
                            'templates that measure distinct calibrated multi-view relationships.')
        if (known and not scenes.get('allow_new_scenes', True) and quota['layouts'] > known):
            problems.append(f'{tid}: layouts={quota["layouts"]} exceeds {known} authorized scene designs')
    if problems:
        raise ValueError('; '.join(problems))


# 为同一会话的计划保存加锁，验证查询仍可并行；锁内统一完成激活与评审发布。
def plan(args, directory, config=None):
    args, authoring_sources = resolve_request(args, operation_workspace(directory))
    session = args.get('_dsh_context', {}).get('session_id')
    if not session or args.get('validate_only'):
        return _plan(args, directory, config, authoring_sources)
    # Serialize only saves in this conversation, including activation and gate
    # publication. Parallel conversations and read-only validation remain free.
    lock = operation_workspace(directory) / 'plan-locks' / sha256(session.encode()).hexdigest()
    try:
        with exclusive_run(lock):
            return _plan(args, directory, config, authoring_sources)
    except RunBusyError as error:
        raise ValueError('Another plan revision is being saved in this conversation. Retry after it finishes.') from error


# 解析任务选择、评估方案和执行步骤，校验生产契约后保存计划、版本和评审回执。
def _plan(args, directory, config, authoring_sources):
    if type(args.get('new_task', False)) is not bool:
        raise ValueError('new_task must be a boolean')
    session = args.get('_dsh_context', {}).get('session_id')
    from capabilities.task_catalog.template_admission import planned_template_scope

    active = current(operation_workspace(directory), session) if session else None
    prior = read(active['plan']) if active and not args.get('new_task') else {}
    declarations = args.get('inputs', {}).get('template_candidates', prior.get('inputs', {}).get('template_candidates', []))
    with planned_template_scope(declarations, builtin_templates()):
        return _plan_with_templates(args, directory, config, authoring_sources, session, active)


def _plan_with_templates(args, directory, config, authoring_sources, session, active):
    workspace = operation_workspace(directory)
    previous = read(active['plan']) if active else None
    request_seq = args.get('_dsh_context', {}).get('production_request_seq')
    request_action = args.get('_dsh_context', {}).get('production_request_action')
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
    selectors = {k: args[k] for k in ('capability', 'capabilities', 'template_ids', 'task_ids') if args.get(k)}
    selections = deepcopy(args.get('selections', []))
    if not selectors and not selections:
        tids = re.findall(r'\b(?:C\d{2}|P\d{3})-T\d{2}\b', objective, re.I)
        tasks = re.findall(r'\b(?:C\d{2}|P\d{3})\b(?!-T)', objective, re.I)
        caps = re.findall(r'\bN\d{1,2}\b', objective, re.I)
        if tids:
            selectors['template_ids'] = [t.upper() for t in tids]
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
    inputs = deepcopy(args.get('inputs', {}))
    inputs.update({k: args[k] for k in ('evidence', 'seed', 'split', 'service_config') if k in args})
    if 'target_items' in args:
        inputs.setdefault('target_items', args['target_items'])
    if not inputs.get('service_config') and environment_value('BENCHFORGE_SERVICE_CONFIG'):
        inputs['service_config'] = environment_value('BENCHFORGE_SERVICE_CONFIG')
    pipeline = deepcopy(definitions[recipe])
    if args.get('steps'):
        pipeline['steps'] = deepcopy(args['steps'])
    candidates = []
    if recipe == 'data.capability' and not args.get('steps'):
        if not selections and selectors:
            chosen = selected_templates(selectors)
            if not chosen:
                raise ValueError('No document templates match the explicit selection')
            ids = [t['id'] for t in chosen]
            selections = [{'template_ids': ids, 'count': args.get('target_items', max(30, len(ids))),
                           'reason': 'Explicit user capability/task/template selection; catalog links retained.'}]
        if not selections:
            candidates = sorted([t for t in catalog.values() if relevance(t, objective)], key=lambda t: relevance(t, objective), reverse=True)[:12]
            # The caller is the DSH semantic agent; lexical search only retrieves candidates.
            return {'state': 'needs_template_selection', 'objective': objective,
                    'candidates': [{'id': t['id'], 'task': t['task_name'], 'title': t['title'], 'conditions': t['effective_measurement_conditions'], 'execution': supports(t['id'])} for t in candidates],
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
        inputs.update(selections=selections, split=inputs.get('split', 'train'), seed=inputs.get('seed', 20261013))
    from capabilities.task_catalog.allocation import instance_quotas
    from capabilities.task_catalog.composed_templates import planned_difficulty, structural_band

    coverage = instance_quotas(inputs.get('selections', selections))
    for tid, band in planned_difficulty(inputs.get('selections', selections)).items():
        template = catalog.get(tid) or {}
        profile = template.get('reasoning_profile')
        if not template.get('reasoning_contract') or not profile or structural_band(profile) != band:
            raise ValueError(f'{tid}: {band} requires an admitted template or registered candidate with that executable reasoning band')
    value = {'schema': 'benchforge.pipeline/v1', 'version': 1, 'pipeline_id': recipe,
             'objective': objective, 'inputs': inputs, 'steps': pipeline['steps'], 'selections': selections,
             'template_contracts': []}
    from capabilities.dataset_authoring.production import collection_replay_contract, generator_dependencies
    template_ids = dict.fromkeys(tid for selection in selections for tid in selection['template_ids'])
    declared_observations = inputs.get('observation_requirements', {})
    if not isinstance(declared_observations, dict) or declared_observations.keys() - template_ids.keys():
        raise ValueError('Plan observation requirements must be keyed by an allocated template ID')
    for tid in template_ids:
        template = catalog[tid]
        contract = {key: template[key] for key in ('id', 'task_id', 'task_name', 'protocol_id', 'parameters',
                    'effective_measurement_conditions', 'output_schema', 'catalog_capability_links')}
        declared = declared_observations.get(tid, template.get('observation_requirements'))
        if template.get('base_template_id', tid) == 'C75-T03' and (not previous or new_user_round):
            declared = {**(declared or {}), 'native_object_lifecycle': True}
        controller = (declared or {}).get('long_horizon_controller') if isinstance(declared, dict) else None
        if controller is not None:
            from capabilities.dataset_authoring import multi_room_control, retained_control

            eligible = {
                'C81-T01': {retained_control.VERSIONS['gripper'], multi_room_control.VERSION},
                'C83-T01': {retained_control.VERSIONS['gripper_joint']},
            }
            base = template.get('base_template_id', tid)
            if not isinstance(controller, str) or controller not in eligible.get(base, ()):
                raise ValueError(f'{tid}: long_horizon_controller must select a supported native skill controller')
        event = event_requirement(template, declared)
        if event_requirement(template) not in (None, event):
            raise ValueError(f'{tid}: plan observation requirements cannot replace the template native event')
        if declared is not None:
            from capabilities.dataset_authoring.observation_inputs import sensor_channels

            declared = deepcopy(declared)
            channels = sensor_channels(declared.get('channels', ()))
            prior = next((row for row in (previous or {}).get('template_contracts', [])
                          if row['id'] == tid), {})
            prior_observations = prior.get('observation_requirements') or {}
            from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

            new_sensor_contract = not previous or new_user_round or not prior
            if channels and (new_sensor_contract
                             or prior_observations.get('sensor_mount_contract') == MOUNT_CONTRACT):
                declared['sensor_mount'] = 'rigid_camera_carrier'
                declared['sensor_mount_contract'] = MOUNT_CONTRACT
                _check_sensor_endpoint(declared, channels, config, tid)
            contract['observation_requirements'] = declared
            inputs.setdefault('observation_requirements', {})[tid] = deepcopy(declared)
        execution = supports(tid)
        contract.update(execution=execution, replay_contract=collection_replay_contract(template),
                        generator_dependencies=generator_dependencies(template, execution))
        value['template_contracts'].append(contract)
    if args.get('assessment') is not None:
        try:
            value['assessment'] = validate_assessment(args['assessment'], selections, inputs)
            value['assessment'] = assessment_with_current_schema(value['assessment'])
            annotation_requirements(objective, value['assessment'].setdefault('annotations', {}))
            # Normalize the derived quantity on both initial plans and revisions.
            # Missing redundant inputs must not change the review identity.
            inputs.setdefault('target_items', value['assessment']['dataset']['target_items'])
            if not previous or new_user_round:
                from capabilities.dataset_authoring.quantity import validate_quantity_contract

                inputs.setdefault('quantity_contract', 'exact')
                validate_quantity_contract(inputs['quantity_contract'])
                _validate_instance_supply(coverage, value['assessment']['scenes'],
                                          value['template_contracts'], catalog)
            value['scene_object_contract'] = 'scene-program-object-ids/v1'
            if session:
                from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration

                unavailable = []
                value['evidence_supply'] = {}
                for entry in value['template_contracts']:
                    tid = entry['id']
                    template = catalog[tid]
                    if 'observation_requirements' in entry:
                        template = {**template, 'observation_requirements': entry['observation_requirements']}
                    try:
                        validate_contract_declaration(template)
                        execution = entry['execution']
                        derivation = execution.get('native_derivation')
                        if not derivation:
                            unavailable.append(tid + ' (missing executable answer program)')
                            continue
                        missing = [field for field in ('oracle', 'inputs') if field not in derivation]
                        if missing:
                            raise RuntimeError(f'BenchForge catalog error for {tid}: native derivation is missing '
                                               + ', '.join(missing) + '. The saved request does not need editing.')
                        value['evidence_supply'][tid] = {
                            'answer_program': derivation['oracle'],
                            'inputs': derivation['inputs'],
                            'source_scope': execution.get('scope', 'approved template evidence'),
                            **episode_requirements(template, value['assessment']['annotations']),
                        }
                    except ValueError as error:
                        unavailable.append(tid + ' (' + str(error) + ')')
                if unavailable:
                    raise ValueError('S1 cannot allocate templates without an executable answer and scorer: '
                                     + ', '.join(unavailable)
                                     + '. Select an executable template of the same task, or admit a new version.')
            from capabilities.scene_authoring.contracts.requirements import validate_asset_requirements
            validate_asset_requirements(value['assessment'].get('scenes', {}),
                robot_locomotion=value['assessment'].get('annotations', {}).get('require_robot_locomotion', False))
            inputs.setdefault('scene_sources', [])
            inputs.setdefault('selections', selections)
            groups = []
            if 'question_groups' in inputs:
                from capabilities.dataset_authoring.question_group_receipts import planned_question_groups
                from capabilities.task_catalog.allocation import counts_for

                groups = planned_question_groups(inputs['question_groups'], counts_for(inputs['selections']))
            if recipe == 'data.capability' and not args.get('steps'):
                value['steps'] = complete_production_steps(
                    value['steps'], inputs['selections'] if coverage or groups else None, groups=groups,
                    coupled_templates={tid for tid, entry in catalog.items() if entry.get('reasoning_profile')})
            else:
                if coverage:
                    raise ValueError('Instance quotas require the standard data.capability recipe')
                validate_production_steps(value['steps'])
            validate_production_steps(value['steps'], inputs['selections'])
            if groups:
                from pipelines.benchmark.design.production_allocation import step_allocations

                allocations = step_allocations(value['steps'], inputs['selections'])
                if any(sum(group['template_id'] in allocations[step['id']] and (
                        'question_group_ids' not in step or group['id'] in step['question_group_ids'])
                        for step in value['steps'] if step['uses'] == 'templates.produce') != 1 for group in groups):
                    raise ValueError('All members of a planned question group must fit one S4 template shard')
            value['production_contract'] = 'benchforge.production-stages/v1'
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
    value['stage_review_key'], value['review_revision'] = revision_review(
        value, logical_path(target), previous, base_plan, new_task=args.get('new_task', False), applied_edit=applied_edit,
        draft_edit=bool(edit))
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
    supply = None
    scene_plan = value.get('assessment', {}).get('scenes')
    if (session and not edit and scene_plan and
            (scene_plan.get('selection_path') or scene_plan.get('selected_scenes')
             or scene_plan.get('theme_quotas') or scene_plan.get('target_scene_count') is not None)):
        from pipelines.benchmark.design.scene_supply import reconcile_scene_supply
        supply = reconcile_scene_supply(scene_plan, inputs.get('service_config'))
        if supply['issues'] and not supply['can_add_scenes']:
            return {'state': 'needs_plan_revision', 'issues': supply['issues'],
                    'scene_supply': supply, 'authoring_sources': authoring_sources,
                    'next': 'Preserve the requested quota. Repair the listed scene references or add planned supply before S1 review.'}
    if args.get('validate_only'):
        next_step = 'Submit the same file path with validate_only=false. Execution repairs retain the current review and production stage.'
        if value['review_revision']['kind'] == 'contract_change':
            next_step = ('This revision requires a new S1 review. Resolve any active user pause '
                         'or pending instruction before saving it with validate_only=false.')
        return {'state': 'validated', 'authoring_sources': authoring_sources,
                'inherited_fields': inherited, 'review_revision': value['review_revision'],
                'target_items': value['assessment']['dataset']['target_items'],
                **({'scene_supply': supply} if supply is not None else {}),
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
            'stage_review': review,
            **({'scene_supply': supply} if supply is not None else {}),
             'review_revision': value['review_revision'],
            'inherited_fields': inherited,
            'assessment_status': 'structured' if value.get('assessment') else 'legacy_summary',
            'selections': selections, 'evidence_required_for': unsupported,
            'next': qualify('Apply the saved user edit with pipeline_plan(applies_edit=plan) before pipeline_run. S1 review opens after the executable application is validated.'
                     if edit else (review['next'] if review else 'Continue with pipeline_run.') +
                     ' S2 selects or creates scenes and requires service-issued scene_sources. After S2 review, S3 collects observations, trajectories and annotations, validated by collection.validate through native-source evidence JSONL. Resume this production and present each saved stage artifact. Execution repairs reuse S1; changed requirements are listed in review_revision.changed_fields.')}
