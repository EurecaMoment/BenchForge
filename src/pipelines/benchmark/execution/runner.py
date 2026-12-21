"""Persisted recipe execution; durable remote submissions and local artifacts resume."""
import json
from pathlib import Path
from capabilities.task_catalog.catalog_source import builtin_templates
from stat import S_ISREG
from urllib.error import URLError
from storage.artifacts import read
from storage.artifacts import write
from pipelines.benchmark.execution.artifact_graph import ArtifactGraph
from pipelines.benchmark.execution.artifact_graph import binding_roots
from pipelines.benchmark.execution.artifact_graph import make_record
from pipelines.benchmark.execution.repair import create_plan
from capabilities.dataset_authoring.production import produce
from capabilities.dataset_authoring.production import package
from pipelines.benchmark.execution.stage_review import STAGES
from pipelines.reviews.service import gate, review
from pipelines.benchmark.design.plan_versions import current as active_plan
from capabilities.scene_library.source_policy import check_source
from capabilities.scene_library.source_policy import load_policy
from storage.execution_lock import exclusive_run, RunBusyError
from pipelines.benchmark.execution.bindings import MissingBinding
from pipelines.benchmark.execution.bindings import bind
from pipelines.benchmark.execution.scene_handoff import production_bindings
from pipelines.benchmark.execution.review_steps import review_scope
from pipelines.benchmark.execution.review_steps import completed_stage
from service_access.scene_service import service_call
from service_access.http_tools import GatewayUnavailable, ResourceWait
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.benchmark.design.production_steps import validate_production_steps
from capabilities.benchmark_design.stages import COLLECTION_OPERATIONS, stage_of
from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.production_allocation import step_allocations
from storage.operation_outputs import operation_workspace, logical_path, physical_path, logical_value, publish_current, persistent_outputs
from pipelines.benchmark.execution.delivery_contract import verify_delivery
from pipelines.benchmark.execution.run_identity import run_root as resolve_run_root, validate_rebinding


def collection_changed(result):
    versions = {**result.get('source_versions', {}), result['evidence']: result.get('evidence_version')}
    for name, expected in versions.items():
        try:
            info = Path(name).stat()
        except FileNotFoundError:
            return True
        if expected != [info.st_size, info.st_mtime_ns]:
            return True
    return False

SERVICE_ROUTES = {'benchforge.start': '/start', 'benchforge.capture': '/capture',
                  'benchforge.asset': '/asset', 'benchforge.refine': '/refine', 'benchforge.extend': '/extend',
                  'benchforge.observe': '/inspect', 'benchforge.evidence': '/evidence',
                  'benchforge.task_code': '/task-code'}


