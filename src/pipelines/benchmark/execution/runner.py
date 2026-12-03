"""Persisted recipe execution; durable remote submissions and local artifacts resume."""
from pathlib import Path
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
from storage.execution_lock import exclusive_run
from pipelines.benchmark.execution.bindings import MissingBinding
from pipelines.benchmark.execution.bindings import bind
from pipelines.benchmark.execution.review_steps import review_scope
from pipelines.benchmark.execution.review_steps import completed_stage
from service_access.scene_service import service_call
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.benchmark.design.production_steps import validate_production_steps
from capabilities.benchmark_design.stages import COLLECTION_OPERATIONS
from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.production_allocation import step_allocations
from storage.operation_outputs import operation_workspace, logical_path, physical_path, logical_value, publish_current, persistent_outputs
from pipelines.benchmark.execution.delivery_contract import verify_delivery
from pipelines.benchmark.execution.run_identity import run_root as resolve_run_root, validate_rebinding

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
        expected = environment.get('_allocations', {}).get(step['id'])
        if expected is not None and dict(counts_for(arguments.get('selections', []))) != expected:
            raise ValueError('Resolved S4 inputs changed the saved plan allocation')
        return produce({**arguments, '_workspace': environment['_workspace'],
                        '_require_native_episode': (environment.get('_assessment') or {}).get('annotations', {}).get('require_native_episode', False),
                        '_service_config': environment['inputs'].get('service_config')}, directory)
    if operation == 'data.package':
        return package({**arguments, '_workspace': environment['_workspace'],
                        '_service_config': environment['inputs'].get('service_config')}, directory)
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
    if current_access() is not None:
        with persistent_outputs(run_root, config) as private:
            return logical_value(_run_locked({**args, 'run': str(private)}, directory, config, client))
    with exclusive_run(run_root):
        return _run_locked(args, directory, config, client)


