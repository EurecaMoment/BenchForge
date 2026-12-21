import fs from 'node:fs/promises';
import path from 'node:path';
import {defineTool} from '@deepseek-ai/dsh-tools';
import Schema from '@deepseek-ai/schemastery';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {toolName, qualifyToolNames, qualifyDescriptions} from '../tools/benchmark/names.mjs';
import {configuredRegistry, modelRole, providerEnvironment} from './tool_credentials.mjs';
import {presentOperationCatalog} from '../tools/benchmark/catalog.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';
import {releaseProcess, releaseProcesses} from './process_cleanup.mjs';
import {databaseEnvironment} from './database_environment.mjs';
import {currentAccessScope} from '../access/context.mjs';
import {loadServiceConfig, signAccessScope} from '../tools/scene/service_client.mjs';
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
  graceMs: Schema.number().min(1).default(1000),
  cleanupTimeoutMs: Schema.number().min(1).default(5000),
});

/** 通过宿主进程服务执行 Python 工具，传入工作区及请求并确保进程最终被确认回收。 */
export async function invoke(subprocess, python, workspace, configPath, tool, request, signal, options = {}) {
  signal?.throwIfAborted();
  const cwd = path.resolve(workspace);
  await fs.mkdir(cwd, {recursive:true});
  const env = pythonHostEnvironment({...options.environment, BENCHFORGE_MANAGED_SUBPROCESS:'1'});
  const executable = await subprocess.resolveExecutable(python, env, signal);
  signal?.throwIfAborted();
  const argv = [executable, '-m', options.module, tool, '--workspace', cwd, '--input', '-'];
  if (configPath) argv.push('--config', path.resolve(configPath));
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

/** 注册 Python 工具定义、可信环境和会话访问凭据，并把取消及进程清理绑定到插件寿命。 */
/** 保留顶层标量、步骤状态和审核快照标量，供生产投影在回执文本被截断时读取。 */
function compactReceipt(value) {
  const scalars = object => Object.fromEntries(Object.entries(object || {})
    .filter(([, item]) => item === null || ['string','number','boolean'].includes(typeof item))
    .map(([key, item]) => [key, typeof item === 'string' ? item.slice(0, 700) : item]));
  const receipt = scalars(value);
  for (const key of ['stage_review','review_revision'])
    if (value?.[key] && typeof value[key] === 'object') receipt[key] = scalars(value[key]);
  if (Array.isArray(value?.issues)) receipt.issues = value.issues.slice(0, 20).map(String);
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
  Object.assign(environment,await databaseEnvironment(config.serviceConfig,snapshot,environment));
  lifetime.signal.throwIfAborted();
  const accessService = config.serviceConfig ? await loadServiceConfig(config.serviceConfig, {
    /** 优先读取已配置的工具环境，再回退到宿主启动环境快照。 */
    getEnvironmentValue: key => environment[key] ?? snapshot.get(key)?.value,
  }) : null;
  lifetime.signal.throwIfAborted();
  if (config.serviceConfig) environment.BENCHFORGE_SERVICE_CONFIG = path.resolve(config.serviceConfig);
  const output = {schema:{type:'object',properties:{},additionalProperties:true},
    /** 将工具返回值序列化为模型可读取的文本结果。 */
    render:(_args,value)=>[{type:'text',text:JSON.stringify(value)}]};
  const operationOutput = {...output,schema:{type:'object',properties:{operation_id:{type:'string',required:true},artifact_dir:{type:'string',required:true}},additionalProperties:true},
    /** 在结果元数据中附带精简回执，宿主截断可见文本后生产投影仍能读取状态。 */
    presentationMeta:(_args,value)=>({benchforgeReceipt:compactReceipt(value)})};
  const statusOutput = {...output,schema:{type:'object',properties:{operations:{type:'array',required:true,items:{type:'object',properties:{id:{type:'string',required:true},tool:{type:'string',required:true},state:{type:'string',required:true}},additionalProperties:true}}},additionalProperties:true}};
  const registry = await configuredRegistry(config.configPath);
  lifetime.signal.throwIfAborted();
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
      /** 校验会话工作区并选择对应服务环境，以当前可信访问作用域调用 Python 工具。 */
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
          scoped = providerEnvironment(environment, snapshot, model?.token_env);
        }
        if (tool === 'model_eval') {
          const names = request.models?.length ? request.models : evaluationModels;
          for (const name of names) scoped = providerEnvironment(scoped, snapshot, configuredModels[name]?.token_env);
        }
        const sessionEnvironment = {...scoped, BENCHFORGE_DSH_SESSION_ID: exec.agent?.session?.id || '', BENCHFORGE_DSH_CALL_ID: exec.callId || ''};
        if (tool === 'pipeline_plan') {
          sessionEnvironment.BENCHFORGE_DSH_PRODUCTION_REQUEST_SEQ = String(ctx.benchforgeSessions.productionRequestSeq(exec.agent?.session));
          sessionEnvironment.BENCHFORGE_DSH_PRODUCTION_REQUEST_ACTION = ctx.benchforgeSessions.productionRequestAction(exec.agent?.session);
        }
        const access = currentAccessScope();
        if (access) {
          if (!accessService) throw new Error('Workspace access requires the configured BenchForge service');
          sessionEnvironment.BENCHFORGE_ACCESS_TICKET = signAccessScope(access, accessService.operatorToken);
          sessionEnvironment.BENCHFORGE_ACCESS_KEY = accessService.operatorToken;
        }
        const result = await invoke(ctx.subprocess,config.python || 'python3',workspace,config.configPath,tool,request,signal,{...config,environment:sessionEnvironment,active,module,
          /** 将子进程回收异常写入专用宿主日志。 */
          onCleanupError: error => ctx.logger('benchforge-process-cleanup').error(error)});
        return tool === 'catalog' && result.workflow
          ? presentOperationCatalog(result, name => Boolean(ctx.tools.executable(name, exec.agent, exec.toolSet)))
          : result;}}));
  }
}
