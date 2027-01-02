import {historic} from './legacy_input.mjs';

import {projectToolResult} from './result_projection.mjs';
import {visible, parse, patch} from './projection_helpers.mjs';
import {z} from 'zod';
import {historicalReplacement, sameWorkspacePath} from './receipts.mjs';
import {sourceReplays} from './recovery_input.mjs';
import {canonicalToolName} from '../tools/invocation/identifiers.mjs';
import {isProductionRequest, isNewProductionRequest, isAppendProductionRequest, productionRequestSettings} from './request.mjs';
import {ReviewSnapshot, reviewChanges} from './review_snapshot.mjs';
import {ProgressState,workProgress} from './work_progress.mjs';

export const PRODUCTION_PROJECTION = 'benchforgeProduction';
export const ProductionView = z.object({
  revision:z.number(), active:z.boolean(), running:z.boolean(), turn:z.number(), workflowTurn:z.number(),
  startedAt:z.number(), lastTextAt:z.number(), lastTextSeq:z.number(), lastEventAt:z.number(),
  lastTool:z.string(), tools:z.number(), shells:z.number(), models:z.array(z.string()),
  workspace:z.string(), plan:z.string(), run:z.string(), state:z.string(), stage:z.string(),
  sceneProgress:z.object({accepted:z.number().int().nonnegative(),total:z.number().int().nonnegative()}).optional(),
  repairProgress:z.string().optional(), trajectoryProgress:z.number().optional(),
  planCorrection:z.object({seq:z.number(),issue:z.string(),source:z.string().optional()}).optional(),
  evidenceWork:z.object({
    target_items:z.number().int().positive(), allow_new_scenes:z.boolean(),
    selection_version:z.number().nullable().optional(),
    tasks:z.array(z.record(z.string(),z.unknown())),
    actions:z.array(z.object({tool:z.string(),operation:z.string(),arguments:z.record(z.string(),z.unknown())})),
  }).optional(),
  productionStartedAt:z.number().optional(),
  awaitingFirstDecision:z.boolean().optional(),
  releasedAt:z.number().optional(),
  productionProgress:z.object({at:z.number(), counts:z.array(z.number())}).optional(),
  decision:z.object({state_rev:z.number(),contract_rev:z.number().int().optional(),next_action:z.string().nullable(),due_at:z.string().nullable(),
    certified_coverage:z.number().optional(),validated_coverage:z.number().optional(),packaged:z.number().optional(),
    measurement_feasibility:z.record(z.string(),z.number()).optional(),retained_items:z.number().optional(),
    certified:z.number(),authored:z.number(),delivered:z.number(),target:z.number(),
    issues:z.record(z.string(),z.unknown()),quantity_status:z.string(),
    release_status:z.enum(['pending','released']).optional(),remaining:z.record(z.string(),z.number()).optional(),
    recovery_tasks:z.array(z.object({id:z.string(),step:z.string(),target_step:z.string(),operation:z.string(),
      sources:z.object({item_quality:z.string().optional()}).optional()})).optional(),
    in_flight:z.array(z.string()).optional(),ready:z.array(z.string()).optional(),spent_attempts:z.number().optional(),
    recovery_work:z.object({revision:z.number().int().positive(),progress:z.array(z.number()),
      tasks:z.array(z.object({id:z.string(),task_id:z.string().optional(),operation:z.string(),step:z.string(),target_step:z.string(),
        route_id:z.string().optional(),valid_from:z.number().int().optional(),
        repair_stalled:z.object({without_gain:z.number().int().nonnegative().optional(),
          repeated:z.number().int().nonnegative().optional(),reroute_available:z.boolean().optional()}).optional(),
        scope:z.record(z.string(),z.unknown()),checks:z.array(z.string()),
        corrections:z.array(z.object({check:z.string(),reason:z.string(),fix:z.string().optional()}).passthrough()).optional(),
        completion:z.object({tool:z.string(),binding:z.string(),step:z.string()}).passthrough()}))
    }).optional()}).optional(),
  serviceBlock:z.object({tool:z.string(),reason:z.string()}).nullable().optional(),
  error:z.string(), review:ReviewSnapshot.nullable(), completed:z.number(), total:z.number(), delivered:z.boolean(),
  pendingCaptures:z.array(z.object({run:z.string(),name:z.string()})), stopReason:z.string(),
  capture_budget:z.record(z.string(),z.unknown()).nullable().optional(),
});
const State = z.object({...ProgressState.shape,subagent:z.boolean().optional(),view:ProductionView, planReview:ReviewSnapshot.nullable(), errorTool:z.string(), errorCallSeq:z.number(), notices:z.array(z.string()), interruption:z.string(), interruptionSeq:z.number(),
  management:z.object({start:z.number(), edits:z.number()}).optional(),
  progressNotice:z.object({fingerprint:z.string(),textSeq:z.number(),at:z.number()}).nullable(),
  retainedProgress:z.record(z.string(),z.string()),
  trajectoryCheckpoints:z.record(z.string(), z.object({samples:z.number(),episodes:z.number()})),
  captureRun:z.string().optional(), requestSeq:z.number().int().optional(), requestAction:z.enum(['new','append']).optional(), roundStartSeq:z.number().int().optional(),
  requestSettings:z.object({execution_mode:z.enum(['production','exploration']),
    quantity_contract:z.enum(['exact','minimum','best_effort']), target_items:z.number().int().positive().optional()}).optional(),
  completedSeq:z.number().int().optional(),
  planAttempts:z.number().int().nonnegative().optional(),
  recoveryRounds:z.object({key:z.string(),submitted:z.boolean(),count:z.number(),
    sequence:z.number().optional(),
    claims:z.record(z.string(),z.object({issued:z.number(),round:z.number(),at:z.number(),
      offered:z.array(z.string()).optional()})).optional(),
    attempts:z.record(z.string(),z.number()).optional(),seen:z.array(z.string()).optional()}).optional(),
  lastResponse:z.object({seq:z.number(),visible:z.boolean()}),
  calls:z.record(z.string(), z.object({name:z.string(), workspace:z.string(), plan:z.string(), scene:z.string(), seq:z.number(), recovery:z.object({key:z.string(),ids:z.array(z.string())}).optional()}))});
