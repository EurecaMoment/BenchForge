import fs from 'node:fs/promises';
import path from 'node:path';
import {defineTool} from '@deepseek-ai/dsh-tools';
import Schema from '@deepseek-ai/schemastery';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {toolName, qualifyToolNames, qualifyDescriptions} from '../tools/benchmark/names.mjs';
import {configuredRegistry, modelEnvironment, modelRole, providerEnvironment} from './tool_credentials.mjs';
import {presentOperationCatalog} from '../tools/benchmark/catalog.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';
import {releaseProcess, releaseProcesses} from './process_cleanup.mjs';
import {databaseEnvironment} from './database_environment.mjs';
import {catalogReader} from '../tools/invocation/catalog_reuse.mjs';
import {currentAccessScope} from '../access/context.mjs';
import {createServiceClient, loadServiceConfig, signAccessScope} from '../tools/scene/service_client.mjs';
import {sceneReviewContext} from '../tools/scene/request_identity.mjs';
import {pythonHostDirectory, pythonHostEnvironment} from './python_environment.mjs';

export const inject = ['tools', 'attachments', 'subprocess'];
export const Config = Schema.object({
  python: Schema.string().default('python3'),
  configPath: Schema.string(),
  serviceConfig: Schema.string(),
  dshRoot: Schema.string(),
  includeTools: Schema.array(Schema.string()),
  environment: Schema.dict(Schema.string()).default({}),
  forwardEnvironment: Schema.array(Schema.string()).default([]),
  maxOutputBytes: Schema.number().min(1024).default(16 * 1024 * 1024),
  toolTimeoutMs: Schema.number().min(1).default(3600000),
  graceMs: Schema.number().min(1).default(1000),
  cleanupTimeoutMs: Schema.number().min(1).default(5000),
});

/** Execute Python tools via the host process service, passing workspace and request, ensuring processes are eventually confirmed as reclaimed. */
export async function invoke(subprocess, python, workspace, configPath, tool, request, signal, options = {}) {
  signal?.throwIfAborted();
  // This deadline belongs to the host. It also bounds a hung interpreter
  // after the runner's cooperative checkpoint deadline.
  const deadline = AbortSignal.timeout(options.toolTimeoutMs ?? 3600000);
  signal = signal ? AbortSignal.any([signal, deadline]) : deadline;
  const cwd = path.resolve(workspace);
  await waitWithSignal(fs.mkdir(cwd, {recursive:true}), signal);
  const env = pythonHostEnvironment({...options.environment, BENCHFORGE_MANAGED_SUBPROCESS:'1'});
  const executable = await waitWithSignal(subprocess.resolveExecutable(python, env, signal), signal);
  signal?.throwIfAborted();
  const argv = [executable, '-m', options.module, tool, '--workspace', cwd, '--input', '-'];
  if (configPath) argv.push('--config', path.resolve(configPath));
  if (options.modelReceipt) argv.push('--model-receipt');
  const handle = subprocess.spawn({argv, cwd: pythonHostDirectory, env, signal, graceMs:options.graceMs ?? 1000,
    stdio:{stdin:{data:JSON.stringify(request)}, stdout:{maxBytes:options.maxOutputBytes ?? 16 * 1024 * 1024}, stderr:{maxBytes:65536}}});
  options.active?.add(handle);
  try {
    const outcome = await waitWithSignal(handle.done, signal);
    signal?.throwIfAborted();
    const stdout = handle.collected.stdout.readFrom(0);
    const stderr = handle.collected.stderr.readFrom(0);
    if (outcome.exitCode !== 0) throw new Error(stderr.text || `BenchForge exited ${outcome.exitCode ?? outcome.signal}`);
    if (stdout.lossy) throw new Error(`BenchForge JSON exceeds maxOutputBytes (${options.maxOutputBytes ?? 16 * 1024 * 1024}); increase the plugin limit for this result.`);
    return JSON.parse(stdout.text, (_key, value) => Object.is(value, -0) ? 0 : value);
  } finally {
    // A CLI result is complete only after all of its owned work has stopped.
    // Explicit background jobs transfer to their own service before returning.
    try {
      await releaseProcess(handle, {active: options.active, timeoutMs: options.cleanupTimeoutMs});
    } catch (error) {
      options.onCleanupError?.(error);
      if (!signal?.aborted) throw error;
    }
    signal?.throwIfAborted();
  }
}

