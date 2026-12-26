import {canonicalToolName} from '../../invocation/identifiers.mjs';
import {checkpointedCapture} from './retained_watch.mjs';
import {budgetRejection, captureProducers} from './budget.mjs';
import {backgroundWaitRun, trackedSubmission} from './capture_watch.mjs';
import {historicalReplacement,completedRunStatus,newPlanAfterCompletion,sameWorkspacePath,toolReceipt} from '../../../production/receipts.mjs';
/** Merge text blocks in messages for identifying production requests and notification content. */
const body = message => (message?.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
/** Fault-tolerantly parse JSON text in tool events, ignoring unparseable content. */
const json = text => {try {return JSON.parse(text);} catch {return null;}};

/** Create an empty collection history reduction state, initializing rounds, calls, task generations, and interruption flags. */
const initial = (workspace='') => ({calls:new Map(),captures:new Map(),retained:new Map(),budgets:new Map(),waits:new Set(),lateWaits:new Map(),cancelled:new Set(),turn:0,production:false,completed:false,workspace,plan:'',run:'',
  interrupted:false,disposalSeq:0,workflowSeq:0,activitySeq:0,activeTurn:false,taskSeq:0,taskKey:'',seq:-1});
/** Incrementally reduce native history by event sequence number, tracking production tasks, collection submissions, stops, and delivery states. */
function consume(state, events, start = 0) {
  const {calls,captures,retained,budgets,waits,lateWaits,cancelled} = state;
  for (let index = start; index < events.length; index++) {
    const event = events[index];
    if (event.seq != null && event.seq <= state.seq) continue;
    state.seq = event.seq ?? state.seq;
    if (historicalReplacement(event)) continue;
    const data = event.data;
    if (event.type === 'turn/start') {state.turn = data.turn; state.interrupted = false; state.disposalSeq = 0; state.activeTurn = false;}
    if (event.type === 'user/message' && ['benchforge/capture-watch','benchforge/capture-continuation','benchforge/production-resume'].includes(data.source?.kind)) state.activeTurn = true;
    if (event.type === 'user/message' && data.source?.kind === 'benchforge/capture-watch' &&
        data.source.capture?.state !== 'observer_failed') {
      const run = data.source.capture?.run_id;
      waits.delete(run);
      lateWaits.delete(run);
    }
    if (event.type === 'turn/end' && data.reason?.kind === 'aborted') {
      state.interrupted = data.reason.reason?.kind !== 'disposed';
      if (!state.interrupted) state.disposalSeq = event.seq;
    }
    if (event.type === 'tool/call') {calls.set(data.callId, {...data,seq:event.seq,turn:state.turn}); state.activitySeq = event.seq;}
    if (event.type !== 'tool/result' && event.type !== 'tool/ptc-dispatch') continue;
    const ptc = event.type === 'tool/ptc-dispatch';
    if (ptc) state.activitySeq = event.seq;
    const message = ptc ? {content:data.content,isError:data.isError} : data.message;
    const callId = ptc ? data.subCallId : message?.source?.callId || message?.toolCallId;
    const call = ptc ? {...data,seq:event.seq,turn:state.turn} : calls.get(callId);
    calls.delete(callId);
    if (!call || call.seq < state.taskSeq) continue;
    const name = canonicalToolName(data.meta?.benchforgeInvocation?.resolved?.name || call.name);
    const text = body(message);
    const budget = captureProducers.has(name) && budgetRejection(text);
    if (budget) budgets.set(budget.scene_key || budget.scene_id, {budget,seq:event.seq});
    if (message?.isError || data.error || budget) continue;
    const receipt = toolReceipt(name,json(text),data.meta);
    if (!receipt || receipt.preflight_only===true) continue;
    const args=data.meta?.benchforgeInvocation?.resolved?.arguments ??
      (typeof call.arguments==='string'?json(call.arguments):call.arguments) ?? {};
    const workspace=args.workspace || state.workspace;
    if(name==='benchforge_pipeline_run' && args.plan && state.plan && workspace &&
       !sameWorkspacePath(workspace,args.plan,state.plan))continue;
    if (name === 'benchforge_pipeline_plan' && receipt.production_contract === 'benchforge.production-stages/v1') {
      const key = String(receipt.stage_review?.review_id || receipt.plan || event.seq);
      if(state.completed && (call.seq<=state.completedSeq || !newPlanAfterCompletion(workspace,receipt,state.plan)))continue;
      if (state.completed || (receipt.review_revision?.kind === 'new_task' || !state.production) && key !== state.taskKey) {
        captures.clear();
        retained.clear();
        budgets.clear();
        waits.clear();
        lateWaits.clear();
        cancelled.clear();
        state.taskSeq = event.seq;
        state.taskKey = key;
        state.workflowSeq = 0;
        state.run = '';
      }
      state.production = true;
      if(receipt.plan)state.plan=receipt.plan;
      state.completed = false;
      state.activeTurn = true;
    }
    if (name === 'benchforge_pipeline_run' || name === 'benchforge_stage_review') {
      state.activeTurn = true;
      if (name === 'benchforge_pipeline_run' && ['completed','waiting_user'].includes(receipt.state) ||
          name === 'benchforge_stage_review' && /^S[2-5]$/.test(receipt.stage) && ['waiting_user','elapsed','continued'].includes(receipt.state))
        state.workflowSeq = event.seq;
    }
    if (['benchforge_scene_status','benchforge_scene_evidence','benchforge_wait'].includes(name)) state.activeTurn = true;
    const acceptedWait = (name === 'benchforge_wait' && backgroundWaitRun(receipt)) ||
      (captureProducers.has(name) && trackedSubmission(receipt));
    if (acceptedWait && !state.completed) waits.add(receipt.run_id);
    if (acceptedWait && state.completed && call.seq > state.completedSeq &&
        /^sf_[A-Za-z0-9_-]+$/.test(receipt.run_id) && !cancelled.has(receipt.run_id)) {
      waits.add(receipt.run_id);
      lateWaits.set(receipt.run_id,{run_id:receipt.run_id,call_id:callId,task_seq:state.taskSeq,
        completion_seq:state.completedSeq,submitted_at:event.time, retry:name==='benchforge_retry'});
    }
    const cancelledRun = name === 'benchforge_cancel' && receipt.cancel_requested === true;
    if (cancelledRun) cancelled.add(receipt.run_id);
    if ((['benchforge_scene_status','benchforge_wait'].includes(name) && terminalCapture(receipt)) || cancelledRun) {
      waits.delete(receipt.run_id);
      lateWaits.delete(receipt.run_id);
    }
    if (receipt.production_contract === 'benchforge.production-stages/v1') state.production = true;
    if (name==='benchforge_pipeline_run' && receipt.run && !state.completed) state.run=receipt.run;
    if (!state.completed && receipt.state==='completed' && (name==='benchforge_pipeline_run' ||
        name==='benchforge_pipeline_status' && completedRunStatus(workspace,receipt,state.run,state.plan))) {
      if(receipt.run)state.run=receipt.run;
      state.completed=true;state.completedSeq=event.seq;waits.clear();
    }
    const captured = name === 'benchforge_isaac_sim' && receipt.action === 'collect_trajectory_batch'
      ? (Array.isArray(receipt.routes) ? receipt.routes.slice(0,8) : []) : [receipt];
    for (const retainedView of captured.map(row=>checkpointedCapture(name,row)).filter(Boolean)) {
      const previous = retained.get(retainedView.run_id);
      if (retainedView.request || retainedView.state !== 'pending' || !previous || previous.state !== 'pending')
        retained.set(retainedView.run_id,{...retainedView,seq:event.seq,task_seq:state.taskSeq,submitted_at:event.time || 0});
      state.activeTurn = true;
    }
    const run = receipt.run_id || (name === 'benchforge_retry' ? receipt.task_id?.split('.')[0] : '');
    if (!captureProducers.has(name) || !/^sf_[A-Za-z0-9_-]+$/.test(run || '')) continue;
    captures.delete(run);
    captures.set(run, {run_id:run,call_id:callId,seq:event.seq,retry:name === 'benchforge_retry',
      submitted_at:event.time || 0,turn:call.turn,production:state.production,task_seq:state.taskSeq});
    state.activeTurn = true;
  }
  const {workspace,plan,run,calls:ignored,...value} = state;
  return {...value,captures:[...captures.values()],retained:[...retained.values()],budgets:[...budgets.values()],waits:[...waits],
    lateWaits:[...lateWaits.values()],cancelled:[...cancelled],
    pendingCalls:[...calls].map(([id,call])=>({id,seq:call.seq}))};
}

/** Recover ownership and obligations from standard DSH events, including PTC. */
/** Build collection continuation context from the full event history. */
export function captureContinuations(events, workspace='') {return consume(initial(workspace),events);}

/** Parse each settled tool result once, even in long-running conversations. */
/** Cache incremental reduction states via weak references per session, rebuilding caches on history rollback. */
export function createCaptureHistory() {
  const sessions = new WeakMap();
  return /** Incrementally update the history cache based on the latest session event sequence number; rebuild the reduced state when events regress. */ session => {
    let cached = sessions.get(session);
    const end = Number.isInteger(session.seq) ? session.seq : undefined;
    if (!cached || end !== undefined && end <= cached.state.seq) {
      cached = {state:initial(session.header?.cwd)};
      sessions.set(session,cached);
    }
    if (cached.view && end === cached.state.seq + 1) return cached.view;
    const events = end === undefined ? session.snapshotEvents() : session.snapshotEvents(cached.state.seq + 1,end);
    const last = events.at(-1)?.seq ?? -1;
    if (end === undefined && last < cached.state.seq) cached.state = initial(session.header?.cwd);
    if (last !== cached.state.seq || !cached.view) {
      // Older Session adapters return their full log. Locate the new tail without rescanning it.
      let low = 0, high = events.length;
      while (low < high) {
        const middle = (low + high) >>> 1;
        if (events[middle].seq <= cached.state.seq) low = middle + 1;
        else high = middle;
      }
      cached.view = consume(cached.state,events,low);
    }
    return cached.view;
  };
}

/** Check both the pending inbox and persisted history simultaneously to determine if the same notification has already been delivered. */
export function noticeDelivered(agent, key) {
  const pending = [...(agent.inbox?.nextStep || []), ...(agent.inbox?.nextTurn || [])];
  return (agent.status !== 'inactive' && pending.some(message => message.source?.noticeKey === key)) ||
    agent.session.snapshotEvents().some(event => event.type === 'user/message' && event.data.source?.noticeKey === key);
}

/** Identify explicit terminal states such as success, final failure, or cancellation to determine collection completion. */
export function terminalCapture(value) {
  return value?.terminal === true || ['SUCCEEDED','FAILED_FINAL','CANCELED'].includes(value?.state);
}

/** Determine if collection has substantive failures by synthesizing runtime status, task failures, and scenario quality. */
export function captureFailure(value) {
  return value?.state === 'FAILED_FINAL' || (value?.tasks || []).some(task =>
    task.state === 'FAILED_FINAL' || task.failure?.scene_review?.passed === false ||
    task.result?.scene_review?.passed === false || task.quality?.scene_quality_passed === false);
}

/** Generate stable identifiers for deduplicated failure diagnostics to prevent identical errors from repeatedly triggering new notifications. */
export function failureIdentity(value) {
  const failures = (value?.tasks || []).flatMap(task => task.diagnostics || []).flatMap(row => [
    ...(Array.isArray(row.issues) ? row.issues : []), ...(Array.isArray(row.errors) ? row.errors : []), ...(row.error ? [row.error] : []),
  ]);
  /** Recursively sort object keys while preserving array order, generating a diagnostic representation independent of field insertion order. */
  const stable = value => value && typeof value === 'object' ? Array.isArray(value) ? value.map(stable) :
    Object.fromEntries(Object.keys(value).sort().map(key => [key,stable(value[key])])) : value;
  return failures.length ? JSON.stringify([...new Set(failures.map(value=>JSON.stringify(stable(value))))].sort()) : '';
}

/** The server confirms no advancement for two receipts against the same baseline; reviewer free text may alter wording. */
export function repeatedRepairFailure(previous, current) {
  const progress = observation => observation?.tasks?.length === 1 ?
    observation.tasks[0].failure?.scene_review?.repair_progress : undefined;
  const before = progress(previous), after = progress(current);
  const base = after?.next_base, old = before?.next_base;
  const stalled = new Set(['rollback','keep_baseline','uncompared']);
  if (base?.task_id && base.token && Number.isInteger(base.revision) && old?.task_id === base.task_id &&
      old.revision === base.revision && old.token === base.token && stalled.has(before.decision) &&
      stalled.has(after.decision) && Number.isInteger(before.round) && after.round === before.round + 1) return true;
  const same = failureIdentity(previous);
  return Boolean(same && same === failureIdentity(current));
}