const modelTools = new Set(['benchforge_diffusion','benchforge_scene_sam3','benchforge_depth','benchforge_trellis','benchforge_isaac_sim']);
const managementEdits = new Set(['timeline_tasks', 'timeline_tree', 'todo_write', 'update_goal']);
const managementReads = new Set(['timeline_read', 'timeline_pull', 'get_goal']);

// Count paired administrative edits by effect. Rotating titles, notes and task
// IDs still produces the same effect. A real tool attempt ends the streak.
function managementStreak(state, call, event) {
  if (!call || !state.view.active || state.subagent) return state;
  const name = event.data.meta?.benchforgeInvocation?.resolved?.name || call.name;
  if (managementReads.has(name)) return state;
  const previous = state.management;
  if (!managementEdits.has(name)) return previous ? {...state, management:undefined} : state;
  return {...state, management:{start:previous?.start ?? event.seq, edits:(previous?.edits ?? 0) + 1}};
}
// Backend revisions track freshness. The retry window advances on verified
// coverage or a new trajectory checkpoint, even when the task list is stable.
export function recoveryKey(agentId, view, work) {
  if (work.tasks?.length && work.tasks.every(task => task.route_id)) {
    // The envelope owns transport leases. Individual, backend-issued routes
    // own attempts, including across progress in unrelated shards.
    return JSON.stringify(['benchforge/recovery',agentId,view.run,view.decision.contract_rev ?? null]);
  }
  const progress = view.productionProgress?.counts ?? [...work.progress, view.decision.authored];
  return JSON.stringify(['benchforge/recovery', agentId, view.run, view.decision.contract_rev ?? null,
    progress, view.trajectoryProgress || 0]);
}