/** Keep all tool data available in the persisted result while presenting compact repeatable receipts. */
export function modelToolReceipt(tool, args, value) {
  if (tool === 'pipeline_plan' && value?.state === 'planned' && value?.plan && Array.isArray(value.selections)) {
    return {...value, selections: value.selections.map(({template_ids, count}) => ({template_ids, count})),
      selection_reasons_in: value.plan};
  }
  if (tool === 'pipeline_catalog' && value?.artifact_dir && args.section !== 'plan_template' &&
      args.include_contracts !== true && (value.execution_contract || value.question_authoring)) {
    const {execution_contract, question_authoring, ...list} = value;
    return {...list, contracts_in: path.join(value.artifact_dir, 'result.json'),
      contract_query: {...args, include_contracts: true}};
  }
  return value;
}

/** Keep the scheduling contract independent of the tool's visible output budget. */
export function compactReceipt(value) {
  const scalars = object => Object.fromEntries(Object.entries(object || {})
    .filter(([, item]) => item === null || ['string','number','boolean'].includes(typeof item))
    .map(([key, item]) => [key, typeof item === 'string' ? item.slice(0, 700) : item]));
  const receipt = scalars(value);
  const decision = value?.decision;
  if (decision?.schema === 'benchforge.decision/v2') {
    // Retain every executable handle and exact scope, without duplicating the
    // underlying findings, evidence rows and full repair reports in metadata.
    const issues = Object.fromEntries(Object.entries(decision.issues || {})
      .map(([step, row]) => [step, {issue:String(row?.issue || '').slice(0,700)}]));
    receipt.decision = {...scalars(decision), issues};
    for (const key of ['remaining','in_flight','ready','measurement_feasibility','recovery_work']) {
      if (decision[key] != null) receipt.decision[key] = decision[key];
    }
    if (Array.isArray(decision.recovery_tasks)) {
      receipt.decision.recovery_tasks = decision.recovery_tasks.filter(task=>task.sources?.item_quality)
        .map(({id,step,operation,target_step,sources})=>({
          id,step,operation,target_step,sources:{item_quality:sources.item_quality},
        }));
    }
    if (Array.isArray(value.repair_actions)) {
      receipt.repair_actions = value.repair_actions.map(({step,operation,examples})=>({
        step,operation,examples:Array.isArray(examples) ? examples.slice(0,3).map(scalars) : [],
      }));
    }
  }
  for (const key of ['stage_review','review_revision'])
    if (value?.[key] && typeof value[key] === 'object') receipt[key] = scalars(value[key]);
  if (value?.runner_start && typeof value.runner_start === 'object') {
    const start = value.runner_start;
    receipt.runner_start = {...scalars(start),
      resume:scalars(start.resume), stage_review:scalars(start.stage_review)};
  }
  if (Array.isArray(value?.issues)) receipt.issues = value.issues.slice(0, 20).map(String);
  if (value?.evidence_work?.schema === 'benchforge.evidence-work/v1')
    receipt.evidence_work = value.evidence_work;
  if (value?.action === 'collect_trajectory_batch' && Array.isArray(value.routes))
    receipt.routes = value.routes.map(scalars);
  if (value?.steps && typeof value.steps === 'object')
    receipt.steps = Object.fromEntries(Object.entries(value.steps).map(([name, step]) => [name,
      {state: String(step?.state || ''), result: typeof step?.result?.stage === 'string' ? {stage: step.result.stage} : {}}]));
  return receipt;
}

