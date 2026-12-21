import path from 'node:path';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import Schema from '@deepseek-ai/schemastery';
import {createServiceClient,loadServiceConfig,signAccessScope} from '../service_client.mjs';
import {createCaptureAssociations} from './capture_associations.mjs';
import {createCaptureContinuation} from './continuation.mjs';
import {repairImageContent} from './repair_evidence.mjs';
import {defineDomain, domainTable} from '@deepseek-ai/dsh-storage-domain';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {z} from 'zod';
import {createStageReviewReader,reviewReadConfig} from '../../../production/reviews.mjs';
import {invoke} from '../../../host/python_tools.mjs';
import {databaseEnvironment} from '../../../host/database_environment.mjs';
import {configuredRegistry,providerEnvironment} from '../../../host/tool_credentials.mjs';
import {assignedScene} from '../../../presets/subagent_policy.mjs';
import {runWithAccessScope} from '../../../access/context.mjs';

export const name = 'benchforge-capture';
export const inject = ['benchforgeAccess','storageDomain','agents','sessionController','sessionQuery','subagents','subprocess'];
export const Config = Schema.object({
  ...reviewReadConfig,
  productionConfig: Schema.string().default(''),
  workspacePaths: Schema.array(Schema.string()).default([]),
  productionPython: Schema.string().default('python3'),
  operationConfig: Schema.string().default(''),
  revision: Schema.string().default('live-production-v1'),
});
const captures = defineDomain({name:'benchforge_capture_continuation',version:1,tables:{runs:domainTable(z.object({
  owner:z.string(),run_id:z.string(),generation:z.string(),submitted_at:z.number(),state:z.string(),
  observation:z.record(z.string(),z.unknown()).optional(),error:z.string().optional(),notice_key:z.string().optional(),
  finished_at:z.number().optional(),blocked_at:z.number().optional(),blocker:z.record(z.string(),z.unknown()).optional(),
  retained:z.union([
    z.object({run_id:z.string(),operation:z.string(),task:z.string(),revision:z.number(),batch:z.string()}),
    z.object({run_id:z.string(),request:z.string(),task:z.string(),seq:z.number()}),
  ]).optional(),
  scene_id:z.string().optional(),task_seq:z.number().optional(),
  service_recovery:z.object({identity:z.string(),attempts:z.number().int().positive()}).optional(),
  delivery_error:z.string().optional(),delivery_failures:z.number().int().nonnegative().optional(),
  continuation:z.object({progress:z.string(),attempts:z.number().int().nonnegative(),notice:z.string()}).optional(),
}))}});