// Keep parallel shards and genuinely different repairs independent. File names,
// diagnostics, candidate IDs and preview arguments can rotate on every failure.
export function recoveryAttemptKey(task) {
  if (task.route_id) return task.route_id;
  const {step, target_step, operation, completion, scope} = task;
  const checks = task.checks?.length ? task.checks : (task.corrections || []).map(row => row.check);
  const codes = [...new Set(checks.filter(check => /^[a-zA-Z][\w.-]*$/.test(check)))].sort();
  const templates = Object.keys(scope?.missing || {}).sort();
  const controls = Object.entries(scope?.required_controls || {})
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([item, roles]) => [item, [...new Set(roles)].sort()]);
  const replay = completion.automatic_bindings?.replay_deficient_step?.question_evidence;
  return JSON.stringify([step, target_step, operation, templates, codes, completion.tool, completion.binding,
    scope?.measurement_slots, scope?.items?.slice().sort(), scope?.groups?.slice().sort(),
    scope?.evidence_rows?.slice().sort(), operation === 'collect_evidence' ? null : scope?.rows,
    completion.dispatch_batch?.feature_id, completion.preflight?.action, replay?.startsWith('auto:') ? replay : null,
    ...(controls.length ? [controls] : [])]);
}

// Carry a small binding identity across the call/result boundary. Failed
// transport, status reads and replay for a different shard cost no repair round.
function submission(state, name, raw) {
  const {view, recoveryRounds:rounds} = state;
  const work = view.decision?.recovery_work;
  if (!rounds || !work || name !== 'benchforge_pipeline_run') return;
  const args = typeof raw === 'string' ? parse(raw) : raw;
  if (!args?.bindings || args.preflight_only || args.validate_only ||
      (args.run && !sameWorkspacePath(view.workspace, args.run, view.run)) ||
      (args.plan && !sameWorkspacePath(view.workspace, args.plan, view.plan))) return;
  const agentId = parse(rounds.key)?.[1];
  if (rounds.key !== recoveryKey(agentId, view, work)) return;
  const recovery = args.bindings.recovery;
  const references = Array.isArray(recovery) ? recovery : [recovery];
  const replays = Array.isArray(args.bindings.replay_deficient_steps)
    ? args.bindings.replay_deficient_steps : [args.bindings.replay_deficient_step];
  const ids = work.tasks.filter(({completion,scope,task_id,valid_from}) => {
    const {binding,step} = completion;
    if (completion.tool !== name) return false;
    if (task_id && references.some(ref => ref?.task_id === task_id && Number.isSafeInteger(ref.state_rev) &&
        ref.state_rev >= (valid_from ?? view.decision.state_rev) && ref.state_rev <= view.decision.state_rev))
      return true;
    if (sourceReplays(completion).some(route => replays.some(row => row?.step === route.step &&
        route.requires.every(field => typeof row[field] === 'string' && row[field])))) return true;
    const value = args.bindings[binding];
    if (binding === 'replay_deficient_step') return replays.some(row => row?.step === step);
    if (!value || typeof value !== 'object') return false;
    if (binding === 'question_quality_controls' && scope.items?.length)
      return scope.items.some(item => Object.hasOwn(value,item));
    return Object.hasOwn(value,step) && Boolean(value[step]);
  }).map(recoveryAttemptKey);
  if (ids.length) return {key:rounds.key, ids};
}