export async function registerPythonTools(ctx, config, {definitions, schemas, module}) {
  const active = new Set();
  const lifetime = new AbortController();
  ctx.effect(() => async () => {
    lifetime.abort(new DOMException('BenchForge plugin unloaded', 'AbortError'));
    await releaseProcesses(active, config.cleanupTimeoutMs);
  });
  const snapshot = launchEnvironmentOf(ctx);
  const environment = Object.fromEntries((config.forwardEnvironment || []).map(key => [key,snapshot.get(key)?.value]).filter(([,value])=>value!==undefined));
  const isaacCpuPython = snapshot.get('BENCHFORGE_ISAAC_CPU_PYTHON')?.value;
  if (isaacCpuPython !== undefined) environment.BENCHFORGE_ISAAC_CPU_PYTHON = isaacCpuPython;
  Object.assign(environment,config.environment);
  let accessService, registry;
  try {
    Object.assign(environment,await databaseEnvironment(config.serviceConfig,snapshot,environment));
    if (lifetime.signal.aborted) return lifetime.signal;
    accessService = config.serviceConfig ? await loadServiceConfig(config.serviceConfig, {
      /** Prioritize reading the configured tool environment, falling back to the host startup environment snapshot. */
      getEnvironmentValue: key => environment[key] ?? snapshot.get(key)?.value,
    }) : null;
    if (lifetime.signal.aborted) return lifetime.signal;
    if (config.serviceConfig) environment.BENCHFORGE_SERVICE_CONFIG = path.resolve(config.serviceConfig);
    registry = await configuredRegistry(config.configPath);
  } catch (error) {
    if (lifetime.signal.aborted) return lifetime.signal;
    throw error;
  }
  // A rolling release can dispose the old plugin while dependency loading
  // is pending. Disposed initialization should complete normally, leaving
  // already-started tool executions governed by their abort signal.
  if (lifetime.signal.aborted) return lifetime.signal;
  const service = accessService && createServiceClient(accessService);
  const readCatalog = catalogReader(service && (async (scope, callerSignal) => {
    const signal = AbortSignal.any([AbortSignal.timeout(3000), ...(callerSignal ? [callerSignal] : [])]);
    return (await service('/production/template-catalog', {view: 'revision'}, signal, {scope})).revision;
  }));
  const output = {schema:{type:'object',properties:{},additionalProperties:true},
    /** Serialize tool return values into text results readable by the model. */
    render:(_args,value)=>[{type:'text',text:JSON.stringify(value)}]};
  const operationOutput = {...output,schema:{type:'object',properties:{operation_id:{type:'string',required:true},artifact_dir:{type:'string',required:true}},additionalProperties:true},
    /** Attach concise receipts to result metadata; production projections can still read state even if the host truncates visible text. */
    presentationMeta:(_args,value)=>({benchforgeReceipt:compactReceipt(value)})};
  const statusOutput = {...output,schema:{type:'object',properties:{operations:{type:'array',required:true,items:{type:'object',properties:{id:{type:'string',required:true},tool:{type:'string',required:true},state:{type:'string',required:true}},additionalProperties:true}}},additionalProperties:true}};
  const providers = registry.providers || {};
  const annotation = modelRole(providers, 'annotation');
  const configuredModels = registry.models || {};
  const profiles = Object.values(configuredModels);
  const evaluationModels = Object.keys(configuredModels).filter(name => {
    const spec = configuredModels[name];
    return spec.evaluation !== false && spec.url && spec.model && !('python' in spec) && !('path' in spec);
  });
  const isaacEnvironment = providerEnvironment(environment, snapshot, providers.IsaacSim4A100?.grpc?.token_env);
  for (const [tool, description] of Object.entries(definitions)) {
    if (config.includeTools && !config.includeTools.includes(tool)) continue;
    if (tool === 'model_infer' && !annotation?.url && !profiles.some(profile => profile.dsh_provider && profile.url)) continue;
    if (tool === 'model_eval' && !evaluationModels.length) continue;
    ctx.tools.register(defineTool({name:toolName(tool), description:qualifyToolNames(description),
      parameters:{workspace:{type:'string',required:true,description:'Task workspace bound to the current conversation by the host.'},...qualifyDescriptions(schemas[tool])},
      output:{...(tool==='catalog'?output:tool==='status'?statusOutput:operationOutput),
        render:(args,value)=>[{type:'text',text:JSON.stringify(modelToolReceipt(tool,args,value))}]},
      /** Validate the session workspace and select the corresponding service environment, invoking Python tools with the current trusted access scope. */
      execute:async (args,exec)=>{const {workspace,...request}=args; const signal=exec.signal ? AbortSignal.any([exec.signal,lifetime.signal]) : lifetime.signal;
        if (exec.agent?.session?.header?.cwd && await fs.realpath(workspace) !== await fs.realpath(exec.agent.session.header.cwd)) {
          throw new Error('Use this conversation workspace: ' + exec.agent.session.header.cwd + '. Save task files in its tasks/ subdirectory.');
        }
        let scoped = tool === 'isaac_sim' ? isaacEnvironment : environment;
        if (tool === 'model_infer') {
          const route = sceneReviewContext(exec.agent);
          const model = !route ? annotation : route.review_provider === 'benchforge-models'
            ? modelRole(providers, 'dsh')
            : profiles.find(profile => profile.dsh_provider === route.review_provider && profile.model === route.review_model);
          if (route) request.context = route;
          scoped = await modelEnvironment(environment, snapshot, ctx.get('credentials'), model?.token_env);
        }
        if (tool === 'model_eval') {
          const names = request.models?.length ? request.models : evaluationModels;
          const credentials = ctx.get('credentials');
          for (const name of names) {
            scoped = await modelEnvironment(scoped, snapshot, credentials, configuredModels[name]?.token_env);
          }
        }
        const sessionEnvironment = {...scoped, BENCHFORGE_DSH_SESSION_ID: exec.agent?.session?.id || '', BENCHFORGE_DSH_CALL_ID: exec.callId || ''};
        if (tool === 'pipeline_plan' || tool === 'pipeline_run') {
          sessionEnvironment.BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ = String(ctx.benchforgeSessions.productionRequestSeq(exec.agent?.session));
          sessionEnvironment.BENCHFORGE_DSH_PRODUCTION_REQUEST_ACTION = ctx.benchforgeSessions.productionRequestAction(exec.agent?.session);
          const settings = ctx.benchforgeSessions.productionRequestSettings?.(exec.agent?.session);
          sessionEnvironment.BENCHFORGE_DSH_PRODUCTION_REQUEST_SETTINGS = settings ? JSON.stringify(settings) : '';
        }
        const access = currentAccessScope();
        if (access) {
          if (!accessService) throw new Error('Workspace access requires the configured BenchForge service');
          sessionEnvironment.BENCHFORGE_ACCESS_TICKET = signAccessScope(access, accessService.operatorToken);
          sessionEnvironment.BENCHFORGE_ACCESS_KEY = accessService.operatorToken;
        }
        const result = await readCatalog(tool, request, exec, access, () =>
          invoke(ctx.subprocess,config.python || 'python3',workspace,config.configPath,tool,request,signal,{...config,environment:sessionEnvironment,active,module,
          modelReceipt:module === 'server.cli' && ['pipeline_run', 'pipeline_status'].includes(tool),
          /** Write subprocess reclamation exceptions to a dedicated host log. */
          onCleanupError: error => ctx.logger('benchforge-process-cleanup').error(error)}));
        return tool === 'catalog' && result.workflow
          ? presentOperationCatalog(result, name => Boolean(ctx.tools.executable(name, exec.agent, exec.toolSet)))
          : result;}}));
  }
  return lifetime.signal;
}