# 冻结并恢复运行计划，解析步骤绑定，执行未完成步骤并保存阶段和产物状态。
def _run_locked(args, directory, config, client):
    plan_path = Path(args['plan']).resolve()
    plan = read(plan_path)
    run_root = Path(args['run']).resolve() if args.get('run') else Path(directory)/'pipeline_run'
    run_root.mkdir(parents=True, exist_ok=True)
    frozen = run_root/'plan.json'
    documents = RunDocuments(run_root)
    previous_plan = documents.load('plan.json')
    state = documents.load('state.json') or {'schema': 'benchforge.pipeline-state/v1', 'steps': {}, 'state': 'running'}
    state['run_path'] = str(logical_path(run_root))
    validate_rebinding(previous_plan, plan, state)
    documents.save('plan.json', plan)
    state_path = run_root/'state.json'
    # Older deployments may have no private receipt copies. Reconstruct only
    # PostgreSQL-authored step results, never trust mutable workspace state.json.
    for step_id, prior in state.get('steps', {}).items():
        if prior.get('result') is not None:
            write(run_root/'steps'/step_id/'result.json', prior['result'])
    bindings = dict(args.get('bindings', {}))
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
    state['bindings'] = {**state.get('bindings', {}), **bindings}
    inputs = {**plan.get('inputs', {}), **state['bindings']}
    policy = load_policy(args['_workspace'], inputs.get('service_config'))
    check_source(policy, source_path=plan_path)
    for key in ('error', 'next', 'missing_binding', 'step', 'stage_review'):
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
                   '_assessment': plan.get('assessment'), '_plan_path': str(plan_path)}
    if execution_mode == 'production' and plan.get('assessment'):
        environment['_allocations'] = step_allocations(plan['steps'], plan['inputs']['selections'])
    # 在推进前核对活动计划及待应用用户编辑，计划被替代或待更新时停止执行。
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
    if session:
        current = review(args['_workspace'],session)
        if current['state'] in ('waiting_user','paused','needs_input','check_failed'):
            return waiting(current)
        if not args.get('_review_nested'):
            initial = gate(args['_workspace'],session,'S1',plan.get('stage_review_key',str(plan_path)),str(plan_path))
            if not initial['can_continue']:
                return waiting(initial)
    # 检查完整生产阶段，核对交付数量并为真实阶段产物开启或恢复评审。
    def checkpoint():
        if not session:
            return None
        for stage in STAGES[1:]:
            if not scope['members'][stage] or stage in scope['continued_stages']:
                continue
            outputs = completed_stage(scope, stage)
            if outputs is None:
                return None
            if plan.get('assessment') and stage in ('S4', 'S5'):
                verify_delivery(plan, outputs, stage)
            artifact_path = physical_path(Path(scope['run'])/'reviews'/(stage+'.json'))
            artifact = {'schema': 'benchforge.stage-review/v1', 'stage': stage,
                        'plan': scope['plan'], 'outputs': outputs}
            if not artifact_path.exists() or read(artifact_path) != artifact:
                write(artifact_path, artifact)
            publish_current()
            value = gate(args['_workspace'],session,stage,scope['run']+':stage:'+stage,str(logical_path(artifact_path)))
            if not value['can_continue']:
                return waiting(value)
            scope['continued_stages'].append(stage)
        return None
    for step in plan['steps']:
        blocked=plan_guard()
        if blocked:return blocked
        prior = state['steps'].get(step['id'])
        if prior and prior['state'] == 'completed':
            arguments = bind(step.get('arguments', {}), environment)
            if documents.load('steps/' + step['id'] + '/request.json') != arguments:
                raise ValueError('Completed step inputs changed; use an explicit new run with the same approved plan to revalidate evidence. Do not restart S1 for an execution repair.')
            if step['uses'] in COLLECTION_OPERATIONS:
                file = Path(prior['result']['evidence'])
                if not file.is_file() or prior['result'].get('evidence_version') != [file.stat().st_size, file.stat().st_mtime_ns]:
                    raise ValueError('Validated collection changed; use an explicit new run with the same approved plan and validate S3 again. Do not restart S1 for changed evidence.')
                for name, version in prior['result'].get('source_versions', {}).items():
                    source = Path(name)
                    if not source.is_file() or version != [source.stat().st_size, source.stat().st_mtime_ns]:
                        raise ValueError('Validated collection or annotation source changed; validate S3 again: ' + name)
            environment[step['id']] = prior['result']
            prior_artifact = prior.get('artifact')
            if prior_artifact:
                artifact_ids[step['id']] = prior_artifact.get('artifact_id')
            pending = checkpoint()
            if pending:
                return pending
            continue
        step_root = run_root/'steps'/step['id']
        step_root.mkdir(parents=True, exist_ok=True)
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
            if result.get('state') in ('needs_evidence', 'needs_input', 'waiting','waiting_user','paused','check_failed',
                                       'needs_plan_application', 'needs_plan_revision', 'plan_superseded'):
                state['steps'][step['id']] = {'state': result['state'], 'result': result, 'artifact': artifact}
                state['state'] = result['state']
                state['next'] = result.get('next') or 'Read exact template conditions, generate/source evidence and rerun with bindings.evidence. Completed upstream steps remain reusable.'
                if result.get('stage_review'):
                    state['stage_review'] = result['stage_review']
                documents.save('state.json', state)
                return {'run': str(run_root.resolve()), **state}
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
            raise
    if execution_mode == 'production' and plan.get('assessment'):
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
    return run({**args, '_workspace': str(operation_workspace(directory))}, directory, config)


# 从可信运行文档读取状态，缺少可信状态时拒绝仅凭目录推断运行。
def status(args, directory=None, config=None):
    documents = RunDocuments(args['run'])
    state = documents.load('state.json')
    if state is None:
        raise ValueError('No trusted pipeline state exists for this run')
    return {'run': str(Path(args['run']).resolve()), **state}