function settleSubmission(state, match, message) {
  const rounds = state.recoveryRounds;
  if (!match || rounds?.key !== match.key || message?.isError) return state;
  const work = state.view.decision?.recovery_work;
  if (!work?.tasks.length || state.view.decision.in_flight?.length ||
      recoveryKey(parse(match.key)[1], state.view, work) !== match.key) return state;
  const attempts = {...rounds.attempts};
  const seen = new Set(rounds.seen);
  for (const id of match.ids) {
    if (seen.has(id)) continue;
    seen.add(id);
    attempts[id] = (attempts[id] || 0) + 1;
  }
  const count = Math.min(...work.tasks.map(task => attempts[recoveryAttemptKey(task)] || 0));
  const claims = {...rounds.claims};
  for (const id of match.ids) delete claims[id];
  return {...state, recoveryRounds:{...rounds, submitted:true, count, attempts, seen:[...seen], claims}};
}

export const productionProjection = {
  key:PRODUCTION_PROJECTION, stateVersion:41, stateSchema:State,
  /** Initialize an empty production state from the session header, setting up tool tracking, notification, and stage progress fields. */
  init:header => ({subagent:header.origin==='subagent',calls:{},planReview:null,progressNotice:null,errorTool:'',errorCallSeq:0,retainedProgress:{},trajectoryCheckpoints:{},notices:[],interruption:'',interruptionSeq:0,lastResponse:{seq:-1,visible:false},view:{revision:0,active:false,running:false,turn:0,workflowTurn:0,startedAt:0,lastTextAt:0,lastTextSeq:-1,
    lastEventAt:0,lastTool:'',tools:0,shells:0,models:[],workspace:header.cwd || '',plan:'',run:'',state:'idle',stage:'',
    error:'',pendingCaptures:[],stopReason:'',review:null,completed:0,total:0,delivered:false}}),
  /** Reduce native turns, tool, and notification events to production state; batch tool dispatch follows standard call and result handling. */
  apply(state,event) {
    if (historicalReplacement(event)) return state;
    if (state.management && (event.type === 'turn/start' ||
        event.type === 'user/message' && (event.data.source?.kind === 'user' || event.data.source?.preparationReady)))
      state = {...state, management:undefined};
    state = workProgress(state,event);
    if (event.type === 'tool/ptc-dispatch') {
      const data=event.data;
      const called=productionProjection.apply(state,{...event,type:'tool/call',data:{callId:data.subCallId,name:data.name,arguments:JSON.stringify(data.arguments)}});
      return productionProjection.apply(called,{...event,type:'tool/result',data:{meta:data.meta,
        message:{toolCallId:data.subCallId,isError:data.isError,content:data.content}}});
    }
    const {view} = state;
    if(event.type === 'turn/start') {
      // Restored turns resume their actual stage while retaining authoritative
      // user controls until a new pipeline receipt updates the execution state.
      const resumeProduction = view.active && view.plan &&
        view.state === 'interrupted' && view.stopReason === 'disposed';
      const resumeDraft = view.planCorrection && !view.run && !view.review && !view.serviceBlock &&
        view.state==='interrupted' && ['disposed','parent'].includes(view.stopReason);
      const resumedState = ['waiting_user','paused','needs_input','check_failed','superseded']
        .includes(view.review?.state) ? view.review.state : 'running';
      return patch({...state,interruption:'',interruptionSeq:0,lastResponse:{seq:-1,visible:false}},event,
        {running:true,stopReason:'',turn:event.data.turn,startedAt:event.time,lastTextAt:event.time,
          lastTextSeq:-1,delivered:view.state==='completed' && view.delivered,
          ...(resumeProduction ? {state:resumedState,workflowTurn:event.data.turn} : {}),
          ...(resumeDraft ? {state:'needs_plan_revision',workflowTurn:event.data.turn} : {})});
    }
    if(event.type === 'turn/end') {
      const reason=event.data.reason;
      const gatewayBusy = reason?.kind === 'error' &&
        (['RATE_LIMIT','TRANSPORT'].includes(reason.error?.code) ||
          reason.error?.code === 'SERVER' && /^(?:429|502|503|504)\b/.test(reason.error.message || '')) &&
        view.active && state.requestSeq !== undefined &&
        (!view.run && view.stage === 'S1' || view.state === 'completed' && state.requestSeq > state.completedSeq);
      const gate=reviewChanges(view,{review:view.review}).state;
      const status=reason?.kind==='aborted' ? 'interrupted' :
        ['waiting_user','paused','needs_input','check_failed'].includes(gate) ? gate :
        ['waiting','waiting_user','paused','needs_input','check_failed','needs_evidence','needs_plan_revision','blocked','failed'].includes(view.state)
          ? view.state : reason?.kind==='completed' && view.pendingCaptures.length ? 'waiting_capture' : 'incomplete';
      return patch({...state,...(reason?.kind==='error'?{errorTool:''}:{}),interruption:reason?.reason?.kind || '',interruptionSeq:event.seq},event,{running:false,
        stopReason:gatewayBusy ? 'gateway_busy' :
          reason?.kind==='completed'?'':reason?.reason?.reason || reason?.reason?.kind || reason?.kind || '',
        ...(reason?.kind==='error' && view.state!=='completed'?{error:view.serviceBlock?.reason || view.planCorrection?.issue || reason.error?.message || 'Production turn failed'}:{}),
        ...(view.state!=='completed' && (reason?.kind==='aborted' || view.active && view.workflowTurn===view.turn) ? {state:status} : {})});
    }
    if (event.type === 'user/message' && event.data.source?.kind === 'dsh/output-limit-continue' && view.active)
      return patch(state, event, {workflowTurn: view.turn});
    if(event.type === 'user/message' && isProductionRequest(event.data)) {
      const {requestAction: _priorAction, requestSeq: _priorSeq, requestSettings: _priorSettings, ...rest} = state;
      const requestAction = isNewProductionRequest(event.data) ? 'new' : isAppendProductionRequest(event.data) ? 'append' : undefined;
      const requestSettings = productionRequestSettings(event.data);
      return patch({...rest,errorTool:'',planAttempts:0,...(requestAction ? {requestAction, requestSeq:event.seq, requestSettings} : {})},event,{active:true,productionStartedAt:event.time,productionProgress:undefined,decision:undefined,awaitingFirstDecision:undefined,planCorrection:undefined,evidenceWork:undefined,workflowTurn:view.turn,state:view.state==='completed'?'completed':view.plan?'running':'planning',stage:view.stage||'S1',error:'',serviceBlock:null,capture_budget:null});
    }
    if(event.type === 'user/message' && event.data.source?.kind==='user') {
      const text=(event.data.content || []).filter(block=>block.type==='text').map(block=>block.text).join('\n').trim();
      if(state.requestSeq !== undefined && new RegExp(String.raw`^(?:${historic.resume}|${historic.resumeExecution}|continue)[${historic.period}.!${historic.exclamation}]?$`, 'i').test(text))return state;
      const {requestSeq, requestAction, requestSettings, ...rest} = state;
      return rest;
    }
    // Progress events from old sessions may still carry audit snapshots; preserve their business state during replay.
    if(event.type === 'user/message' && event.data.source?.kind==='benchforge/production-progress')
      return patch({...state,progressNotice:event.data.source.progress || state.progressNotice},event,reviewChanges(view,event.data.source));
    if(event.type === 'user/message' && ['benchforge/production-resume','benchforge/production-check-failed',
      'benchforge/production-continue','benchforge/s2-receipts'].includes(event.data.source?.kind)) {
      const keys=[event.data.source.noticeKey,...(event.data.source.noticeKeys || [])]
        .filter(key=>typeof key==='string' && !state.notices.includes(key));
      if(view.state==='completed') {
        const retry = event.data.source.newRequest && state.requestSeq > state.completedSeq &&
          event.data.source.requestSeq === state.requestSeq;
        if ((!event.data.source.completedDelivery && !retry) || !keys.length) return state;
        return patch({...state,notices:[...state.notices,...new Set(keys)].slice(-128)},event,
          retry ? {workflowTurn:view.turn} : {});
      }
      const notice = event.data.source.noticeKey;
      if (keys.includes(notice) && event.data.source.planCorrectionSeq===view.planCorrection?.seq &&
          view.planCorrection && event.data.source.requestSeq===state.requestSeq)
        state = {...state,planAttempts:(state.planAttempts ?? 0)+1};
      if (keys.includes(notice) && notice?.startsWith('["benchforge/recovery",')) {
        const key = notice.replace(/:recovery:\d+$/, '');
        const parts = parse(key);
        const work = view.decision?.recovery_work;
        if (work && Array.isArray(parts) && key === recoveryKey(parts[1], view, work)) {
          const previous = state.recoveryRounds?.key === key ? state.recoveryRounds : null;
          // Only a consumed host handoff leases a scope to this parent. An
          // accepted matching submission settles it in settleSubmission.
          const claims = {...previous?.claims};
          for (const entry of keys) {
            if (!entry.startsWith('["benchforge/recovery-handoff",')) continue;
            const claim = parse(entry);
            if (claim?.[1] !== key || !work.tasks.some(task=>recoveryAttemptKey(task)===claim[2])) continue;
            const [, , id, round, , offers] = claim;
            const previousClaim = claims[id]?.round === round ? claims[id] : null;
            const offered = new Set(previousClaim?.offered);
            if (Array.isArray(offers)) for (const value of offers)
              if (typeof value === 'string') offered.add(value);
            claims[id] = {issued:(previousClaim?.issued ?? 0)+1,round,at:event.time,
              ...(offered.size && {offered:[...offered]})};
          }
          const sequence = Number(notice.match(/:recovery:(\d+)$/)?.[1] || 0);
          state = {...state, recoveryRounds:{key, submitted:false, count:previous?.count || 0,
            claims, sequence:Math.max(previous?.sequence || 0,sequence),
            attempts:previous?.attempts || {}, seen:[]}};
        }
      }
      const progress = event.data.source.sceneProgress;
      const scoped = event.data.source.kind==='benchforge/s2-receipts' && view.stage==='S2' &&
        progress?.plan===view.plan && progress.run===view.run;
      const sceneProgress = scoped && ProductionView.shape.sceneProgress.safeParse(progress);
      return keys.length
        ? patch({...state,notices:[...state.notices,...new Set(keys)].slice(-128)},event,
          {workflowTurn:view.turn,...reviewChanges(view,event.data.source),
            ...(sceneProgress?.success ? {sceneProgress:sceneProgress.data} : {})}) : state;
    }
    if(event.type === 'user/message' && event.data.source?.kind === 'benchforge/capture-watch' && view.active) {
      const capture = event.data.source.capture;
      if(state.roundStartSeq && capture?.run_id!==state.captureRun && !view.pendingCaptures.some(row=>row.run===capture?.run_id)) return state;
      const pendingCaptures=view.pendingCaptures.filter(row=>row.run!==capture?.run_id);
      // Post-run collection does not belong to that production run; it only updates the pending return list.
      if (view.state==='completed') return patch(state,event,{pendingCaptures});
      const otherScene = state.captureRun && capture?.run_id !== state.captureRun;
      if (capture && ((otherScene && capture.capture_budget) || (view.capture_budget && otherScene)))
        return pendingCaptures.length === view.pendingCaptures.length ? state : patch(state,event,{pendingCaptures});
      if(['retained_views','native_trajectory'].includes(capture?.workflow))
        return patch({...state,retainedProgress:{...state.retainedProgress,[capture.run_id]:capture.state}},event,
          {pendingCaptures,workflowTurn:view.turn,...(view.state==='waiting_capture'?{state:'running'}:{})});
      if(capture?.state==='SUCCEEDED' && capture.workflow && capture.workflow!=='scene' && !capture.failed)
        return patch(state,event,{pendingCaptures,workflowTurn:view.turn,...(view.state==='waiting_capture'?{state:'running'}:{})});
      // The historical plan once reverted display to S1; subsequent real collection receipts proved entry into the scene phase, so replay can restore it.
      const sceneStage=(!capture?.workflow || capture.workflow==='scene') &&
        view.stage==='S1' && (!view.review || ['elapsed','continued'].includes(view.review.state));
      if(capture) return patch({...state,errorTool:''},event,
        {pendingCaptures,workflowTurn:view.turn,...(sceneStage ? {stage:'S2',review:null} : {}),
          capture_budget:capture.capture_budget || view.capture_budget || null,
          state:capture.capture_budget||capture.blocked?'blocked':capture.failed?'needs_repair':
          capture.state==='SUCCEEDED'?'scene_ready':'capture_error',
        error:capture.capture_budget?'The formal collection budget for this scenario has been exhausted.':capture.blocked?(event.data.source.summary || 'Execution blocked; task incomplete.'):
          capture.state==='observer_failed'?(capture.error || 'Background tracking failed; restore original job tracking.'):capture.failed?(capture.error || 'Background job or scenario acceptance failed. Read the actual report and fix it.'):''});
    }
    if(event.type === 'assistant/message') {
      const hasText=Boolean(visible(event.data.message));
      return patch({...state,lastResponse:{seq:event.seq,visible:hasText}},event,hasText?{lastTextAt:event.time,lastTextSeq:event.seq}:{});
    }
    if(event.type === 'deliverables/presented') {
      if (view.state !== 'completed' || !Number.isSafeInteger(state.completedSeq) ||
          event.seq <= state.completedSeq || !event.data.files?.length) return state;
      return patch(state,event,{delivered:true});
    }
    if(event.type === 'tool/call') {
      const {callId} = event.data, name = canonicalToolName(event.data.name), args = parse(event.data.arguments) || {};
      // A helper can be waiting for its parent without having a production view of its own.
      if(!name.startsWith('benchforge_') && !view.active && !state.subagent)return state;
      const recovery = submission(state, name, args);
      const next = {...state,calls:{...state.calls,[callId]:{name,...(recovery ? {recovery} : {}),workspace:args.workspace || view.workspace,plan:args.plan || '',scene:typeof args.name==='string'?args.name:(typeof args.scene_program_path==='string'?args.scene_program_path.split(/[\\/]/).pop():''),seq:event.seq}}};
      if (!view.active && !name.startsWith('benchforge_')) return next;
      const workflow=['benchforge_pipeline_plan','benchforge_pipeline_run'].includes(name);
      return patch(next,event,{...(workflow?{active:true,workflowTurn:view.turn,...(!view.active?{state:'planning',stage:'S1'}:{})}:{}),
        lastTool:name,tools:view.tools+1,shells:view.shells+(name==='bash'?1:0),
        models:modelTools.has(name)&&!view.models.includes(name)?[...view.models,name]:view.models});
    }
    if (event.type !== 'tool/result') return state;
    const resolved = event.data.meta?.benchforgeInvocation?.resolved;
    const message = event.data.message;
    const call = state.calls[message?.source?.callId || message?.toolCallId];
    const match = resolved ? submission(state, resolved.name, resolved.arguments) : call?.recovery;
    const projected = projectToolResult(managementStreak(state, call, event), event);
    if (!call || !match || projected.view.run !== state.view.run ||
        !(projected.view.decision?.state_rev > state.view.decision?.state_rev))
      return projected;
    return settleSubmission(projected, match, message);
  },
  wire: {
    viewSchema: ProductionView,
    // A cleared optional field must be absent in forwarded session summaries, including restored cells.
    view: state => Object.fromEntries(Object.entries(state.view).filter(([, value]) => value !== undefined)),
  },
};
