import {projectNotices} from '../context/production_notices.mjs';
import {productionHistory} from '../context/production_history.mjs';
import {staticReview, reviewEffort, reviewGuidance} from './review_effort.mjs';
import {automaticPreset} from '../production/permissions.mjs';
import Schema from '@deepseek-ai/schemastery';
import {createExecutionTuning} from '../workbench/sessions/execution_control.mjs';
import {createSynthesisSessions} from '../workbench/sessions/synthesis.mjs';
import {queryRunSnapshots} from '../workbench/projections/run_queries.mjs';
import {defineDomain, domainTable} from '@deepseek-ai/dsh-storage-domain';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {z} from 'zod';
import {historicalReplacement, sameWorkspacePath} from '../production/receipts.mjs';
import {recoveryCorrection} from '../production/recovery_input.mjs';
import {productionProjection} from '../production/projection.mjs';
import {actionableRecovery, createProductionLifecycle, deferRecoveryQuestion, exhaustedProductionRun, recoverableStageWork} from '../production/lifecycle.mjs';
import {autonomousSessions, autonomousToolDecision, dispatchIsPaused, isQuestionTool} from './production_autonomy.mjs';
import {createStageReviewReader,reviewReadConfig} from '../production/reviews.mjs';
import {createStageReviewClient} from './stage_reviews.mjs';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {databaseEnvironment} from './database_environment.mjs';
import {createServiceClient, loadServiceConfig, signAccessScope} from '../tools/scene/service_client.mjs';
import {runWithAccessScope} from '../access/context.mjs';
import {outputLimitProjection, createOutputLimitRecovery} from './output_limit_recovery.mjs';
import {ApiError} from './session_scope.mjs';
import {createProductionControl} from './production_control.mjs';
import {isProductionRequest} from '../production/request.mjs';

export const name = 'benchforge-session-operations';

/** A worker waiting only for messages cannot complete the parent's formal repair task. */
export function waitingOnlyForMessages(child, state) {
  if (child.inbox?.nextTurn?.length || child.inbox?.nextStep?.length ||
      state.view.pendingCaptures?.length || state.view.decision?.in_flight?.length) return false;
  const pending = Object.values(state.calls);
  return pending.length > 0 && pending.every(call => call.name === 'wait_agent');
}
export const inject = ['storageDomain', 'sessionProjections', 'sessionController', 'agents', 'subprocess'];
export const Config = Schema.object({
  ...reviewReadConfig,
  revision: Schema.string().default('live-production-v1'),
  autonomyManifest: Schema.string().default(''),
  autonomyVersion: Schema.string().default(''),
  dispatchPauseFile: Schema.string().default(''),
  python: Schema.string().default('python3'),
  productionConfig: Schema.string().default(''),
  environment: Schema.dict(Schema.string()).default({}),
  cleanupTimeoutMs: Schema.number().min(1).default(5000),
  reviewTimeoutMs: Schema.number().min(1).default(15000),
  maxStopRecoveries: Schema.number().min(1).default(4),
  maxStopsWithoutProgress: Schema.number().min(1).default(8),
  maxPreparationConcurrency: Schema.natural().min(1).default(8),
  productionTimeoutMs: Schema.number().min(1000).max(86_400_000).default(86_400_000),
  productionIdleTimeoutMs: Schema.number().min(1000).max(86_400_000).default(14_400_000),
});

const notices = defineDomain({name:'benchforge_production',version:1,tables:{sessions:domainTable(z.object({
  sessionId:z.string(),workspace:z.string(),plan:z.string(),run:z.string(),revision:z.number(),
  key:z.string(),suspended:z.boolean(),suspensionReason:z.string().optional(),
  workflowState:z.string().optional(),waitState:z.string().optional(),
  wake:z.object({stateRev:z.number().optional(),requestSeq:z.number().optional(),turn:z.number().optional(),
    at:z.number(),startedAt:z.number()}).optional(),
  review:z.object({review_id:z.number(),stage:z.string(),artifact:z.string(),deadline:z.number(),state:z.string(),
    continuation_mode:z.enum(['timed','manual','automatic']).optional(),
    revision:z.number().int().nonnegative().optional()}).nullable(),
})),notifications:domainTable(z.object({sessionId:z.string(),keys:z.array(z.string())}))}});

const stageTools = new Set(['benchforge_pipeline_plan', 'benchforge_pipeline_run', 'benchforge_stage_review',
  'benchforge_scene', 'benchforge_isaac_sim']);
export function permitsProductionRecovery(saved,view,reason) {
  if (exhaustedProductionRun(view, saved?.review ?? view?.review)) return false;
  if (view?.serviceBlock) return false;
  if (['paused','waiting_user','needs_input','superseded'].includes(saved?.review?.state)) return false;
  if (['paused','interrupted','completed'].includes(view?.state)) return false;
  if (view?.state==='needs_plan_revision' &&
      (reason!=='host-reload' || !view.active || view.stage!=='S1' || saved?.suspended ||
       ['paused','waiting_user','needs_input','superseded'].includes(view.review?.state))) return false;
  if (view?.state === 'needs_input' && !recoverableStageWork(view, saved?.review)) return false;
  if (!saved?.suspended) return true;
  return !saved.suspensionReason && (saved.waitState==='evidence' ||
    (view?.state || saved.workflowState)==='needs_evidence');
}