/** 装配持久化采集续接、服务读取和会话恢复钩子，并在宿主卸载时回收后台任务。 */
export async function apply(ctx, config) {
  const environment = launchEnvironmentOf(ctx);
  const loaded = await loadServiceConfig(config.productionConfig, {
    /** 从启动环境快照解析采集服务需要的配置值。 */
    getEnvironmentValue: name => environment.getFrom(name, ['process', 'project-env', 'user-env']),
  });
  const {configPath} = loaded;
  const configuredRoots = config.workspacePaths?.length ? config.workspacePaths : [path.dirname(configPath)];
  /** 合并配置根目录和已注册工作区，过滤空路径并去重。 */
  const roots = (cwd, sessionId) => ctx.benchforgeAccess.rootsFor([sessionId], configuredRoots).map(workspace => workspace.path)
    .filter(root => {
      const relative = path.relative(root, cwd);
      return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
    });
  const associations = createCaptureAssociations({ctx, roots});
  const domain = await ctx.storageDomain.open(captures), controller = new AbortController(), timers = new Set();
  const service = createServiceClient(loaded);
  async function readOwner(id,signal) {
    const live = ctx.agents.get(id);
    if (live) return live;
    const observed = await ctx.get('sessionQuery').observeSession(id,{signal,projectionMode:'none'});
    try {
      // Read the durable native log without constructing an ordinary Agent for a delegated child.
      const events = [...observed.events];
      const queued = {'next-step':[], 'next-turn':[]};
      for (const {type,data} of events) if (type === 'agent/inbox/spliced' && queued[data.target])
        queued[data.target].splice(data.start,data.removedCount || 0,...(data.inserted || []));
      const requestHeader = events.findLast(event=>event.type==='request/header')?.data.header;
      return {id,status:'inactive',ctx,options:requestHeader?.config || {},
        session:{header:observed.header,snapshotEvents:()=>events,requestHeader:()=>requestHeader},
        inbox:{nextStep:queued['next-step'],nextTurn:queued['next-turn']}};
    } finally {observed[Symbol.dispose]();}
  }
  async function resolveAgent(id) {
    const result = await ctx.sessionController.resolveAgent(id);
    if (result.error) throw result.error;
    return result.agent;
  }
  async function scoped(id,signal,operation) {
    const owner = await readOwner(id,signal);
    const scope = await ctx.benchforgeAccess.scopeForHeader(owner.session.header);
    return runWithAccessScope(scope,()=>operation(owner));
  }
  const review = createStageReviewReader({...config,service}).latest;
  async function readReview(_workspace,id,now,signal) {
    const owner = await readOwner(id,signal);
    const parent = owner.session.header.parentSession || id;
    const access = ctx.benchforgeAccess;
    const header = ctx.agents.get(parent)?.session.header || access.storedHeader(parent);
    const scope = await access.scopeForHeader(header);
    const value = await runWithAccessScope(scope,()=>review(header.cwd,parent,now,signal));
    return assignedScene(owner,access) && value?.stage!=='S1' && value?.state!=='paused' ? null : value;
  }
  async function deliverMessage(id,message,signal) {
    const owner = await readOwner(id,signal);
    if (owner.session.header.origin === 'subagent') {
      const parent = owner.session.header.parentSession;
      if (!ctx.agents.get(parent)) await resolveAgent(parent);
      return ctx.get('subagents').deliverHostPrompt(id,message.content,message.source,signal);
    }
    const agent = ctx.agents.get(id) || await resolveAgent(id);
    const pending = [...agent.inbox.nextStep,...agent.inbox.nextTurn].find(item=>item.source?.noticeKey===message.source?.noticeKey);
    if (pending && agent.status === 'running') return;
    if (pending) agent.inbox.remove(pending.id);
    if (agent.status === 'running') agent.steer(pending || message); else agent.followup(pending || message);
  }
  let retainedEnvironment;
  async function invokeOwned(owner, signal, tool, request, timeout) {
    const scope = await ctx.benchforgeAccess.scopeForHeader(owner.session.header);
    retainedEnvironment ??= (async()=>{
      const registry = await configuredRegistry(config.operationConfig);
      const database = await databaseEnvironment(config.productionConfig,environment);
      return providerEnvironment(database,environment,registry.providers?.IsaacSim4A100?.grpc?.token_env);
    })().catch(error=>{retainedEnvironment=undefined;throw error;});
    return invoke(ctx.subprocess,config.productionPython,owner.session.header.cwd,config.operationConfig,
      tool,request,AbortSignal.any([signal,AbortSignal.timeout(timeout)]),{module:'server.cli',environment:{
        ...await retainedEnvironment,
        BENCHFORGE_SERVICE_CONFIG:configPath,
        BENCHFORGE_DSH_SESSION_ID:owner.id,
        BENCHFORGE_ACCESS_TICKET:signAccessScope(scope,loaded.operatorToken),
        BENCHFORGE_ACCESS_KEY:loaded.operatorToken,
      }});
  }
  const continuation = createCaptureContinuation({table:domain.table('runs'),artifacts:loaded.config.artifacts,
    repairImages:(tasks,agent,signal)=>repairImageContent(tasks,agent,signal,{access:ctx.benchforgeAccess,service}),
    /** 在当前可信访问作用域内读取采集服务接口。 */
    read:(route,args,signal,owner)=>scoped(owner,signal,()=>service(route,args,AbortSignal.any([signal,AbortSignal.timeout(route==='/wait'?75000:15000)]))),
    signal:controller.signal,readReview,readOwner,deliverMessage,
    retryService:(taskId,owner,signal)=>scoped(owner,signal,()=>service('/retry',{task_id:taskId},
      AbortSignal.any([signal,AbortSignal.timeout(15000)]))),
    observeRetained:(capture,owner,signal)=>invokeOwned(owner,signal,'observe_retained_views',
      {operation_id:capture.operation},30000),
    advanceTrajectory:(capture,owner,signal)=>invokeOwned(owner,signal,'isaac_sim',
      {action:'collect_trajectories',request_id:capture.request},75000),
    createMessage:createUserMessage,/** 把后台采集续接异常写入宿主日志。 */ onError:error=>ctx.logger(name).error(error),
    /** 通过官方会话控制器取得或恢复指定原生 Agent。 */
    resolveAgent});
  ctx.provide('benchforgeCapture', {associations,continuation,revision:config.revision});
  ctx.effect(()=>async()=>{
    controller.abort();for (const timer of timers) clearTimeout(timer);
    await continuation.dispose();await domain.close();
  },'benchforge capture continuation');
  ctx.on('ready',/** 宿主就绪后恢复持久化的后台采集观察。 */ ()=>continuation.restore());
  /** 延迟协调已恢复会话的采集状态，避免在组合阶段直接驱动会话。 */
  function recover(agent) {
    // Composition cannot drive an agent. Recover after its creation boundary.
    const timer = setTimeout(/** 在延迟恢复点绑定原生 Agent 并协调其最新采集，记录异常且卸载后停止工作。 */ async()=>{
      timers.delete(timer);
      if (controller.signal.aborted) return;
      try {
        await continuation.resume(agent);
        const cwd=agent.session.header?.cwd;
        if (cwd && roots(cwd, agent.id).length && agent.session.header?.origin !== 'subagent')
          await continuation.reconcile(agent,{recover:true});
      } catch(error) {ctx.logger(name).error(error);}
    },0);
    timer.unref?.();timers.add(timer);
  }
  ctx.on('agent/created',/** 在 Agent 完成创建后安排延迟恢复，避免组合阶段直接驱动会话。 */ ({agent})=>recover(agent));
  for (const agent of ctx.agents.list()) recover(agent);
  ctx.on('agent/turn-stopping',/** 结束轮次前登记仍需宿主持有的采集等待，保留未完成任务。 */ payload=>continuation.stopping(payload));
  ctx.on('agent/pre-step', /** 官方准入允许后同步父生产会话的采集关联与续接状态，再进入下一步。 */ async ({agent,signal}, next) => {
    const decision = await next();
    if (decision.kind !== 'enter') return decision;
    const cwd = agent.session.header?.cwd;
    if (cwd && roots(cwd, agent.id).length && agent.session.header?.origin !== 'subagent') {
      await associations.record(agent, agent.session.snapshotEvents().slice(-64));
      await continuation.reconcile(agent,{signal});
    }
    return decision;
  });
}