# 按操作类型分派场景验收、采集验证、嵌套流水线及普通服务步骤。
def execute_step(step, arguments, directory, environment, client):
    operation = step['uses']
    if operation == 'scene.acceptance' or operation in COLLECTION_OPERATIONS:
        from pipelines.benchmark.execution.production_stages import scene_acceptance, validate_collection, validate_evidence
        handler = {'scene.acceptance': scene_acceptance, 'collection.validate': validate_collection,
                   'evidence.validate': validate_evidence}[operation]
        if 'question_group_ids' in step and operation == 'collection.validate':
            arguments = {**arguments, 'question_group_ids': step['question_group_ids'],
                         'question_group_count': step['question_group_count'],
                         'question_group_slot_start': step['question_group_slot_start']}
        from capabilities.task_catalog.template_admission import planned_template_scope

        if operation in COLLECTION_OPERATIONS:
            with planned_template_scope(environment.get('_template_candidates', []), builtin_templates()):
                return handler(arguments, directory, environment, client)
        return handler(arguments, directory, environment, client)
    if operation == 'pipeline':
        from pipelines.catalog import pipeline_files
        recipes = {p['id']: p for p in pipeline_files()}
        recipe = recipes[step['pipeline_id']]
        inputs = arguments
        steps = recipe['steps']
        nested = {'schema': 'benchforge.pipeline/v1', 'version': 1, 'pipeline_id': recipe['id'], 'inputs': inputs, 'steps': steps}
        nested_path = Path(directory)/'nested-plan.json'
        write(nested_path, nested)
        nested_root = Path(directory)/'nested-run'
        saved = nested_root/'plan.json'
        if saved.exists():
            write(nested_path, read(saved))
        return run({'plan': str(nested_path), 'run': str(nested_root), '_workspace': environment['_workspace'], 'bindings': inputs,
                    '_dsh_context': environment.get('_dsh_context', {}), '_review_nested':True,
                    '_review_scope': environment.get('_review_scope')}, directory,
                   config=environment.get('_operation_config'), client=client)
    if operation == 'templates.produce':
        if environment.get('_template_candidates'):
            from capabilities.task_catalog.template_admission import approved_templates, planned_template_scope

            approved = {row['id']: row for row in approved_templates(builtin_templates())}
            with planned_template_scope(environment['_template_candidates'], builtin_templates()) as pending:
                for tid in counts_for(arguments.get('selections', [])):
                    if tid in pending and approved.get(tid) != pending[tid]:
                        raise ValueError(f'{tid}: complete independent executable template admission before S4')
        expected = environment.get('_allocations', {}).get(step['id'])
        if expected is not None and dict(counts_for(arguments.get('selections', []))) != expected:
            raise ValueError('Resolved S4 inputs changed the saved plan allocation')
        allocation = environment.get('_allocations', {})
        shard = {}
        if len(allocation) > 1:
            offsets = {}
            total_offset = 0
            for key, quantities in allocation.items():
                if key == step['id']:
                    break
                total_offset += sum(quantities.values())
                for tid, quantity in quantities.items():
                    offsets[tid] = offsets.get(tid, 0) + quantity
            shard = {'_item_id_start': total_offset,
                     '_template_offsets': offsets,
                     '_template_totals': dict(counts_for(environment['inputs']['selections']))}
        collection = next((environment.get(key) for key in binding_roots(step.get('arguments', {}).get('evidence'))
                           if isinstance(environment.get(key), dict) and
                           environment[key].get('state') == 'completed' and
                           environment[key].get('evidence') == arguments.get('evidence')), None)
        group_templates = counts_for(arguments['selections'])
        group_ids = step.get('question_group_ids')
        planned_groups = [group for group in environment.get('_planned_question_groups', [])
                          if group['template_id'] in group_templates and (group_ids is None or group['id'] in group_ids)]
        if group_ids is not None:
            shard['_template_offsets'] = {}
        return produce({**arguments, **shard, '_workspace': environment['_workspace'],
                        '_production_run_id': environment.get('_run_key'), '_production_step_id': step['id'],
                        '_validated_collection': collection,
                        '_planned_question_groups': planned_groups,
                        '_template_observation_requirements': environment.get('_template_observation_requirements', {}),
                        '_template_replay_contracts': environment.get('_template_replay_contracts', {}),
                        '_template_generator_dependencies': environment.get('_template_generator_dependencies', {}),
                        '_require_native_episode': (environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode', False),
                        '_require_robot_locomotion': (environment.get('_assessment') or {}).get('annotations', {}).get('require_robot_locomotion', False),
                        '_service_config': environment['inputs'].get('service_config')}, directory)
    if operation == 'data.package':
        from capabilities.evaluation.benchmark.delivery_quality import audit_delivery

        source_step = next(iter(binding_roots(step.get('arguments', {}).get('dataset'))), None)
        collection = environment.get('_dataset_collections', {}).get(source_step)
        collections = [collection] if collection else [
            value for value in environment.values() if isinstance(value, dict)
            and value.get('validation_contract') == 'benchforge.collection-validation/v2']
        group_ids = step.get('question_group_ids')
        planned_groups = [group for group in environment.get('_planned_question_groups', [])
                          if group_ids is None or group['id'] in group_ids]
        return package({**arguments, '_workspace': environment['_workspace'],
                        '_validated_collections': collections,
                        '_planned_question_groups': planned_groups,
                        '_quality_controls': environment['inputs'].get('question_quality_controls'),
                        '_service_config': environment['inputs'].get('service_config')}, directory, audit=audit_delivery)
    if operation in SERVICE_ROUTES:
        session_id = environment.get('_dsh_context', {}).get('session_id')
        if session_id:
            request_context = arguments.setdefault('context', {})
            if not isinstance(request_context, dict):
                raise ValueError('context must be an object')
            if request_context.get('session_id') not in (None, session_id):
                raise ValueError('context.session_id conflicts with the active DSH session')
            request_context['session_id'] = session_id
        if operation in ('benchforge.start', 'benchforge.capture', 'benchforge.asset', 'benchforge.refine', 'benchforge.extend'):
            arguments.setdefault('request_key', environment['_run_key']+'.'+step['id'])
        if not environment['inputs'].get('service_config'):
            raise MissingBinding('$inputs.service_config')
        result = client(SERVICE_ROUTES[operation], arguments, environment['inputs']['service_config'])
        if operation == 'benchforge.task_code' and (result['returncode'] != 0 or result.get('timed_out')):
            raise RuntimeError('Task-code adapter failed: '+str(result))
        return result
    raise ValueError(f'Unknown pipeline operation: {operation}')


# 在运行锁或私有持久输出上下文内推进一次执行，允许状态读取独立进行。
def run(args, directory, config=None, client=service_call):
    """Advance one run under a lock; status readers need not acquire it."""
    run_root = resolve_run_root(args, directory)
    args = {**args, 'run': str(run_root)}
    from service_access.access_scope import current_access
    try:
        if current_access() is not None:
            with persistent_outputs(run_root, config) as private:
                return logical_value(_run_locked({**args, 'run': str(private)}, directory, config, client))
        with exclusive_run(run_root):
            return _run_locked(args, directory, config, client)
    except RunBusyError:
        committed = RunDocuments(run_root).load('state.json', {})
        return {**committed, 'run': str(logical_path(run_root)), 'state': 'waiting',
                'execution_state': committed.get('state'), 'executor_active': True,
                'next': 'Another executor holds this run. Observe pipeline_status for committed progress.'}


# 冻结并恢复运行计划，解析步骤绑定，执行未完成步骤并保存阶段和产物状态。
def _run_locked(args, directory, config, client):
    plan_path = Path(args['plan']).resolve()
    plan = read(plan_path)
    run_root = Path(args['run']).resolve() if args.get('run') else Path(directory)/'pipeline_run'
    run_root.mkdir(parents=True, exist_ok=True)
    documents = RunDocuments(run_root)
    previous_plan = documents.load('plan.json')
    state = documents.load('state.json') or {'schema': 'benchforge.pipeline-state/v1', 'steps': {}, 'state': 'running'}
    state['run_path'] = str(logical_path(run_root))
    validate_rebinding(previous_plan, plan, state)
    if state['state'] == 'completed':
        if logical_value(previous_plan) != logical_value(plan):
            raise ValueError('This run is complete. Execute the revised plan in a new run.')
        saved_inputs = {**plan.get('inputs', {}), **state.get('bindings', {})}
        changed = [key for key, value in production_bindings(args.get('bindings'), plan).items()
                   if key not in saved_inputs or logical_value(value) != logical_value(saved_inputs[key])]
        if changed:
            raise ValueError('This run is complete. Changed bindings require a new run: ' + ', '.join(sorted(changed)))
        policy = load_policy(args['_workspace'], saved_inputs.get('service_config'))
        check_source(policy, source_path=plan_path)
        if state.get('execution_mode', policy['execution_mode']) != policy['execution_mode']:
            raise ValueError('Execution mode changed; create a new pipeline run to preserve its original policy')
        if any(state['steps'].get(step['id'], {}).get('state') != 'completed' or
               'result' not in state['steps'][step['id']] for step in plan['steps']):
            raise ValueError('Completed run is missing a saved step receipt')
        return {'run': str(run_root.resolve()), 'outputs': {key: row['result'] for key, row in state['steps'].items()},
                **state}
    state['source_plan'] = str(logical_path(plan_path))
    documents.save('plan.json', plan)
    # Older deployments may have no private receipt copies. Reconstruct only
    # PostgreSQL-authored step results, never trust mutable workspace state.json.
    for step_id, prior in state.get('steps', {}).items():
        if prior.get('result') is None:
            continue
        result_path = run_root/'steps'/step_id/'result.json'
        try:
            if read(result_path) == prior['result']:
                continue
        except (FileNotFoundError, UnicodeError, ValueError):
            pass
        write(result_path, prior['result'])
    bindings = production_bindings(args.get('bindings'), plan)
    if previous_plan == plan and isinstance(bindings.get('scene_sources'), list):
        # A partial resume must retain the exact reused revisions selected in this plan and already accepted.
        selected = {(row.get('task_id') or row.get('id'), row.get('revision'))
                    for row in plan.get('inputs', {}).get('scene_selection', {}).get('selected_scenes', [])}
        submitted = {(row.get('task_id'), row.get('revision')) for row in bindings['scene_sources']
                     if isinstance(row, dict)}
        for step in plan.get('steps', []):
            if step.get('uses') != 'scene.acceptance':
                continue
            prior = state.get('steps', {}).get(step['id'], {}).get('result') or {}
            for row in prior.get('scenes', []):
                key = (row.get('task_id'), row.get('revision'))
                if row.get('state') == 'accepted' and key in selected and key not in submitted:
                    bindings['scene_sources'] = [*bindings['scene_sources'], {'task_id': key[0], 'revision': key[1]}]
                    submitted.add(key)
    state['bindings'] = {**production_bindings(state.get('bindings'), plan), **bindings}
    inputs = {**plan.get('inputs', {}), **state['bindings']}
    policy = load_policy(args['_workspace'], inputs.get('service_config'))
    check_source(policy, source_path=plan_path)
    for key in ('error', 'next', 'missing_binding', 'step', 'stage_review', 'waiting_shards'):
        state.pop(key, None)
    state['total_steps'] = len(plan['steps'])
    state['production_contract'] = plan.get('production_contract')
    state.setdefault('run_id', f'run-{logical_path(run_root).name}')
    execution_mode = policy['execution_mode']
    prior_mode = state.get('execution_mode')
    if prior_mode and prior_mode != execution_mode:
        raise ValueError('Execution mode changed; create a new pipeline run to preserve its original policy')
    state['execution_mode'] = execution_mode
    if execution_mode == 'production' and not plan.get('assessment') and any(step.get('uses') == 'templates.produce' for step in plan['steps']):
        state.update(state='needs_plan_revision', error='Production requires a saved assessment with S1-S5 dependencies',
                     next='Use benchforge_pipeline_plan with assessment_path, then continue the saved production plan.')
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state}
    if execution_mode == 'production' and plan.get('assessment'):
        try:
            validate_production_steps(plan['steps'], plan['inputs'].get('selections', []))
        except ValueError as error:
            state.update(state='needs_plan_revision', error=str(error),
                         next='Use benchforge_pipeline_plan to compile S1-S5 and retain existing artifacts. This old plan cannot skip S2/S3.')
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
    if execution_mode == 'production' and plan.get('assessment'):
        if inputs.get('selections') != plan['inputs'].get('selections'):
            raise ValueError('Production bindings cannot change the saved plan allocation')
        if inputs.get('question_groups', []) != plan['inputs'].get('question_groups', []):
            raise ValueError('Production bindings cannot change the saved question group recipes')
    context = args.get('_dsh_context', {})
    session = context.get('session_id')
    scope = args.get('_review_scope') or (review_scope(plan, logical_path(run_root), logical_path(plan_path)) if session else None)
    if context.get('session_id'):
        sessions = state.setdefault('context', {}).setdefault('session_ids', [])
        if context['session_id'] not in sessions:
            sessions.append(context['session_id'])
        documents.save('state.json', state)
    graph = ArtifactGraph(run_root)
    artifact_ids = {}
    # The full persisted run path distinguishes nested recipes in separate plans
    # and stays the same when an interrupted submission is resumed.
    environment = {'inputs': inputs, '_workspace': args['_workspace'], '_dsh_context': context,
                   '_operation_config': config,
                   '_run_key': 'pipeline:'+logical_path(run_root).as_posix(), '_review_scope': scope,
                   '_assessment': plan.get('assessment'), '_plan_path': str(plan_path),
                   '_template_candidates': plan['inputs'].get('template_candidates', []),
                   '_planned_question_groups': plan['inputs'].get('question_groups', []),
               '_operation_config': config,
                   '_template_observation_requirements': {
                       row['id']: row['observation_requirements'] for row in plan.get('template_contracts', [])
                       if 'observation_requirements' in row},
                   '_template_replay_contracts': {
                       row['id']: row['replay_contract'] for row in plan.get('template_contracts', [])
                       if 'replay_contract' in row},
                   '_template_generator_dependencies': {
                       row['id']: row['generator_dependencies'] for row in plan.get('template_contracts', [])
                       if 'generator_dependencies' in row},
                   '_plan_family': plan.get('stage_review_key') or str(logical_path(plan_path))}
    if execution_mode == 'production' and plan.get('assessment'):
        environment['_allocations'] = step_allocations(plan['steps'], plan['inputs']['selections'])
    # 在推进前核对活动计划及待应用用户编辑，计划被替代或待更新时停止执行。
    def remember_collection(step):
        if step['uses'] == 'templates.produce':
            source = next(iter(binding_roots(step.get('arguments', {}).get('evidence'))), None)
            if source in environment:
                environment.setdefault('_dataset_collections', {})[step['id']] = environment[source]

    def plan_guard():
        owner_plan = scope['plan'] if scope else str(plan_path)
        active=active_plan(args['_workspace'],session) if session else None
        same_plan = bool(active) and Path(active['plan']).resolve() == Path(owner_plan).resolve()
        if active and (not same_plan or active['pending']):
            state.update(state='needs_plan_application' if same_plan else 'plan_superseded',
                active_plan=active['plan'],changed_sections=active['changes'],
                next='Read the saved edited assessment, update scene/task code and executable steps, and call pipeline_plan with applies_edit='+active['plan']+'. Retain its assessment, allocation and inputs. Use a new run; do not execute the old plan.')
            documents.save('state.json', state)
            return {'run':str(run_root.resolve()),**state}
        if active and not args.get('_review_nested'):
            for key in ('seed','split','target_items','selections','scene_selection','target_scene_count','preserve_source_splits'):
                expected = plan['inputs'].get(key, False) if key == 'preserve_source_splits' else plan['inputs'].get(key)
                if key in args.get('bindings',{}) and args['bindings'][key]!=expected:
                    raise ValueError('Run bindings must honor the active edited '+key)
    blocked=plan_guard()
    if blocked:return blocked
    # 持久化需要等待的评审状态及下一步提示，并返回当前运行回执。
    def waiting(value):
        state.update(state=value['state'], stage_review=value,
                     next=value['next'])
        documents.save('state.json', state)
        return {'run':str(run_root.resolve()), **state}
    environment['_source_policy'] = policy
    environment['_collection_issue_report'] = True
    current = {}
    grouped = any(step.get('arguments', {}).get('evidence_template') for step in plan['steps'])
    if session:
        current = review(args['_workspace'],session)
        own_failed_collection = (current['state'] == 'check_failed' and current.get('stage') == 'S3'
                                 and current.get('key') == scope['run'] + ':stage:S3')
        independent = grouped and current.get('continuation_mode') == 'automatic' and current.get('stage') in ('S2', 'S3', 'S4')
        if (current['state'] in ('waiting_user', 'paused', 'needs_input', 'check_failed')
                and not own_failed_collection
                and not (independent and current['state'] in ('waiting_user', 'check_failed'))):
            return waiting(current)
        if not args.get('_review_nested'):
            initial = gate(args['_workspace'],session,'S1',plan.get('stage_review_key',str(plan_path)),str(plan_path))
            if not initial['can_continue']:
                return waiting(initial)
    unpublished_steps = set()

    # Commit new step trees and the current review receipt before opening its review.
    def checkpoint():
        if not session:
            return None
        for stage in STAGES[1:]:
            if not scope['members'][stage] or stage in scope['continued_stages']:
                continue
            outputs = completed_stage(scope, stage)
            if outputs is None:
                return None
            artifact_path = physical_path(Path(scope['run'])/'reviews'/(stage+'.json'))
            artifact = {'schema': 'benchforge.stage-review/v1', 'stage': stage,
                        'plan': scope['plan'], 'outputs': outputs}
            if not artifact_path.exists() or read(artifact_path) != artifact:
                write(artifact_path, artifact)
            paths = [artifact_path, run_root / 'state.json', run_root / 'plan.json',
                     *(physical_path(row['result_path']) for row in outputs)]
            publish_current([path for path in paths if path.is_file()], trees=unpublished_steps)
            unpublished_steps.clear()
            value = gate(args['_workspace'],session,stage,scope['run']+':stage:'+stage,str(logical_path(artifact_path)))
            if not value['can_continue']:
                return waiting(value)
            if stage == 'S3' and args.get('_repair_s3_review'):
                return {'run': str(logical_path(run_root)), **state, 'stage_review': value}
            scope['continued_stages'].append(stage)
        return None
    # A legacy collection may reference the writer's mutable ledger. Invalidate
    # the affected S3 receipt before checkpoint() can reopen it while visiting S2.
    # Already delivered descendants keep their published lineage.
    for position, step in enumerate(plan['steps']):
        if step.get('uses') not in COLLECTION_OPERATIONS:
            continue
        prior = state['steps'].get(step['id'], {})
        if prior.get('state') != 'completed':
            continue
        dependent = {step['id']}
        for later in plan['steps'][position + 1:]:
            if dependent.intersection(binding_roots(later.get('arguments', {}))):
                dependent.add(later['id'])
        if any(state['steps'].get(key, {}).get('state') == 'completed' for key in dependent - {step['id']}):
            continue
        result = prior['result']
        if (not result.get('collection_revision') or collection_changed(result)
                or ('evidence' in bindings and bindings['evidence'] != result.get('submitted_evidence'))):
            for key in dependent:
                state['steps'].pop(key, None)
            state.setdefault('collection_recovery', []).append({
                'step': step['id'], 'previous_artifact_id': (prior.get('artifact') or {}).get('artifact_id'),
                'previous_evidence': result['evidence'], 'previous_version': result.get('evidence_version')})
            documents.save('state.json', state)
    parallel_stages = grouped and (not session or current.get('continuation_mode') == 'automatic')
    deferred = {}
    for step in plan['steps']:
        blocked=plan_guard()
        if blocked:return blocked
        prior = state['steps'].get(step['id'])
        operation = step['uses']
        dependencies = set(binding_roots(step.get('arguments', {}))) - {'inputs'}
        if grouped and not (prior and prior['state'] == 'completed'):
            if any(key not in environment for key in dependencies):
                continue
        if prior and prior['state'] == 'completed':
            arguments = bind(step.get('arguments', {}), environment)
            saved_request = documents.load('steps/' + step['id'] + '/request.json')
            if grouped and operation in COLLECTION_OPERATIONS and saved_request:
                # The accepted shard owns its source revisions and its frozen ledger.
                # Appending verified scenes or records to the batch leaves those inputs intact.
                used = {(row['task_id'], row['revision'])
                        for row in prior['result'].get('used_scene_sources', saved_request['scene_sources'])}
                allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
                if used <= allowed:
                    arguments['scene_sources'] = saved_request['scene_sources']
                if 'evidence' in saved_request:
                    arguments['evidence'] = saved_request['evidence']
            if saved_request != arguments:
                if operation == 'scene.acceptance' and saved_request:
                    old = {(row.get('task_id'), row.get('revision'), row.get('run_id'))
                           for row in (saved_request.get('scene_sources') or [])}
                    new = {(row.get('task_id'), row.get('revision'), row.get('run_id'))
                           for row in (arguments.get('scene_sources') or [])}
                    if old == new:
                        arguments['scene_sources'] = saved_request.get('scene_sources')
                    elif old < new:
                        prior = None
                if prior and saved_request != arguments:
                    raise ValueError(f"Completed step {step['id']} inputs changed. Preserve its source revisions or create a new run for changed evidence.")
            if prior:
                if step['uses'] in COLLECTION_OPERATIONS:
                    for name, version in {**prior['result'].get('source_versions', {}),
                                          prior['result']['evidence']: prior['result'].get('evidence_version')}.items():
                        try:
                            info = Path(name).stat()
                        except FileNotFoundError:
                            info = None
                        if info is None or not S_ISREG(info.st_mode) or version != [info.st_size, info.st_mtime_ns]:
                            raise ValueError('Validated collection or annotation source changed; validate S3 again: ' + name)
                environment[step['id']] = prior['result']
                remember_collection(step)
                prior_artifact = prior.get('artifact')
                if prior_artifact:
                    artifact_ids[step['id']] = prior_artifact.get('artifact_id')
                pending = checkpoint()
                if pending:
                    return pending
                continue
        step_root = run_root/'steps'/step['id']
        step_root.mkdir(parents=True, exist_ok=True)
        unpublished_steps.add(step_root)
        try:
            arguments = bind(step.get('arguments', {}), environment)
            documents.save('steps/' + step['id'] + '/request.json', arguments)
            parent_ids = [artifact_ids[root] for root in binding_roots(step.get('arguments', {})) if root in artifact_ids]
            result = execute_step(step, arguments, step_root, environment, client)
            result_path = step_root/'result.json'
            operation = step.get('uses', 'pipeline')
            # Persist non-terminal receipts too; artifact manifests must point
            # to a readable result when a run pauses for evidence or input.
            write(result_path, result)
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=operation, arguments=arguments, result=result,
                                  parent_ids=parent_ids, declared_type=step.get('artifact_type'),
                                  result_path=str(result_path.resolve()))
            # The new step receipt supersedes the error from a previous attempt.
            state.pop('error', None)
            if result.get('state') in ('needs_evidence', 'needs_input', 'waiting','waiting_user','paused','check_failed',
                                       'needs_plan_application', 'needs_plan_revision', 'plan_superseded'):
                state['steps'][step['id']] = {'state': result['state'], 'result': result, 'artifact': artifact}
                state['state'] = result['state']
                state['next'] = result.get('next') or 'Read exact template conditions, generate/source evidence and rerun with bindings.evidence. Completed upstream steps remain reusable.'
                if result.get('stage_review'):
                    state['stage_review'] = result['stage_review']
                documents.save('state.json', state)
                reply = {'run': str(run_root.resolve()), **state}
                if operation in COLLECTION_OPERATIONS:
                    reply.update(stage='S3', issue=result.get('issue'), repair_progress=result.get('repair_progress'))
                partial_scenes = (parallel_stages and operation == 'scene.acceptance'
                                  and result['state'] == 'needs_evidence' and result.get('scene_sources'))
                if partial_scenes:
                    environment[step['id']] = result
                    artifact_ids[step['id']] = artifact['artifact_id']
                    environment['_partial_scene_supply'] = True
                if (partial_scenes or grouped and operation in (*COLLECTION_OPERATIONS, 'templates.produce', 'data.package')
                        and result['state'] in ('needs_evidence', 'needs_input', 'waiting')):
                    deferred[step['id']] = {**result, 'stage': result.get('stage') or stage_of(step)}
                    continue
                return reply
            if step.get('await_terminal'):
                lifecycle = result.get('state')
                if lifecycle in ('FAILED_FINAL', 'CANCELED'):
                    raise RuntimeError('Upstream scene lifecycle failed: '+str(result))
                if lifecycle != 'SUCCEEDED':
                    state['steps'][step['id']] = {'state': 'waiting', 'result': result, 'artifact': artifact}
                    state['state'] = 'waiting'
                    documents.save('state.json', state)
                    return {'run': str(run_root.resolve()), **state}
            state['steps'][step['id']] = {'state': 'completed', 'result': result, 'artifact': artifact}
            environment[step['id']] = result
            remember_collection(step)
            artifact_ids[step['id']] = artifact['artifact_id']
            state['state'] = 'running'
            documents.save('state.json', state)
            pending = checkpoint()
            if pending:
                return pending
        except MissingBinding as error:
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=step.get('uses', 'pipeline'), arguments=step.get('arguments', {}),
                                  result={}, parent_ids=[], declared_type=step.get('artifact_type'),
                                  result_path=None, error=str(error))
            repair = create_plan(run=run_root, artifact=artifact, failure_code='missing_binding', reason=str(error))
            graph.append_repair(repair)
            state.update(state='needs_input', missing_binding=str(error), step=step['id'], artifact=artifact, repair=repair)
            documents.save('state.json', state)
            return {'run': str(run_root.resolve()), **state}
        except Exception as error:
            retryable = isinstance(error, (TimeoutError, ConnectionError, GatewayUnavailable, ResourceWait))
            if isinstance(error, URLError):
                retryable = isinstance(error.reason, (TimeoutError, ConnectionError))
            if grouped and operation in COLLECTION_OPERATIONS and retryable:
                issue = str(error) or type(error).__name__
                result = {'state': 'waiting', 'stage': 'S3', 'issue': issue,
                          'next': 'Resume this shard with its saved acquisition request and original job IDs.',
                          'repair_progress': issue}
                if 'question_group_ids' in step:
                    result['question_group_ids'] = step['question_group_ids']
                state['steps'][step['id']] = {'state': 'waiting', 'result': result}
                deferred[step['id']] = result
                state['state'] = 'waiting'
                documents.save('state.json', state)
                continue
            artifact = make_record(graph=graph, run_id=state['run_id'], step_id=step['id'],
                                  operation=step.get('uses', 'pipeline'), arguments=step.get('arguments', {}),
                                  result={}, parent_ids=[], declared_type=step.get('artifact_type'),
                                  result_path=None, error=str(error))
            repair = create_plan(run=run_root, artifact=artifact, failure_code='execution_error', reason=str(error))
            graph.append_repair(repair)
            state['steps'][step['id']] = {'state': 'failed', 'error': str(error), 'artifact': artifact, 'repair': repair}
            from service_access.scene_service import ScenePreflightRejected
            if isinstance(error, ScenePreflightRejected):
                state['steps'][step['id']]['preflight'] = error.preflight
            state['state'] = 'failed'
            state['error'] = str(error)
            documents.save('state.json', state)
            if execution_mode == 'production' and stage_of(step) in ('S3', 'S4', 'S5') and isinstance(error, (ValueError, FileNotFoundError)):
                recovery = {'stage': stage_of(step), 'issue': str(error),
                            'next': 'Repair the failing step using its saved request and receipt. Submit a revised '
                                    'candidate through the same run and resume the reviewed plan.'}
                if grouped:
                    deferred[step['id']] = {**recovery, 'repair_progress': str(error)}
                    if 'question_group_ids' in step:
                        deferred[step['id']]['question_group_ids'] = step['question_group_ids']
                    continue
                return {'run': str(run_root.resolve()), **state, 'step': step['id'], **recovery}
            raise
    if deferred:
        state.pop('error', None)
        first = next(iter(deferred.values()))
        progress = json.dumps({key: row.get('repair_progress') for key, row in deferred.items()},
                              sort_keys=True, separators=(',', ':'))
        state.update(state=first.get('state', 'needs_evidence'), next=first.get('next'),
                     waiting_shards={step_id: {key: result[key] for key in (
                         'stage', 'shortfall', 'instance_coverage', 'issue', 'repair_progress', 'question_group_ids'
                     ) if key in result} for step_id, result in deferred.items()})
        documents.save('state.json', state)
        return {'run': str(run_root.resolve()), **state, 'stage': first.get('stage'),
                'repair_progress': progress}
    if execution_mode == 'production' and plan.get('assessment') and not session:
        outputs = [{'uses': step['uses'], 'result': state['steps'][step['id']]['result']}
                   for step in plan['steps']]
        try:
            verify_delivery(plan, outputs, 'S4')
            verify_delivery(plan, outputs, 'S5')
        except (ValueError, OSError, KeyError, TypeError) as error:
            state.update(state='failed', error=str(error),
                         next='Repair the delivered datasets to match the saved S1 allocation, then resume this run.')
            documents.save('state.json', state)
            raise
    state['state'] = 'completed'
    state.pop('next', None)
    state.pop('missing_binding', None)
    state.pop('step', None)
    state.pop('stage_review', None)
    documents.save('state.json', state)
    return {'run': str(run_root.resolve()), 'outputs': {k: v['result'] for k, v in state['steps'].items()}, **state}