/** Assemble production lifecycle, phase review, and session control interfaces so that stop, resume, and background notifications are managed uniformly with host scope. */
export function qualityRunTarget(view, review) {
  // A streaming run may report S2/S3/S4 as its earliest unfinished stage
  // while completed shards already have formal S5 review work.
  const reconcilePending = ['disposed','parent'].includes(view.stopReason) &&
    view.decision?.next_action === 'await_receipt' && !view.review;
  if (!view.active || exhaustedProductionRun(view, review) ||
      !['S2', 'S3', 'S4', 'S5'].includes(view.stage) || !view.plan || !view.run || view.serviceBlock ||
      ['completed', 'paused', 'waiting_user', 'needs_plan_revision'].includes(view.state) ||
      view.state === 'interrupted' && !reconcilePending ||
      review?.stage === 'S5' && ['waiting_user', 'paused', 'superseded'].includes(review.state)) return null;
  return {plan: view.plan, run: view.run};
}

export async function apply(ctx, config) {
  const dispatchPaused = () => dispatchIsPaused(config.dispatchPauseFile);
  function pausedAgent(agent) {
    if (!dispatchPaused() || !agent?.session?.header) return false;
    const {session} = agent;
    return autonomous(agent.id) || productionSession(session, agent) || projection.stateOf(session).view.active ||
      (session.header.origin === 'subagent' && Boolean(ctx.get('benchforgeAccess')?.get(agent.id)));
  }
  const environment = {...config.environment, ...await databaseEnvironment(
    config.productionConfig, launchEnvironmentOf(ctx), config.environment)};
  const projection=await ctx.sessionProjections.register(productionProjection);
  const outputProjection=await ctx.sessionProjections.register(outputLimitProjection);
  const outputRecovery=createOutputLimitRecovery({projection:outputProjection,createMessage:createUserMessage,
    maxRecoveries:config.maxStopRecoveries,
    canRecover:(agent, reason)=> {
      if (dispatchPaused() || control.isClosed(agent)) return false;
      const parent = agent.session.header.parentSession || agent.id;
      const saved = table.get(parent);
      const parentAgent=ctx.agents.get(parent);
      const view=parentAgent && projection.stateOf(parentAgent.session).view;
      return permitsProductionRecovery(saved,view,reason);
    },
    canRecoverTransport:(agent, reason)=>{
      if (dispatchPaused() || control.isClosed(agent)) return false;
      const {view}=projection.stateOf(agent.session);
      const review=table.get(agent.id);
      return permitsProductionRecovery(review,view,reason)
        && !['paused','waiting_user','completed'].includes(view.state)
        && !ctx.get('benchforgeCapture')?.continuation.hasPendingWait?.(agent);
    }});
  const domain=await ctx.storageDomain.open(notices);
  const logger=ctx.logger(name);
  const table=domain.table('sessions');
  const notificationTable=domain.table('notifications');
  const controlDomain = await ctx.storageDomain.open(defineDomain({name:'benchforge_production_control',version:1,tables:{
    closures: domainTable(z.object({sessionId:z.string(), run:z.string(), plan:z.string(), stage:z.string(),
      startedAt:z.number(), stoppedAt:z.number(), reason:z.string(), cleanup:z.string(),
      unclaimed:z.object({revision:z.number(), tasks:z.array(z.object({
        id:z.string(), step:z.string(), operation:z.string(),
      }))}).optional(),
      receipt:z.record(z.string(),z.unknown()).optional()})),
  }}));
  const control = createProductionControl({ctx, projection, closures:controlDomain.table('closures'),
    cancelSceneWork, timeoutMs: config.productionTimeoutMs, idleTimeoutMs: config.productionIdleTimeoutMs,
    onError:error=>logger.error(error)});

  const notificationWrites=new Map();
  // Cache only exported revisions. A new child event invalidates the entry,
  // and a Host restart replays the durable handoff and notification checks.
  const exportedRevisions = new Map();
  const handoffKey = row => 'preparation-handoff:'+JSON.stringify([row.batchKey,row.childId,row.revision]);
  function hasNotification(parent,key) {
    return notificationTable.get(parent.id)?.keys?.includes(key) ||
      projection.stateOf(parent.session).notices.includes(key) ||
      [...(parent.inbox?.nextTurn || []),...(parent.inbox?.nextStep || [])]
        .some(message=>message.source?.noticeKey===key || message.source?.noticeKeys?.includes(key));
  }
  // A committed session event is the delivery acknowledgement. Before commit,
  // the native inbox deduplicates queued notices and a reload can retry safely.
  ctx.on('session/event',(session,event)=>{
    exportedRevisions.delete(session.header.id);
    const keys=event.type==='user/message' && event.data.source?.noticeKeys;
    if (!Array.isArray(keys) || !keys.length) return;
    const id=session.header.id;
    const write=(notificationWrites.get(id) || Promise.resolve()).catch(()=>{}).then(async()=>{
      const prior=notificationTable.get(id)?.keys || [];
      await notificationTable.put(id,{sessionId:id,keys:[...new Set([...prior,...keys])]});
    });
    notificationWrites.set(id,write);
    void write.catch(error=>logger.error(error)).finally(()=>{
      if(notificationWrites.get(id)===write)notificationWrites.delete(id);
    });
  });
  const reviews=createStageReviewClient(ctx.subprocess,{...config,environment,/** Delegate subprocess reclamation exceptions from stage review to host logging. */ onCleanupError:error=>logger.error(error)});
  const reviewReader = createStageReviewReader({...config,
    getEnvironmentValue: name => launchEnvironmentOf(ctx).get(name)?.value,
  });
  const production=createProductionLifecycle({projection,table,agents:ctx.agents,
    readExecution:config.productionConfig ? async (agent, view, signal) => {
      const scope=await ctx.get('benchforgeAccess').scopeForHeader(agent.session.header);
      if (scope.session_id!==agent.id || scope.root_path!==agent.session.header.cwd ||
          agent.session.header.origin==='subagent')
        throw new ApiError('The execution belongs to the original production parent',403);
      const rows=await queryRunSnapshots({productionConfig:config.productionConfig,productionPython:config.python},
        {path:scope.root_path},{session_id:agent.id},[view.run],control.signal(agent.id,signal));
      return rows.values().next().value?.state;
    } : undefined,
    readReview: async (workspace, sessionId, reviewId, now, signal) => {
      const agent = ctx.agents.get(sessionId);
      if (!agent) return reviewReader.byId(workspace, sessionId, reviewId, now, signal);
      const scope = await ctx.get('benchforgeAccess').scopeForHeader(agent.session.header);
      return runWithAccessScope(scope, () => reviewReader.byId(scope.root_path, sessionId, reviewId, now, signal));
    },
    advanceReview:async (workspace,id,reviewId,now,signal)=>{
      if (dispatchPaused()) throw new ApiError('BenchForge production dispatch is paused', 409);
      const agent=ctx.agents.get(id);
      if(productionSession(agent?.session,agent))await syncResidentStageMode(agent.session,signal);
      if (dispatchPaused() || control.isClosedId(id)) throw new ApiError('Inactive production request', 409);
      return reviews.advance(workspace,id,reviewId,now,control.signal(id,signal));
    },createMessage:createUserMessage,/** Log exceptions during background production lifecycle, preserving host failure clues. */ onError:error=>logger.error(error),maxStopRecoveries:config.maxStopRecoveries,maxStopsWithoutProgress:config.maxStopsWithoutProgress,
    /** Coordinate ongoing collection continuation tasks for the session before resuming production. */
    reconcileCaptures:(agent,signal)=>ctx.get('benchforgeCapture')?.continuation.reconcile(agent,{signal}),
    reconcileRetained:agent=>ctx.get('benchforgeCapture')?.continuation.reconcileRetained?.(agent),
    hasPendingWait:agent=>ctx.get('benchforgeCapture')?.continuation.hasPendingWait?.(agent),
    waitingForCapture:agent=>ctx.get('benchforgeCapture')?.continuation.waitingForCapture(agent),
    waitingForPreparation,
    captureBudget:agent=>ctx.get('benchforgeCapture')?.continuation.currentBudget(agent),
    waitingForScenes:(agent,view)=>view.stage==='S2' && view.state==='needs_evidence' &&
      sceneWaiting.has(agent.id) && sceneWaiting.get(agent.id)===JSON.stringify([view.plan,view.run]),
    canDriveId: async (id, signal) => {
      if (dispatchPaused()) return false;
      if (autonomous(id)) await control.ensure(id, signal);
      return !dispatchPaused() && !control.isClosedId(id);
    },
    canDrive: agent => !dispatchPaused() && !control.isClosed(agent),
    onRecoveryQuiet: agent => refill(agent),
    canReassign: agent => autonomous(agent.id),
    onRecoveryExhausted: agent => {if (autonomous(agent.id)) void control.stop(agent, 'recovery_no_verified_progress');},
    onRecoveryUnclaimed: (agent,view) => {
      if (autonomous(agent.id)) void control.stop(agent, 'recovery_unclaimed', view.decision.recovery_work);
    },
    /** Restore the specified Agent via the official session controller, propagating parsing failures to the caller. */
    restoreAgent:async id=>{
      const result=await ctx.sessionController.resolveAgent(id);
      if(result.error)throw result.error;
      return result.agent;
    }});
  let serviceConfiguration;
  function serviceConfig() {
    serviceConfiguration ??= loadServiceConfig(config.productionConfig, {
      getEnvironmentValue: key => launchEnvironmentOf(ctx).get(key)?.value,
    }).catch(error => { serviceConfiguration = undefined; throw error; });
    return serviceConfiguration;
  }
  async function continuationEnvironment(identity) {
    if (!config.productionConfig) return {};
    const {operatorToken} = await serviceConfig();
    return {
      BENCHFORGE_ACCESS_TICKET: signAccessScope(identity, operatorToken),
      BENCHFORGE_ACCESS_KEY: operatorToken,
    };
  }

  const stageModeCache = new WeakMap();
  const stageModeWrites = new Map();
  function productionSession(session, agent) {
    return session?.header?.origin!=='subagent' && (session?.header?.agentPreset==='benchforge' ||
      agent?.ctx?.get?.('agentPresets')?.composedPreset(agent.ctx)==='benchforge');
  }
  function nativePreset(session) {
    return ctx.get('permissionPresets')?.current(session) ??
      ctx.get('sandboxPolicy')?.resolve({session}).mode;
  }
  const autonomous = autonomousSessions({
    manifest: config.autonomyManifest, version: config.autonomyVersion,
    workspaceRecord: id => ctx.get('benchforgeAccess')?.get(id),
  });
  async function guardLifetime(agent, signal) {
    if (!autonomous(agent?.id)) return;
    if (agent.session.header.origin === 'subagent') await control.ensure(agent.id, signal);
    else control.arm(agent);
  }
  async function synchronizeStageMode(header, preset, mode, signal) {
    const identity = await ctx.get('benchforgeAccess').scopeForHeader(header);
    if (identity.session_id !== header.id || identity.root_path !== header.cwd || header.origin === 'subagent')
      throw new ApiError('The stage release setting belongs to the current production conversation', 403);
    const previous = stageModeWrites.get(header.id) || Promise.resolve();
    const write = previous.catch(() => {}).then(async () => reviews.setContinuation(identity.root_path, header.id,
      {mode, automatic:automaticPreset(preset)}, signal, await continuationEnvironment(identity)));
    stageModeWrites.set(header.id, write);
    try {return await write;}
    finally {if(stageModeWrites.get(header.id)===write)stageModeWrites.delete(header.id);}
  }
  async function syncResidentStageMode(session, signal, mode) {
    const preset = nativePreset(session);
    if (!preset) return;
    const existing = stageModeCache.get(session);
    if (mode === undefined && existing?.preset === preset) return existing.promise;
    const record = {preset, promise:synchronizeStageMode(session.header,preset,mode,signal)};
    stageModeCache.set(session,record);
    try {return await record.promise;}
    catch(error) {
      if(stageModeCache.get(session)===record)stageModeCache.delete(session);
      throw error;
    }
  }
  async function stageRelease(workspace, id, mode, signal) {
    if (mode !== undefined && dispatchPaused()) throw new ApiError('BenchForge production dispatch is paused', 409);
    const session = ctx.agents.get(id)?.session;
    const observation = session ? null : await ctx.get('sessionQuery').observeSession(id,{signal});
    try {
      const header = session?.header || observation.header;
      if (header.id !== id || !header.cwd || (workspace && header.cwd !== workspace) || header.origin === 'subagent')
        throw new ApiError('Stage release workspace and conversation do not match',403);
      const identity = await ctx.get('benchforgeAccess').scopeForHeader(header);
      if (identity.session_id !== id || identity.root_path !== header.cwd)
        throw new ApiError('Stage release requires an active conversation binding',403);
      const preset = session ? nativePreset(session) : observation.projections?.values.permissions?.currentValue;
      if (mode === undefined) {
        const settings = await reviews.continuation(identity.root_path, id, signal, await continuationEnvironment(identity));
        return {mode:settings.mode, effective_mode:automaticPreset(preset) ? 'automatic' : settings.mode};
      }
      if (!preset)throw new ApiError('The conversation permission preset is unavailable',503);
      return session ? syncResidentStageMode(session, signal, mode) : synchronizeStageMode(header,preset,mode,signal);
    } finally {
      observation?.[Symbol.dispose]();
    }
  }
  const execution = createExecutionTuning({ctx});
  let sceneClient;
  function backendClient() {
    sceneClient ??= serviceConfig().then(createServiceClient).catch(error => {sceneClient = undefined; throw error;});
    return sceneClient;
  }
  async function cancelSceneWork(root, stoppedAt, signal) {
    if (!config.productionConfig) return {};
    const service = await backendClient();
    const scope = await ctx.get('benchforgeAccess').scopeForHeader(root.session.header);
    return runWithAccessScope(scope, () => service('/production/cancel-session', {before: stoppedAt / 1000}, signal));
  }

  async function acceptedSceneProgress(parent, planPath, signal) {
    if (!config.productionConfig) return [];
    const scope = await ctx.get('benchforgeAccess').scopeForHeader(parent.session.header);
    const service = await backendClient();
    const progress = await runWithAccessScope(scope, () => service('/production/scene-progress',
      {plan_path: planPath}, AbortSignal.any([signal, AbortSignal.timeout(5000)])));
    return progress;
  }

  const preparation = (workspacePath, batchSize) => createSynthesisSessions({
    ctx, workspacePath, batchSize: batchSize ?? Math.min(3, config.maxPreparationConcurrency),
    maxConcurrent: config.maxPreparationConcurrency,
    acceptedSceneProgress,
    sceneWorkerWaiting: (id, agent) => ctx.get('benchforgeCapture')?.continuation.pendingOwner(id) ||
      agent && ctx.get('benchforgeCapture')?.continuation.waitingForCapture(agent),
    sceneWorkerProgress: async (id, signal) => {
      const records = ctx.get('benchforgeCapture')?.continuation.records(id) || [];
      const sorted = records.slice().sort((a,b)=>a.submitted_at-b.submitted_at);
      const latest = sorted.at(-1);
      const agent = ctx.agents.get(id);
      let nativeProgress = agent && outputProjection.stateOf(agent.session);
      if (!agent && ctx.get('sessionQuery')?.observeSession) {
        try {
          const saved = await ctx.get('sessionQuery').observeSession(id,{signal,projectionMode:'none'});
          try {
            nativeProgress = saved.events.reduce(outputLimitProjection.apply,outputLimitProjection.init());
          } finally {saved[Symbol.dispose]();}
        } catch (error) {
          if (signal?.aborted || !['SESSION_QUERY_SESSION_NOT_FOUND','session/not-found'].includes(error.code)) throw error;
        }
      }
      const task = latest?.observation?.tasks?.[0];
      const budget = task?.capture_budget;
      const exhausted = latest?.observation?.state==='FAILED_FINAL' && budget?.remaining===0;
      const blocked = latest?.state==='blocked' || (latest?.delivery_failures >= 4 && !ctx.get('benchforgeCapture')?.continuation.pendingOwner(id));
      const failureCode = task?.failure?.code || task?.failure?.stage;
      return {key:JSON.stringify([nativeProgress?.receiptProgressSeq || 0,sorted.map(row=>[
          row.run_id,row.generation,row.observation?.state,row.observation?.tasks?.[0]?.revision,
          row.observation?.tasks?.[0]?.progress])]),
        failureKey:JSON.stringify([failureCode || '',latest?.blocker?.code || '']),
        exhausted,blocked,reason:latest?.blocker?.reason || latest?.delivery_error || (exhausted?'Formal collection budget exhausted:'+latest.run_id:''),
        native:latest ? {run_id:latest.run_id,state:latest.observation?.state || latest.state,
          task_id:task?.task_id || task?.id,revision:task?.revision,progress:task?.progress} : null};
    },
    resumeSceneWorker: async (parent, task, planPath, signal) => {
      if (dispatchPaused() || signal?.aborted || control.isClosedId(task.childId) || control.isClosed(parent)) return false;
      const access = ctx.get('benchforgeAccess');
      const assignment = access.get(task.childId).sceneAssignment;
      if (assignment?.parent_session_id !== parent.id || assignment.plan_path !== planPath ||
          assignment.design_id !== task.key) return false;
      const agent = ctx.agents.get(task.childId);
      if (ctx.get('benchforgeCapture')?.continuation.pendingOwner(task.childId) ||
          agent && (agent.status === 'running' || agent.inbox?.nextTurn?.length ||
          agent.inbox?.nextStep?.length || ctx.get('benchforgeCapture')?.continuation.waitingForCapture(agent))) return false;
      // A native child must resume under the same subagent tree and session ID.
      const input = access.get(task.childId).grants.findLast(grant=>grant.source===planPath);
      await ctx.get('subagents').sendMessage(parent, task.childId, [{type: 'text', text: [
        'Continue the original scenario authorized by the host. Complete remaining steps using saved projects, native jobs, and receipts.',
        'Use English names and descriptions for newly authored scenes. Check the accepted inventory before requesting additional captures.',
        'Use own tools to complete publishing, pre-checks, formal collection, revision, and benchforge_scene_acceptance; save the formal scene library receipt.',
        'If collection already exists, first check the original job status and receipt. The phase plan follows the host-authorized version.',
        input && 'Plan snapshot of this authorized version: '+input.path+'.',
        'Call benchforge_layout directly when no layout receipt exists, omitting the plan path and scene ID; code execution uses workspace_id=scene-preview.',
      ].filter(Boolean).join(' ')}], {signal});
      return true;
    },
    sceneBatchActive: (parentId, plan) => {
      const parent = ctx.agents.get(parentId);
      if (!parent || dispatchPaused() || control.isClosed(parent)) return false;
      const state = projection.stateOf(parent.session).view;
      return canDispatch(parent, state) && sameWorkspacePath(state.workspace, plan, state.plan);
    },
  });
  const preparationLifetime = new AbortController();
  const refillTimers = new Map();
  const refillChecks = new Map();
  const settledByParent = new Map();
  const checkedSceneRuns = new Map();
  const sceneWaiting = new Map();
  const preparationWaiting = new Map();
  function waitingForPreparation(parent, view) {
    if (!['S2','S3','S4','S5'].includes(view.stage) ||
        !['needs_evidence','running','interrupted'].includes(view.state) && !actionableRecovery(view)) return false;
    if (preparationWaiting.get(parent.id) === JSON.stringify([view.plan, view.run])) return true;
    const recovery = actionableRecovery(view);
    return ctx.agents.list().some(child => {
      if (child.session?.header?.parentSession !== parent.id || child.session.header.origin !== 'subagent') return false;
      if (child.inbox?.nextTurn?.length || child.inbox?.nextStep?.length) return true;
      if (child.status !== 'running') return false;
      if (!recovery || ctx.get('benchforgeCapture')?.continuation.pendingOwner?.(child.id)) return true;
      return !waitingOnlyForMessages(child, projection.stateOf(child.session));
    });
  }
  const canDispatch = (agent, state) => state.active && state.stage === 'S2' && state.plan &&
    !['paused', 'interrupted', 'completed', 'needs_input', 'needs_plan_revision', 'waiting', 'waiting_user'].includes(state.state) &&
    permitsProductionRecovery(table.get(agent.id),state);
  const canDispatchCollection = (agent, state) => state.active && ['S3','S4'].includes(state.stage) &&
    state.state === 'needs_evidence' && state.plan && state.run &&
    permitsProductionRecovery(table.get(agent.id), state);
  function refill(parent, delay = 0, childId) {
    if (dispatchPaused() || !parent || parent.session?.header?.origin === 'subagent' ||
        control.isClosed(parent) || preparationLifetime.signal.aborted) return;
    if (childId) {
      const children = settledByParent.get(parent.id) || new Set();
      children.add(childId);
      settledByParent.set(parent.id, children);
    }
    if (refillTimers.has(parent.id) || refillChecks.has(parent.id)) return;
    const timer = setTimeout(() => {
      refillTimers.delete(parent.id);
      if (dispatchPaused() || control.isClosed(parent)) return;
      const state = projection.stateOf(parent.session).view;
      const saved = table.get(parent.id);
      if (!state.active || ['paused', 'interrupted', 'completed', 'waiting', 'waiting_user'].includes(state.state) ||
          state.state === 'needs_input' && !actionableRecovery(state) ||
          ['paused', 'needs_input', 'waiting_user'].includes(saved?.review?.state)) return;
      const children = settledByParent.get(parent.id);
      settledByParent.delete(parent.id);
      let queued = false;
      const scenes = canDispatch(parent, state) ? state : undefined;
      const collection = canDispatchCollection(parent, state) ? state : undefined;
      const runKey = scenes && JSON.stringify([scenes.plan, scenes.run]);
      const delivered = (childId, batchKey) => {
        const row = exportedRevisions.get(childId);
        return row?.batchKey === batchKey && hasNotification(parent, handoffKey(row));
      };
      const check = preparation(parent.session.header.cwd).refill(
        parent.id, control.signal(parent.id, preparationLifetime.signal), children, scenes, collection, delivered)
        .then(({pending, preparationPending, handoffs, automatic}) => {
          if (dispatchPaused() || preparationLifetime.signal.aborted || control.isClosed(parent)) return;
          queued = pending;
          if (preparationPending) preparationWaiting.set(parent.id, JSON.stringify([state.plan, state.run]));
          else preparationWaiting.delete(parent.id);
          const current = projection.stateOf(parent.session);
          if (handoffs.length && current.view.plan===state.plan && current.view.run===state.run &&
              ['S2','S3','S4'].includes(current.view.stage) &&
              ['running','needs_evidence'].includes(current.view.state) &&
              ['running','idle'].includes(parent.status)) {
            const relevant = handoffs.filter(row=>(!row.planPath ||
              sameWorkspacePath(state.workspace,row.planPath,state.plan)) && (!row.collection ||
              sameWorkspacePath(state.workspace,row.collection.run,state.run)));
            for (const row of relevant) {
              if (row.revision && !row.partial) exportedRevisions.set(row.childId, row);
              if (exportedRevisions.size > 2048) exportedRevisions.delete(exportedRevisions.keys().next().value);
            }
            const fresh=relevant.filter(row=>!hasNotification(parent,handoffKey(row)));
            const keys=fresh.map(handoffKey).sort();
            const noticeKey='preparation-handoffs:'+JSON.stringify(keys);
            if (keys.length) {
              const paths=[...new Set(fresh.map(row=>(row.collection?.template_id ? row.collection.template_id+' ' : '')+
                row.directory+(row.partial?' (partial draft)':'')))].join(', ');
              const next = fresh.some(row=>row.collection)
                ? '. Group ready JSONL paths from the manifests by missing S3 step. Submit arrays in bindings.evidence_by_step together to merge with prior observations and verify each source.'
                : '. Verify existing handover checklists; incrementally merge along the original plan and original operations.';
              const message = createUserMessage({
                source:{kind:'benchforge/production-continue',noticeKey,noticeKeys:keys,preparationReady:true},
                content:[{type:'text',text:'Drafts returned: '+paths+next}],
              });
              if (parent.status==='running') parent.steer(message);
              else parent.followup(message);
            }
          }
          const endedSceneWait = sceneWaiting.get(parent.id);
          if (runKey && automatic && pending && !automatic.complete) sceneWaiting.set(parent.id, runKey);
          else sceneWaiting.delete(parent.id);
          // A worker can exit without returning a draft. The async refill can
          // clear preparationWaiting after the parent's idle event has passed.
          if (!pending && !preparationPending && current.view.plan === state.plan && current.view.run === state.run &&
              actionableRecovery(current.view)) production.resumeRecovery(parent);
          if (!runKey || current.view.plan !== state.plan || current.view.run !== state.run ||
              !canDispatch(parent, current.view)) return;
          const previous = checkedSceneRuns.get(parent.id);
          if (automatic && previous?.batchKey !== automatic.batchKey && parent.status === 'running') {
            parent.steer(createUserMessage({source: {kind: 'benchforge/s2-dispatch', batchKey: automatic.batchKey},
              content: [{type: 'text', text: `BenchForge has queued ${automatic.tasks} scenes according to the original S1 plan, with one sub-agent per scene. Dispatched scenes are independently constructed, formally collected, accepted, and registered by their respective sub-agents. The host automatically fills gaps, and the original run summary provides the formal receipt. Current in-flight jobs are retained.`}]}));
          }
          if (automatic && ['running', 'idle'].includes(parent.status)) {
            const receiptKey=row=>'s2-receipt:'+JSON.stringify([automatic.batchKey,row.task_id,row.revision,row.scene_version_id]);
            const blockedKey=row=>'s2-blocked:'+JSON.stringify([automatic.batchKey,row.design_id,row.reason]);
            const completeKey='s2-complete:'+automatic.batchKey;
            const fresh=automatic.receipts.filter(row=>!hasNotification(parent,receiptKey(row)));
            const blocked=(automatic.blocked || []).filter(row=>!hasNotification(parent,blockedKey(row)));
            const complete=automatic.complete && !hasNotification(parent,completeKey);
            if (fresh.length || blocked.length || complete) {
              const keys=[...fresh.map(receiptKey),...blocked.map(blockedKey),...(complete?[completeKey]:[])];
              const references = fresh.map(row => row.task_id + ' / revision ' + row.revision).join(', ');
              const message = createUserMessage({source: {kind: 'benchforge/s2-receipts', batchKey: automatic.batchKey,
                noticeKey:'s2-notices:'+JSON.stringify(keys),noticeKeys:keys,
                sceneProgress:{plan:state.plan,run:state.run,accepted:automatic.accepted,total:automatic.tasks}},
                content: [{type: 'text', text: [
                  references && 'Official scene receipt for new batch additions: ' + references + '.',
                  blocked.length && 'The following scenes are blocked: '+blocked.map(row=>row.design_id+' ('+row.reason+')').join(', ')+'. First aggregate available receipts, retaining these missing items.',
                  automatic.complete
                    ? 'Official receipts for newly created scenarios in this batch are complete; aggregate along the original plan and runner and continue.'
                    : 'Call benchforge_pipeline_run with the original plan and run to aggregate existing receipts; incomplete scenarios are scheduled by the host.',
                ].filter(Boolean).join(' ')}]});
              if (parent.status === 'running') parent.steer(message);
              else parent.followup(message);
            }
          }
          checkedSceneRuns.set(parent.id, {runKey, batchKey: automatic?.batchKey});
          if (endedSceneWait === runKey && !pending && !preparationPending)
            production.resumeRecovery(parent, {endedSceneWait});
        })
        .catch(error => {
          if (preparationLifetime.signal.aborted || control.isClosed(parent)) return;
          logger.error(error);
          if (children?.size) {
            const pending = settledByParent.get(parent.id) || new Set();
            for (const child of children) pending.add(child);
            settledByParent.set(parent.id, pending);
          }
          queued = Boolean(scenes);
        })
        .finally(() => {
          refillChecks.delete(parent.id);
          if (queued || settledByParent.has(parent.id)) refill(parent, 5000);
        });
      refillChecks.set(parent.id, check);
    }, delay);
    refillTimers.set(parent.id, timer);
  }
  ctx.effect(/** Register host cleanup: concurrently terminate production and review services, aggregate exceptions, and ensure storage domain closure. */ () => async () => {
    preparationLifetime.abort();
    for (const timer of refillTimers.values()) clearTimeout(timer);
    refillTimers.clear();
    try {
      const results=await Promise.allSettled([control.dispose(),production.dispose(),reviews.dispose(),
        ...refillChecks.values(),...notificationWrites.values()]);
      const errors=results.filter(result=>result.status==='rejected').map(result=>result.reason);
      if(errors.length)throw new AggregateError(errors,'BenchForge session operations did not fully release their processes');
    }
    finally {await Promise.all([controlDomain.close(),domain.close()]);execution.dispose();}
  }, name);
  ctx.on('tools/pre-execute',async (exec,next)=>{
    if (!dispatchPaused()) await guardLifetime(exec.agent, exec.signal);
    if (exec.agent && control.isClosed(exec.agent)) return {
      kind: 'deny', reason: 'This BenchForge production request has stopped.',
      info: {name: 'BenchForgeProductionClosed', code: 'BENCHFORGE_PRODUCTION_CLOSED'},
    };
    if (pausedAgent(exec.agent)) return {
      kind: 'deny',
      reason: 'BenchForge production dispatch is paused by the operator.',
      info: {name: 'BenchForgeDispatchPaused', code: 'BENCHFORGE_DISPATCH_PAUSED'},
    };
    if (exec.agent && (stageTools.has(exec.name) || ['subagent','subagent_fork'].includes(exec.name))) {
      const view = projection.stateOf(exec.agent.session).view;
      if (view.state === 'completed' && view.decision?.release_status === 'released' && view.run)
        return {kind:'deny', reason:'This run is signed. Present the released artifacts and finish this turn.',
          info:{name:'BenchForgeReleased', code:'BENCHFORGE_RELEASED'}};
    }
    if (exec.name === 'benchforge_pipeline_run' && exec.arguments?.bindings &&
        productionSession(exec.agent?.session,exec.agent)) {
      const reason = recoveryCorrection(exec.arguments, projection.stateOf(exec.agent.session).view);
      if (reason) return {kind:'deny', reason, info:{name:'BenchForgeInputError', code:'INVALID_RECOVERY_INPUT'}};
    }
    return autonomousToolDecision(exec,next,id => autonomous(id) || productionSession(exec.agent?.session,exec.agent),session=>({
      preset:nativePreset(session),sandbox:ctx.get('sandboxPolicy')?.resolve({session}).mode,
    }));
  },{prepend:true});
  ctx.on('tools/execute',async (exec,next)=>{
    const session=exec.agent?.session;
    if (isQuestionTool(exec.name) && (autonomous(exec.agent?.id) || productionSession(session,exec.agent)))
      return deferRecoveryQuestion(projection.stateOf(session).view);
    if (stageTools.has(exec.name) && productionSession(session,exec.agent))
      await syncResidentStageMode(session,exec.signal);
    return next();
  },{prepend:true});
  ctx.on('session/event',(session,event)=>{
    if (dispatchPaused() || !['permission/preset','sandbox/mode','approval/policy'].includes(event.type) ||
        !productionSession(session,ctx.agents.get(session.header.id)) ||
        !projection.stateOf(session).view.active)return;
    queueMicrotask(async()=>{
      try {
        if (dispatchPaused() || control.isClosedId(session.header.id)) return;
        const previous=stageModeCache.get(session);
        if (previous?.preset===nativePreset(session))return;
        if (await syncResidentStageMode(session,preparationLifetime.signal))
          await production.refresh(session.header.id);
      } catch(error) {if(!preparationLifetime.signal.aborted)logger.error(error);}
    });
  });
  const checkpoint = productionHistory({ctx, projection, logger, createMessage: createUserMessage});
  const reviewBudgets = new WeakMap();
  ctx.on('agent/pre-step',async (payload,next)=>{
    if (!dispatchPaused()) await guardLifetime(payload.agent, payload.signal);
    if (pausedAgent(payload.agent)) return {kind: 'reject'};
    if (control.isClosed(payload.agent)) {
      if (payload.agent.session.header.origin === 'subagent') return {kind:'reject'};
      const decision = await next();
      if (decision.kind !== 'enter') return decision;
      const messages = decision.messages.filter(isProductionRequest);
      return messages.length ? {...decision, messages} : {kind:'reject'};
    }
    const admission=await production.preStep(payload,next);
    if (preparationLifetime.signal.aborted) return admission;
    let decision=await checkpoint(payload, admission);
    // Compaction may retain this middleware while its host generation unloads.
    if (preparationLifetime.signal.aborted) return decision;
    const {agent}=payload;
    if (decision.kind === 'enter') {
      const child = agent.session.header.origin === 'subagent';
      const view = child ? null : projection.stateOf(agent.session).view;
      if (view?.active || (child && agent.session.header.agentPreset === 'benchforge'))
        decision = projectNotices(agent.session, decision, view, createUserMessage);
    }
    if (decision.kind==='enter' && agent.session?.header?.origin==='subagent') {
      const session = agent.session;
      if (!reviewBudgets.has(session)) {
        try {
          reviewBudgets.set(session, await staticReview(ctx.get('benchforgeAccess'), session.header));
        } catch (error) {
          logger.warn({sessionId: agent.id, reason: error.message});
          return decision;
        }
      }
      const budget = reviewBudgets.get(session);
      if (!budget) return decision;
      const action = reviewEffort(session, budget);
      if (action === 'exhausted') {
        logger.warn({sessionId: agent.id, reason:'static_review_budget_exhausted', turns:budget.turns});
        return {kind:'reject'};
      }
      if (action) {
        const message = createUserMessage({source:{kind:'benchforge/review-effort', form:'notice', action},
          content:[{type:'text', text:reviewGuidance(action)}]});
        return {...decision, messages:[...decision.messages, message]};
      }
    }
    if (decision.kind==='enter' && agent.session?.header?.origin!=='subagent') {
      const state=projection.stateOf(agent.session).view;
      if (canDispatch(agent,state) && checkedSceneRuns.get(agent.id)?.runKey!==JSON.stringify([state.plan,state.run]))
        refill(agent);
    }
    return decision;
  },{prepend:true});
  ctx.on('session/event',(session,event)=>{
    const agent = ctx.agents.get(session.header.id);
    if (!agent || historicalReplacement(event)) return;
    if (session.header.origin==='subagent') {
      if (event.type==='tool/call' && event.data.name==='wait_agent' && !dispatchPaused()) {
        const parent = ctx.agents.get(session.header.parentSession);
        if (parent?.status==='idle' && actionableRecovery(projection.stateOf(parent.session).view)) recoverTurn(parent);
      }
      return;
    }
    if (event.type==='turn/end' && event.data.reason?.kind==='aborted' &&
        event.data.reason.reason?.kind==='user' && (autonomous(agent.id) || productionSession(session,agent))) {
      void control.stop(agent, 'user_cancelled');
      return;
    }
    if (dispatchPaused()) return;
    if (event.type==='turn/end' || event.type==='tool/result' || event.type==='tool/ptc-dispatch') {
      const view = projection.stateOf(session).view;
      if (event.type==='turn/end' || view.lastTool==='benchforge_pipeline_run' ||
          view.lastTool==='benchforge_pipeline_status')
        void production.trackReceipt(agent).catch(error=>{if(!preparationLifetime.signal.aborted)logger.error(error);});
    }
    if (autonomous(agent.id) && ['user/message','tool/result','tool/ptc-dispatch'].includes(event.type))
      control.arm(agent);
    if (!['tool/result','tool/ptc-dispatch'].includes(event.type) || control.isClosed(agent)) return;
    const view = projection.stateOf(session).view;
    if (canDispatch(agent,view) && checkedSceneRuns.get(agent.id)?.runKey!==JSON.stringify([view.plan,view.run]))
      refill(agent);
    else if (canDispatchCollection(agent,view) && view.lastTool==='benchforge_pipeline_run') refill(agent);
  });
  ctx.on('agent/disposed',({agent})=>control.forget(agent));
  ctx.on('agent/turn-stopping',payload=>{
    if (!dispatchPaused()) return production.stopping(payload);
  });
  ctx.on('agent/status',({agent,status})=>{
    if (['idle', 'inactive', 'completed', 'terminated'].includes(status)) {
      const parentId = agent.session?.header?.parentSession;
      refill(parentId ? ctx.agents.get(parentId) : agent, 0, parentId ? agent.id : undefined);
    }
    if(status==='idle') recoverTurn(agent);
  });
  function recoverTurn(agent) {
    queueMicrotask(()=>{
      if (dispatchPaused() || preparationLifetime.signal.aborted || control.isClosed(agent)) return;
      try {
        outputRecovery.recover(agent);
        production.resumeRecovery(agent);
      }
      catch(error) {logger.error(error);}
    });
  }
  ctx.on('agent/created',async ({agent})=>{
    if (dispatchPaused()) return;
    await guardLifetime(agent, preparationLifetime.signal);
    if (dispatchPaused() || control.isClosed(agent)) return;
    await production.resume(agent);
    refill(agent);
    if (agent.status === 'idle') recoverTurn(agent);
  });
  ctx.on('ready',()=>{if (!dispatchPaused()) production.start();});
  for(const agent of ctx.agents.list()) {
    if (dispatchPaused()) break;
    await guardLifetime(agent, preparationLifetime.signal);
    if (control.isClosed(agent)) continue;
    await production.resume(agent);
    refill(agent);
    if (agent.status === 'idle') recoverTurn(agent);
  }
  const qualityTarget = session => {
    if (dispatchPaused() || !session?.header || session.header.origin === 'subagent' || control.isClosedId(session.header.id)) return null;
    const view = projection.stateOf(session).view;
    const record = table.get(session.header.id);
    if (view.state === 'interrupted' && record?.suspended) return null;
    return qualityRunTarget(view, record?.review);
  };
  ctx.provide('benchforgeSessions', {
    revision: config.revision,
    contextMetrics: checkpoint.metrics,
    focusTools: checkpoint.focusTools,
    activePreparationPlan(session) {
      if (!session?.header || session.header.origin === 'subagent') return;
      const view = projection.stateOf(session).view;
      if (view.active && view.run && view.state !== 'completed') return view.plan;
    },
    dispatchPaused,
    productionClosure: control.receipt,
    productionClosed: control.isClosedId,
    execution,
    production,
    stageRelease,
    localReview: id => table.get(id)?.review,
    qualityTarget,
    /** Provide only unconsumed real user production instructions to the current parent session's planning tool. */
    productionRequestSeq: session => session && session.header?.origin !== 'subagent'
      ? projection.stateOf(session).requestSeq ?? -1 : -1,
    productionRequestAction: session => session && session.header?.origin !== 'subagent'
      ? projection.stateOf(session).requestAction || '' : '',
    productionRequestSettings: session => session && session.header?.origin !== 'subagent'
      ? projection.stateOf(session).requestSettings : undefined,
    /** Create a preparation-phase sub-session control interface based on the specified workspace and batch size. */
    preparation,
  });
}