# 补齐操作所属工作区身份后执行生产流水线。
def pipeline_run(args, directory, config=None):
    # Core operations directory is workspace/operations/id.
    args = {**args, '_workspace': str(operation_workspace(directory))}
    bindings = production_bindings(args.get('bindings'), {'assessment': True})
    if bindings.get('s3_preflight_only') is True:
        from pipelines.benchmark.execution.production_stages import scene_acceptance, validate_collection
        root = resolve_run_root(args, directory)
        documents = RunDocuments(root)
        plan = documents.load('plan.json')
        state = documents.load('state.json') or {}
        if not plan or plan != read(Path(args['plan']).resolve()):
            raise ValueError('S3 preflight requires the frozen plan of the indicated run')
        persisted = production_bindings(state.get('bindings'), plan)
        inputs = {**plan['inputs'], **persisted}
        env = {'inputs': inputs, '_assessment': plan.get('assessment'), '_workspace': args['_workspace'],
               '_planned_question_groups': plan['inputs'].get('question_groups', []),
               '_plan_family': plan.get('stage_review_key') or str(Path(args['plan']).resolve()),
               '_source_policy': load_policy(args['_workspace'], inputs.get('service_config'))}
        scenes, waiting_for_s2 = [], False
        for step in plan['steps']:
            if step.get('uses') != 'scene.acceptance':
                continue
            saved = state.get('steps', {}).get(step['id'], {})
            if saved.get('state') == 'completed':
                scenes.extend(saved['result']['scene_sources'])
                continue
            waiting_for_s2 = True
            arguments = {'scene_sources': bindings.get('scene_sources', inputs.get('scene_sources'))}
            partial = scene_acceptance(arguments, directory, env, service_call, preparation=True)
            scenes.extend(partial.get('scene_sources', []))
        if not scenes:
            raise ValueError('S3 preflight requires accepted scene revisions from this run')
        from capabilities.task_catalog.template_admission import planned_template_scope

        with planned_template_scope(plan['inputs'].get('template_candidates', []), builtin_templates()):
            report = validate_collection({'scene_sources': scenes, 'evidence': bindings.get('evidence')},
                                         directory, env, service_call, preflight=True)
        return {'run': str(root), 'preflight_only': True, 'ready': report['state'] == 'completed' and not waiting_for_s2,
                **report, **({'state': 'needs_evidence', 'stage': 'S3', 'waiting_for_s2': True,
                              'next': 'Keep the validated evidence and prepare sources for the remaining S2 scenes. '
                                      'Resume formal S3 after the planned S2 acceptance and review.'}
                             if waiting_for_s2 else {})}
    return run(args, directory, config)


# 从可信运行文档读取状态，缺少可信状态时拒绝仅凭目录推断运行。
def status(args, directory=None, config=None):
    documents = RunDocuments(args['run'])
    state = documents.load('state.json')
    if state is None:
        raise ValueError('No trusted pipeline state exists for this run')
    if state['state'] == 'completed' and not state.get('source_plan'):
        frozen = documents.load('plan.json') or {}
        revision = frozen.get('review_revision') or {}
        if revision.get('kind') == 'new_task' and not revision.get('base_plan') and frozen.get('stage_review_key'):
            state['source_plan'] = frozen['stage_review_key']
    # Previously saved needs_evidence receipts can use newly supported oracles
    # immediately, without resubmitting evidence or rewriting the audit ledger.
    for step in state.get('steps', {}).values():
        result = step.get('result') or {}
        if result.get('stage') == 'S3' and result.get('state') == 'needs_evidence' and result.get('shortfall'):
            from pipelines.benchmark.execution.production_stages import annotation_repair_contract
            result['annotation_repair'] = annotation_repair_contract(result['shortfall'])
    return {'run': str(Path(args['run']).resolve()), **state}
