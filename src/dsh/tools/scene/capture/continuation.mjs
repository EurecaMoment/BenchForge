import fs from 'node:fs/promises';
import path from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';
import {compactCaptureObservation, captureRunId, pendingRunObservation} from './capture_watch.mjs';
import {createCaptureHistory, captureFailure, repeatedRepairFailure, noticeDelivered, terminalCapture} from './continuation_state.mjs';
import {retainedObservation,trajectoryObservation} from './retained_watch.mjs';
import {captureNotice} from './notice.mjs';
import {budgetMatches, captureBudgetCode} from './budget.mjs';

/** Combine session owner and collection run identifiers to generate persistent continuation record keys. */
const keyOf = (owner, run) => `${owner}:${run}`;
// Completion closes older obligations. A scoped submission accepted afterward owns its own wait.
const superseded = (record,context) => context && (
  context.taskSeq > (record.task_seq || 0) ||
  context.completed && record.completion_seq !== context.completedSeq
);
const cancelled = (record,context) => record.completion_seq !== undefined &&
  context?.cancelled.includes(record.run_id);
/** Determine whether the review is in a state requiring suspension of automatic collection progression. */
const suspendedReview = review => review && ['paused','needs_input','check_failed'].includes(review.state);
const reviewUnavailable = Symbol('review temporarily unavailable');
const retryableStatus = new Set([408,429,502,503,504]);
const retryableConnection = new Set(['ECONNREFUSED','ECONNRESET','ETIMEDOUT','EAI_AGAIN','ENETUNREACH','EHOSTUNREACH',
  'UND_ERR_CONNECT_TIMEOUT','UND_ERR_HEADERS_TIMEOUT','UND_ERR_BODY_TIMEOUT','UND_ERR_SOCKET']);
const retryableObservation = error => error?.name === 'TimeoutError' || retryableStatus.has(error?.status) ||
  retryableConnection.has(error?.code) || retryableConnection.has(error?.cause?.code);
/** Maintain compatibility with legacy observation failures caused by request deadlines; saved manual blocks or pauses remain valid. */
const savedObservationTimeout = record => /^(?:TimeoutError|The operation was aborted due to timeout)\.?$/i.test(record?.error || '') &&
  !terminalCapture(record.observation) && (['watching','observer_failed','delivered'].includes(record.state) ||
    record.state === 'blocked' && record.blocker?.kind === 'execution');
/** Determine whether persisted continuation records still require background observation or final result delivery. */
const observable = record => savedObservationTimeout(record) || ['watching','terminal','observer_failed','delivered'].includes(record?.state);
/** Convert collection final state and diagnostics into result categories for notifications. */
const outcome = record => record.error ? 'observer_failed' : record.observation?.state || record.state;
/** The last captured scene must still undergo normal acceptance; automatic retouching ends only if it has failed and exhausted the budget. */
const exhausted = record => record?.observation?.tasks?.length === 1 && record.observation.tasks.find(task =>
  task.state === 'FAILED_FINAL' && (task.failure?.stage === 'capture_budget' || task.failure?.code === captureBudgetCode ||
   (task.failure?.scene_review?.passed === false && task.capture_budget?.remaining === 0)))?.capture_budget;
function recoverableServiceTask(observation) {
  const task = observation?.tasks?.find(row=>{
    const failure = row.failure;
    if (row.state !== 'FAILED_FINAL' || !failure || failure.scene_review) return false;
    if (['capture_transport','capture_service_contract'].includes(failure.stage)) return true;
    const operation = failure.remote_job_failure?.operation;
    if (failure.stage==='capture_execution' && ['scene.export','extension.scene.export'].includes(operation)) return true;
    if (row.phase!=='review') return false;
    return ['TimeoutError','URLError','ConnectionError','RemoteDisconnected','ConnectionResetError',
      'ConnectionAbortedError','OSError'].includes(failure.error) ||
      failure.error==='HTTPError' && /^HTTP Error (408|429|500|502|503|504):/.test(failure.detail || '');
  });
  return task?.id?.split('.')[0]===observation?.run_id ? task : undefined;
}
const workflowOf = record => record.observation?.tasks?.find(task=>task.workflow)?.workflow || 'scene';
/** Generate stable notification keys based on run, generation, and task context to prevent old results from redundantly continuing new tasks. */
const noticeKey = (record,context) => `capture:${record.owner}:${record.run_id}:${record.generation}:${outcome(record)}` +
  (!record.error && context.activeTurn && context.disposalSeq ? `:disposal:${context.disposalSeq}` : '');
/** Serialize structured collection results into text content required for notifications. */
const text = record => {
  const state = outcome(record);
  if (record.retained?.request) {
    const result=record.observation?.tasks[0]?.result;
    const instruction = trajectoryInstruction(state, result);
    return 'Native trajectory job: '+state+'. '+instruction+'\n'+JSON.stringify({request_id:record.retained.request,
      ...result,error:record.error});
  }
  if (record.retained) {
    const result = record.observation?.tasks[0]?.result;
    return 'Supplementary collection job: ' + state + '. Continue along the current plan and within the same batch.' +
      (state === 'SUCCEEDED' ? 'Call benchforge_isaac_sim with the resume flag to retrieve the camera position ZIP from the original job, then verify and register evidence according to the original plan.' :
        'Troubleshoot based on the original job status, preserving completed camera positions from the same batch.') +
      '\n' + JSON.stringify({...result,batch:record.retained.batch,operation_id:record.retained.operation,error:record.error});
  }
  if (workflowOf(record) !== 'scene') {
    const instruction = record.error ? 'Use benchforge_wait(background=true) to resume tracking the original job.' :
      'Read saved actual job receipts and artifacts to continue dependent steps; scenario acceptance and stage reviews proceed as usual.';
    return `Background job result notification: ${state}. ${instruction}\n` +
      JSON.stringify(captureNotice({...record.observation,run_id:record.run_id},record.error));
  }
  const notice=captureNotice({...record.observation,run_id:record.run_id},record.error);
  const recovery=notice.tasks.some(task=>task.recovery);
  return `Capture result notification: ${state}. ${exhausted(record) ?
    'The formal capture budget for this scene is exhausted. Display existing real shots and accepted results; if old images can be reviewed against current task standards, reuse the original job. Report missing items affecting usage truthfully and end automatic re-shooting for this scene.' : recovery ?
    'Capture execution interrupted. For work items requiring recovery, directly use the tools and original parameters in the recovery section below. It will continue from saved native receipts on the original job. Other running jobs are tracked separately by the host.' :
    (record.observation?.tasks || []).some(task=>task.failure?.scene_review || task.quality?.scene_quality_passed === false) ?
    'The scene has not passed. Retain original hard requirements. First review the real shots in this notification, then use benchforge_scene_evidence via repair_evidence to read the full report and starting program. Fix only issues hindering the original task, addressing defects with the same cause together. When rolling back, redo from the specified program, switching failed assets or placements. First check for reusable accepted scenes. Each scene allows a maximum of ten formal attempts; proceed upon passing; display real results and specific missing items when the limit is reached.' :
    record.error ? 'Background query failed. Retain the original job and first use benchforge_wait(background=true) to resume tracking. Do not resubmit jobs that are still running.' :
    captureFailure(record.observation) ? 'Read the detail and failure stage of the corresponding work item, and restore the original task according to the service receipt.' :
    'Submission acceptance, collection completion, and scene acceptance are distinct states. Read actual receipts; if acceptance passes, continue the original evaluation. A single collection session does not equal full task delivery.'}
${JSON.stringify(notice)}
If real external conditions prevent repair, use benchforge_scene_blocker to save specific evidence and missing conditions, then explain to the user. Executable next steps must be performed now; do not end with only a plan.`;
};

/** Durable host-owned observations. Only the service decides task outcomes. */
function trajectoryInstruction(state, result) {
  if (state === 'observer_failed')
    return 'Background observation stopped. Preserve the checkpoint and continue independent work. ' +
      'Recheck this request_id after the reported condition changes. Do not resubmit the route or poll in a loop.';
  if (state !== 'SUCCEEDED')
    return 'Read and address specific missing items below. Resume along the original request_id, preserving completed samples.';
  if (result?.s3_collection?.state === 'BLOCKED')
    return 'The recording finished but its S3 candidate failed. Use the check and issue below to repair the evidence.';
  if (result?.s3_collection?.evidence || result?.camera_collection || result?.body_collection) {
    const reference = result.body_collection ? 'body_collection for body-motion tasks' :
      result.camera_collection ? 'camera_collection for camera-pair tasks' : 's3_collection.evidence';
    return 'Batch ' + reference + ' from finished routes for the same shard in one incremental ' +
      'bindings.evidence_by_step array. Preserve accepted evidence. Only the S3 receipt certifies coverage.';
  }
  if (result?.history_source)
    return 'Use the original collect_all handle to link the separate visits. A single visit cannot certify recall.';
  return 'Use resume to read registered episodes and frames, binding formal evidence.';
}

/** Create a host-held persistent collection observer to coordinate reload recovery, pausing, deduplicated delivery, and task ownership. */
export function createCaptureContinuation({table, artifacts, read, observeRetained, advanceTrajectory, retryService, resolveAgent, readOwner, deliverMessage, createMessage, repairImages,
  readReview = () => null, canObserve = () => true, signal, onError = () => {}, now = Date.now,
  delay = (ms,signal) => sleep(ms,undefined,{signal,ref:false})}) {
  const active = new Map(), registration = new Map(), agents = new Map();
  const history = createCaptureHistory();
  const lifecycle = new AbortController();
  const lifetime = signal ? AbortSignal.any([signal,lifecycle.signal]) : lifecycle.signal;
  let closed = false;
  /** Update continuation records by owner and run, rejecting overwrites from older generations or unintended unpausing of manual pauses. */
  const save = async (record, {replace = false} = {}) => {
    const key = keyOf(record.owner,record.run_id);
    if (!table.get(key)) {await table.put(key,record); return record;}
    return table.update(key, current => !replace && (current.generation !== record.generation ||
      ['blocked','paused'].includes(current.state) && current.state !== record.state) ? current : record);
  };
  /** Generate a background wait receipt indicating that the host will return to the current session after the terminal state is reached. */
  const receipt = record => {
    const observer = active.get(keyOf(record.owner, record.run_id));
    const accepted = record.state === 'watching' && canObserve(record.owner) &&
      (observer?.generation === record.generation || observer?.restart === true);
    return {...record.observation,run_id:record.run_id,
      watch:{background:true,accepted,state:record.state,instruction:accepted
        ? 'The host owns this wait and restores it after reload. Terminal success or failure returns to this session.'
        : 'Inspect the original run and its continuation state before resuming. Preserve existing work.'}};
  };
  /** List all persistent collection continuation records owned by specified session. */
  const records = owner => [...table.entries()].map(([,row])=>row).filter(row=>row.owner === owner);
  function exhaustedBudget(record, context) {
    if (!record || record.retained || record.task_seq !== context.taskSeq) return;
    const tasks = record.observation?.tasks || [];
    if (record.observation?.state === 'SUCCEEDED' || tasks.some(task =>
      ['capture_transport','capture_execution','capture_service_contract'].includes(task.failure?.stage))) return;
    const submission = context.captures.find(capture => capture.run_id === record.run_id);
    return exhausted(record) || context.budgets.find(({budget,seq}) =>
      seq > (submission?.seq || 0) && budgetMatches(budget, record.run_id, tasks))?.budget;
  }
  function currentBudget(agent) {
    const context = history(agent.session);
    const latest = context.captures.at(-1);
    if (!latest || context.completed || context.interrupted || waitingForCapture(agent)) return;
    const record = table.get(keyOf(agent.id, latest.run_id));
    return exhaustedBudget(record || {run_id:latest.run_id,task_seq:latest.task_seq}, context);
  }
  /** Normal finalization during collection wait is permitted only if the current production submission has been taken over by an active observer. */
  function waitingForCapture(agent) {
    const context = history(agent.session);
    const latest = context.captures.at(-1);
    if (closed || !canObserve(agent.id) || !latest || context.completed || context.interrupted) return false;
    const key = keyOf(agent.id, latest.run_id);
    const record = table.get(key);
    return (record?.state === 'watching' || Boolean(retryService) && record?.state === 'terminal' &&
      Boolean(recoverableServiceTask(record.observation))) && record.task_seq === context.taskSeq &&
      active.get(key)?.generation === record.generation;
  }
  /** Prefer using the held Agent; otherwise, restore the record owner via the native controller. */
  async function ownerOf(record, signal=lifetime) {
    return readOwner ? await readOwner(record.owner,signal) : agents.get(record.owner) || await resolveAgent(record.owner);
  }
  /** Distinguish between transient review service timeouts and explicit caller cancellations; the former must not end the native dialogue turn. */
  async function currentReview(agent,signal) {
    try {
      return await readReview(agent.session.header.cwd,agent.id,now(),signal);
    } catch (error) {
      signal.throwIfAborted();
      if (error.name==='TimeoutError' || error.code==='BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE') return reviewUnavailable;
      throw error;
    }
  }
  /** The background holds the original job; back off when audits are unreadable, and deliver only after reading the exact state. */
  async function allowed(agent,signal=lifetime) {
    for (let backoff=1000;agent && !history(agent.session).interrupted;backoff*=2) {
      const review=await currentReview(agent,signal);
      signal.throwIfAborted();
      if (review!==reviewUnavailable) return !history(agent.session).interrupted&&!suspendedReview(review);
      if (backoff >= 16000) throw new Error('Capture review remained unavailable after repeated checks');
      await delay(backoff,signal);
    }
    return false;
  }
  /** Deliver terminal results only to sessions that still own the production task and are allowed to continue, persisting notification state. */
  async function deliver(record,signal=lifetime) {
    if (!record.error && !terminalCapture(record.observation)) return record;
    const agent = await ownerOf(record,signal);
    if (closed || lifetime.aborted || !canObserve(record.owner)) return record;
    let context = agent && history(agent.session);
    if (retainedWasCollected(record,context) || superseded(record,context) || cancelled(record,context)) return save({...record,state:'settled'});
    if (!await allowed(agent,signal)) return save({...record,state:'paused'});
    context=history(agent.session);
    if(retainedWasCollected(record,context)||superseded(record,context)||cancelled(record,context))return save({...record,state:'settled'});
    const latest = table.get(keyOf(record.owner,record.run_id));
    if (closed || latest?.generation !== record.generation || record.error && latest.error !== record.error ||
        ['blocked','paused','settled'].includes(latest?.state)) return latest;
    const budget = exhaustedBudget(record, context);
    // The synchronous rejection already told the agent about this scene.
    if (budget && !exhausted(record)) return save({...record,state:'settled'});
    const key = noticeKey(record,context);
    if (!noticeDelivered(agent,key)) {
      let images = [];
      if (repairImages && record.observation?.tasks.some(task => task.failure?.scene_review?.passed === false)) {
        try {
          images = await repairImages(record.observation.tasks,agent,signal);
        } catch (error) {
          signal.throwIfAborted();
          onError(error);
        }
        // The session may have stopped, switched tasks, or been delivered by another observer during image reading.
        const refreshed = await ownerOf(record,signal);
        const after = history(refreshed.session);
        const stored = table.get(keyOf(record.owner,record.run_id));
        if (after.interrupted || superseded(record,after) || cancelled(record,after) ||
          stored?.generation !== record.generation || ['blocked','paused','settled'].includes(stored?.state) ||
          noticeDelivered(refreshed,key) || !await allowed(refreshed,signal)) return stored;
        if (!exhausted(record) && exhaustedBudget(record, history(refreshed.session)))
          return save({...record,state:'settled'});
      }
      const message = createMessage({source:{kind:'benchforge/capture-watch',noticeKey:key,form:'notice',summary:`Collection status: ${outcome(record)}`,
        capture:{run_id:record.run_id,state:outcome(record),failed:captureFailure(record.observation),...(record.error && {error:String(record.error)}),workflow:record.retained?.request ? 'native_trajectory' : record.retained ? 'retained_views' : workflowOf(record),...(budget && {capture_budget:budget})}},
        content:[{type:'text',text:text(record)},...images]});
      // steer wakes a driver even if it is crossing the final-response boundary.
      if (deliverMessage) await deliverMessage(record.owner,message,signal);
      else if (agent.status === 'running') agent.steer(message); else agent.followup(message);
    }
    const {delivery_error,delivery_failures,...retained} = record;
    return save({...retained,state:'delivered',notice_key:key});
  }
  async function recoverService(record, agent, signal) {
    if (!retryService || record.retained || record.error || record.state==='delivered') return record;
    const task = recoverableServiceTask(record.observation);
    if (!task) return record;
    const key = keyOf(record.owner,record.run_id);
    const identity = JSON.stringify([task.id,task.revision,task.phase,task.failure.stage,task.failure.code || task.failure.error]);
    for (let backoff=2000; !signal.aborted; backoff=Math.min(backoff*2,60000)) {
      if (!await allowed(agent,signal)) return save({...record,state:'paused'});
      const context = history(agent.session);
      if (superseded(record,context) || cancelled(record,context)) return save({...record,state:'settled'});
      const latest = table.get(key);
      if (latest?.generation!==record.generation || ['blocked','paused','settled','cancelled'].includes(latest.state))
        return latest;
      const previous = latest.service_recovery;
      const sameFailure = previous?.identity === identity;
      const probeFailures = sameFailure ? previous.probe_failures || 0 : 0;
      if (sameFailure && (previous.attempts >= 3 || probeFailures >= 3)) return latest;
      try {
        await retryService(task.id,record.owner,signal);
      } catch (error) {
        signal.throwIfAborted();
        const code = error.response?.code || error.code;
        if (!retryableObservation(error) &&
            !['SERVICE_RECOVERY_PENDING','MODEL_TRANSPORT_RECOVERY_PENDING','service_recovery_pending','model_transport_recovery_pending'].includes(code))
          return latest;
        const failures = probeFailures + 1;
        const saved = await save({...latest,service_recovery:{
          identity, attempts:sameFailure ? previous.attempts : 0, probe_failures:failures,
        }});
        if (failures >= 3 || saved.generation !== record.generation) return saved;
        await delay(backoff,signal);
        continue;
      }
      // Reopen only observation of the same run. The service retains the
      // approved generation and its committed native receipts.
      const attempts = previous?.identity===identity ? previous.attempts+1 : 1;
      const {finished_at,notice_key,...activeRecord} = latest;
      return save({...activeRecord,state:'watching',service_recovery:{identity,attempts}});
    }
    return record;
  }
  /** Start a background observation for a collection generation; reuse the observer on re-entry, and cancel the old observation and restart when the generation changes. */
  function start(record, {restart = false} = {}) {
    if (closed || lifetime.aborted || !observable(record) || !canObserve(record.owner)) return;
    const key = keyOf(record.owner,record.run_id);
    const previous = active.get(key);
    if (previous) {
      if (restart || previous.generation !== record.generation) {
        previous.restart = true;
        previous.controller.abort();
      }
      return;
    }
    const controller = new AbortController();
    const requestSignal = AbortSignal.any([lifetime,controller.signal]);
    const observer = {generation:record.generation,controller,restart:false};
    observer.work = Promise.resolve().then(/** Loop-observe the service within the current capture generation; continuously verify task ownership, pause status, and cancellation signals before delivering the final state. */ async () => {
      let current = record, failures = record.observation_failures || 0;
      const agent = await ownerOf(current,requestSignal), context = agent && history(agent.session);
      if (closed || requestSignal.aborted || !canObserve(record.owner)) return;
      if (!agent) throw new Error('Capture owner unavailable');
      if (superseded(current,context) || cancelled(current,context)) {
        await save({...current,state:'settled'});return;
      }
      if (current.state === 'delivered' && !savedObservationTimeout(current)) {
        if (agent && noticeDelivered(agent,current.error && current.notice_key || noticeKey(current,context))) return;
      }
      if (!await allowed(agent,requestSignal)) {await save({...current,state:'paused'});return;}
      const updated=history(agent.session);
      if(superseded(current,updated)||cancelled(current,updated)){await save({...current,state:'settled'});return;}
      let route = current.observation ? '/wait' : '/observe';
      if (savedObservationTimeout(current)) {
        current = await table.update(key, stored => {
          if (stored.generation !== observer.generation || !savedObservationTimeout(stored)) return stored;
          const {error,notice_key,continuation,blocked_at,blocker,...retained} = stored;
          return {...retained,state:'watching'};
        });
        if (current.generation !== observer.generation || current.state !== 'watching') return;
        route = '/observe';
      }
      if (current.error || terminalCapture(current.observation)) {
        current = await recoverService(current,agent,requestSignal);
        if (current?.state!=='watching' || !current.service_recovery) {
          if (current && ['terminal','observer_failed','delivered'].includes(current.state))
            await deliver(current,requestSignal);
          return;
        }
        route = '/observe';
      }
      let backoff = 1000;
      while (!closed && !requestSignal.aborted && canObserve(current.owner)) {
        const latestContext = history(agent.session);
        if (superseded(current,latestContext) || cancelled(current,latestContext)) {
          await save({...current,state:'settled'});
          return;
        }
        const stored = table.get(key);
        if (stored?.generation !== current.generation || stored.state !== 'watching') return;
        let raw;
        try {
          if (current.retained) {
            const owner = await ownerOf(current,requestSignal);
            if (retainedWasCollected(current,history(owner.session))) {
              await save({...current,state:'settled'});
              return;
            }
            if (current.retained.request) {
              const context=history(owner.session);
              if (context.completed || context.taskSeq>current.task_seq) {
                await save({...current,state:'settled'});
                return;
              }
              if (!await allowed(owner,requestSignal)) {await save({...current,state:'paused'});return;}
              try {
                raw = await advanceTrajectory(current.retained,owner,requestSignal);
              } catch(error) {
                if (/Pipeline run is already executing:/.test(error.message))
                  throw new DOMException('Another caller owns this checkpoint','TimeoutError');
                throw error;
              }
              if (raw.checkpoint_busy) throw new DOMException('Another caller owns this checkpoint','TimeoutError');
              const observed = trajectoryObservation(current.retained,raw);
              const prior = current.observation?.tasks?.[0]?.result;
              const next = observed.tasks[0].result;
              // A transport failure can be returned as a resumable checkpoint.
              // Only real advancement resets the consecutive-failure budget.
              if (raw.transient_native_status && !observed.terminal &&
                  !(next.samples_completed > (prior?.samples_completed ?? 0) ||
                    next.episodes_completed > (prior?.episodes_completed ?? 0))) {
                current = {...current, observation: observed};
                throw new Error('Native trajectory stalled at ' + next.samples_completed + '/' +
                  next.samples_total + ' samples: ' + raw.transient_native_status);
              }
              raw = observed;
            } else {
              raw = await observeRetained(current.retained,owner,requestSignal);
              if (raw.retry) throw new DOMException('Retained service temporarily unavailable','TimeoutError');
              raw = retainedObservation(current.retained,raw);
            }
          } else {
            raw = await read(route,{run_id:current.run_id,timeout_seconds:60},requestSignal,current.owner);
          }
          if (raw?.run_id !== current.run_id || !Array.isArray(raw.tasks)) throw Error('Invalid capture observation identity');
        } catch (error) {
          if (closed || requestSignal.aborted || !canObserve(record.owner)) return;
          const transient = retryableObservation(error);
          failures++;
          // A healthy RUNNING response resets this budget. Only consecutive failed reads count.
          if (failures < (transient ? 8 : 3)) {
            current = await save({...current,observation_failures:failures});
            if (current.generation !== observer.generation || current.state !== 'watching') return;
            route = '/observe';
            await delay(backoff,requestSignal);
            backoff = Math.min(30000,backoff * 2);
            continue;
          }
          const diagnostic = 'Observation failed after '+failures+' consecutive reads: '+String(error.message || error);
          current = await save({...current,state:'observer_failed',observation_failures:failures,error:diagnostic});
          if (current.generation !== observer.generation || current.state !== 'observer_failed') return;
          await deliver(current,requestSignal); return;
        }
        if (closed || requestSignal.aborted || !canObserve(record.owner)) return;
        const latest = table.get(key);
        if (latest?.generation !== current.generation || latest.state !== 'watching') return;
        const afterRead = history(agent.session);
        if (superseded(current,afterRead) || cancelled(current,afterRead)) {
          await save({...current,state:'settled'});
          return;
        }
        const recovered = failures > 0;
        if (recovered) current = {...current,observation_failures:0};
        const sceneIds = raw.tasks.map(task => task.failure?.scene_review?.production_acceptance?.scene_id ||
          task.result?.scene_review?.production_acceptance?.scene_id || task.unit?.submitted_program?.program?.scene_id).filter(Boolean);
        current = {...current,observation:compactCaptureObservation(raw,{artifacts}),
          scene_id:sceneIds.length ? JSON.stringify([...new Set(sceneIds)].sort()) : current.scene_id || ''};
        if (terminalCapture(raw)) {
          current = await save({...current,state:raw.state === 'CANCELED' ? 'cancelled' : 'terminal',finished_at:now()});
          if (current.generation !== observer.generation || !['terminal','cancelled'].includes(current.state)) return;
          if (raw.state === 'CANCELED') return;
          current = await recoverService(current,agent,requestSignal);
          if (current?.state==='watching') {
            route = '/observe';
            await delay(1000,requestSignal);
            continue;
          }
          if (current?.state==='terminal') await deliver(current,requestSignal);
          return;
        }
        if (recovered || !current.retained || JSON.stringify(stored.observation) !== JSON.stringify(current.observation)) await save(current);
        if (current.retained && !current.retained.request) await delay(5000,requestSignal);
        route = '/wait';
        backoff = 1000;
        failures = 0;
      }
    }).catch(async error=>{
      if (closed || requestSignal.aborted || !canObserve(record.owner)) return;
      const current = table.get(key);
      const count = (current?.delivery_failures || 0) + 1;
      const canRetry = current?.generation === observer.generation && observable(current);
      if (!canRetry) return;
      // A cold child can wait for the native activation pool or parent restore.
      // Keep the terminal receipt durable and retry delivery, never native capture.
      const transient = retryableObservation(error) || ['ACTIVATION_LIMIT_REACHED','ACTIVATION_CLOSING','CONTINUATION_UNAVAILABLE','DRAINING'].includes(error.code);
      const failed = {...current,delivery_error:String(error.message || error),delivery_failures:count};
      if (!transient) onError(error);
      if (count >= (transient ? 8 : 4)) {
        await save({...failed,state:'blocked',blocked_at:now(),blocker:{
          kind:'infrastructure',reason:'Capture owner or delivery unavailable: '+failed.delivery_error,
        }});
        return;
      }
      await save(failed);
      await delay(Math.min(30000,1000 * 2 ** Math.min(count,5)),requestSignal).catch(()=>{});
      if (!requestSignal.aborted) observer.restart = true;
    }).finally(()=>{
      active.delete(key);
      if (observer.restart) start(table.get(key));
    });
    active.set(key,observer);
  }
  /** Serially register collection submissions for the current session, preserving idempotency relationships and resuming paused observations as needed. */
  async function register(agent, submission, {resume = false, observation, observedAfter} = {}) {
    if (closed) throw Error('Capture tracking is unloading; the submitted task is retained by the service');
    const run = captureRunId(submission.run_id), owner = agent.id;
    const retained = submission.retained;
    if (!/^[A-Za-z0-9_-]+$/.test(owner) || (retained
      ? !(retained.request ? advanceTrajectory : observeRetained) || run !== retained.run_id
      : !/^sf_[A-Za-z0-9_-]+$/.test(run))) throw Error('Capture tracking requires a native session and run identity');
    if (!readOwner) agents.set(owner,agent);
    const key = keyOf(owner,run), previous = registration.get(key) || Promise.resolve();
    const operation = previous.catch(()=>{}).then(/** Create or upgrade the continuation record within the same session run queue, then start the host observer for the corresponding generation. */ async()=>{
      let record = table.get(key);
      const context = history(agent.session);
      const taskSeq = submission.task_seq ?? context.taskSeq;
      const completionSeq = submission.completion_seq ?? (context.completed && !retained ? context.completedSeq : undefined);
      if (completionSeq !== undefined && (!context.completed || completionSeq !== context.completedSeq ||
          taskSeq !== context.taskSeq || context.cancelled.includes(run) ||
          context.pendingCalls.some(call=>call.id===submission.call_id && call.seq<=completionSeq))) {
        return {run_id:run,watch:{background:true,accepted:false,state:'settled'}};
      }
      const submittedRetry = submission.retry && submission.call_id && record?.generation !== submission.call_id;
      // A retry from outside this host can leave a delivered record behind.
      // Only a service read begun after settlement may reopen that record.
      const observedRetry = resume && pendingRunObservation(observation) &&
        ['terminal','delivered'].includes(record?.state) && record.task_seq === taskSeq &&
        (record.finished_at ?? record.submitted_at) < observedAfter;
      if (!record || submittedRetry || observedRetry) {
        const generation = submittedRetry ? submission.call_id :
          observedRetry ? record.generation + ':resume:' + observedAfter : submission.call_id || run;
        record = await save({owner,run_id:run,generation,task_seq:taskSeq,state:'watching',
          ...(completionSeq !== undefined && {completion_seq:completionSeq}),
          submitted_at:submission.submitted_at || now(),...(retained ? {retained} : {}),...(observation ? {observation} : {})}, {replace:!!record});
      }
      if (superseded(record,context) || cancelled(record,context))
        return {run_id:run,watch:{background:true,accepted:false,state:'settled'}};
      const restart = resume && (['paused','observer_failed'].includes(record.state) || record.error && record.state === 'delivered');
      if (restart) {
        const {error,notice_key,observation_failures,delivery_error,delivery_failures,...retained} = record;
        record = await save({...retained,state:'watching'}, {replace:true});
      }
      if (record.state === 'delivered' && !savedObservationTimeout(record) &&
          !noticeDelivered(agent,record.error && record.notice_key || noticeKey(record,history(agent.session)))) {
        record = await save({...record,state:'terminal'});
      }
      if (savedObservationTimeout(record) || ['watching','terminal','observer_failed'].includes(record.state)) start(record,{restart});
      return receipt(record);
    });
    registration.set(key,operation);
    try {return await operation;} finally {if(registration.get(key)===operation)registration.delete(key);}
  }
  async function wait(agent, run, observation, {observedAfter = now()} = {}) {
    if (observation?.run_id !== captureRunId(run)) throw new Error('Invalid background wait identity');
    if (!pendingRunObservation(observation)) return observation;
    const registered = await register(agent,{run_id:observation.run_id},{resume:true,observation,observedAfter});
    return {...observation,...registered};
  }

  // Only host-owned waits with a live observer for the current task can park a turn.
  function hasPendingWait(agent) {
    const context = history(agent.session);
    if (closed || !canObserve(agent.id) || context.interrupted) return false;
    const waits = context.completed ? context.lateWaits.map(row=>row.run_id)
      : [...context.waits,...context.retained.filter(row=>row.state==='pending').map(row=>row.run_id)];
    return waits.some(run=>{
      const key = keyOf(agent.id,run), row = table.get(key);
      return (row?.state === 'watching' || row?.retained && ['terminal','observer_failed'].includes(row.state) ||
        retryService && row?.state === 'terminal' && recoverableServiceTask(row.observation)) &&
        row.task_seq === context.taskSeq && !superseded(row,context) &&
        active.get(key)?.generation === row.generation;
    });
  }
  /** A registered native job remains owned while a child is cold. */
  function pendingOwner(owner) {
    return !closed && canObserve(owner) && records(owner).some(row => observable(row) && row.state !== 'delivered' &&
      active.get(keyOf(owner,row.run_id))?.generation === row.generation);
  }
  function retainedWasCollected(record,context) {
    return record.retained && context?.retained.some(row=>row.run_id===record.run_id &&
      (row.state==='completed' || row.request && row.state==='failed' && row.seq>record.retained.seq));
  }
  async function reconcileRetained(agent,context=history(agent.session)) {
    if (closed || context.interrupted || context.completed || !canObserve(agent.id)) return;
    const accepted = [];
    for (const row of context.retained) {
      if (!(row.request ? advanceTrajectory : observeRetained)) continue;
      const key = keyOf(agent.id,row.run_id), stored = table.get(key);
      if (row.state !== 'pending') {
        if (stored && stored.state !== 'settled' && retainedWasCollected(stored,context)) {
          await save({...stored,state:'settled'}, {replace:true});
          active.get(key)?.controller.abort();
        }
      } else {
        if (stored?.state==='watching' && stored.task_seq===context.taskSeq) start(stored);
        // A poll can arrive while the host owns the checkpoint. Its newer event
        // sequence does not reopen a successful route or retry a later failure.
        const retry=row.request && stored && ['delivered','settled','observer_failed'].includes(stored.state) &&
          stored.observation?.state!=='SUCCEEDED' && row.seq>(stored.retained.seq ?? 0) &&
          (!stored.finished_at || !row.submitted_at || row.submitted_at>=stored.finished_at);
        if (!stored || retry || context.activeTurn && stored.state==='paused') {
          const result = await register(agent,{...row,retained:row,...(retry && {retry:true,call_id:String(row.seq)})},
            {resume:stored?.state==='paused'});
          if (result.watch?.accepted) accepted.push(row.run_id);
        }
      }
    }
    if (!accepted.length || !hasPendingWait(agent)) return;
    return createMessage({
      source:{kind:'benchforge/capture-watch-start',form:'notice'},
      content:[{type:'text',text:'The host accepted background tracking for ' + JSON.stringify(accepted) +
        '. It will deliver terminal receipts here. Continue independent work or finish this turn while waiting. ' +
        'Avoid shell sleeps, duplicate submissions and manual polling of these handles. Only a successful receipt establishes completion.'}],
    });
  }
  // An accepted background wait may have no capture submission, or predate the latest one.
  // A durable watching row alone cannot park a turn. Reattach its original generation first.
  async function reconcileWaits(agent, context, signal) {
    if (context.interrupted || context.completed || !canObserve(agent.id)) return;
    for (const run of context.waits) {
      signal.throwIfAborted();
      if (context.cancelled.includes(run)) continue;
      const row = table.get(keyOf(agent.id,run));
      if (!row) {
        const submission = context.captures.find(item=>item.run_id===run);
        await register(agent,submission || {run_id:run,task_seq:context.taskSeq});
      } else if (row.task_seq===context.taskSeq && ['watching','terminal','observer_failed'].includes(row.state)) {
        start(row);
      }
    }
  }
  /** Coordinate continuation records from the latest native collection events, restoring only runs still belonging to the current task. */
  async function reconcile(agent, {recover = false,signal:turnSignal} = {}) {
    const signal=turnSignal?AbortSignal.any([lifetime,turnSignal]):lifetime;
    signal.throwIfAborted();
    const context = history(agent.session);
    if (!canObserve(agent.id) || context.interrupted || recover && !context.production) return;
    if (context.completed) {
      for (const wait of context.lateWaits) {
        signal.throwIfAborted();
        await register(agent,wait);
      }
      return;
    }
    await reconcileRetained(agent,context);
    await reconcileWaits(agent,context,signal);
    const latest = context.captures.at(-1);
    if (!latest) return;
    if (waitingForCapture(agent) || currentBudget(agent)) return;
    const review = await currentReview(agent,signal);
    signal.throwIfAborted();
    if (review===reviewUnavailable) return;
    const updated=history(agent.session);
    if(updated.interrupted||updated.completed||updated.taskSeq!==context.taskSeq)return;
    const submitted = updated.captures.at(-1);
    if (submitted && (updated.production || submitted.turn === updated.turn)) {
      await register(agent,submitted,{resume:updated.activeTurn && !suspendedReview(review) &&
        table.get(keyOf(agent.id,submitted.run_id))?.state === 'paused'});
    }
  }
  /** Verify the latest collection and review status before session stop, registering background waits that must still be held by the host. */
  async function stopping({agent,signal:turnSignal}) {
    const signal=turnSignal?AbortSignal.any([lifetime,turnSignal]):lifetime;
    signal.throwIfAborted();
    const context = history(agent.session);
    if (!canObserve(agent.id) || context.interrupted || !context.activeTurn) return;
    if (context.completed) return reconcile(agent,{signal:turnSignal});
    await reconcileRetained(agent,context);
    await reconcileWaits(agent,context,signal);
    if (hasPendingWait(agent)) return;
    const latest = context.captures.at(-1);
    if (!latest || latest.turn !== context.turn && !context.production) return;
    if (waitingForCapture(agent) || currentBudget(agent)) return;
    const review = await currentReview(agent,signal);
    signal.throwIfAborted();
    if (review===reviewUnavailable) return;
    const updated=history(agent.session);
    if(updated.interrupted||updated.completed||updated.taskSeq!==context.taskSeq)return;
    if (suspendedReview(review)||review?.state==='waiting_user') return;
    await register(agent,latest);
    const record = table.get(keyOf(agent.id,latest.run_id));
    if (record.error || ['watching','paused','blocked','cancelled'].includes(record.state) || exhaustedBudget(record, updated)) return;
    // A saved failure still requires repair after a notification has been read.
    // Successful production captures require the pipeline's next stage receipt.
    if (!captureFailure(record.observation) && (!context.production || context.workflowSeq > latest.seq)) return;
    // Count unsuccessful final responses, not tool calls. A diagnostic or shell
    // command is allowed during repair, but cannot buy unlimited new retries.
    const progress = `${record.generation}:${context.workflowSeq}`;
    const count = record.continuation?.progress === progress ? record.continuation.attempts : 0;
    const key = `capture-stop:${agent.id}:${latest.run_id}:${progress}:${count}`;
    if ([...(agent.inbox?.nextStep || []),...(agent.inbox?.nextTurn || [])].some(message=>message.source?.noticeKey===key)) return;
    // Do not count the same queued reminder twice before the model reads it.
    if ([...(agent.inbox?.nextStep || []),...(agent.inbox?.nextTurn || [])].some(message=>message.source?.noticeKey===record.continuation?.notice)) return;
    const continuation = {progress,attempts:count+1,notice:key};
    await save({...record,continuation});
    signal.throwIfAborted();
    if (count >= 2) {
      const reason='Execution stalled: three consecutive finalizations without new data collection submissions or subsequent stage receipts. Preserve failure evidence and stop automatic prompting; the task is incomplete and can be resubmitted after fixes.';
      await save({...record,continuation,state:'blocked',blocked_at:now(),blocker:{kind:'execution',reason,event_seq:context.activitySeq}});
      signal.throwIfAborted();
      agent.steer(createMessage({source:{kind:'benchforge/capture-watch',noticeKey:key+':blocked',form:'notice',summary:reason,
        capture:{run_id:record.run_id,state:'blocked',failed:true,blocked:true}},content:[{type:'text',text:
        reason+'Clearly inform the user that the task is incomplete and specify actual missing items; do not claim successful delivery.'}]}));
      return;
    }
    agent.steer(createMessage({source:{kind:'benchforge/capture-continuation',noticeKey:key,form:'notice',summary:'Collection or production incomplete; continue fixing.'},content:[{type:'text',text:
      `Collecting results for ${record.run_id} yielded no changes. For a complete list of missing items, see benchforge_scene_status(run_id="${record.run_id}",detail=true).`+
      'Continue necessary checks and fixes, and submit newly collected data or advance passed stages; do not lower hard requirements. If genuinely blocked, save specific evidence and explain. Repeated progress updates and empty commands do not count as progress.'}]}));
  }
  /** Allow specific blocking conditions and evidence only for collection records already ended in this session, avoiding abandonment of running tasks. */
  async function block(agent, {run_id,reason,missing_condition,evidence,kind}) {
    const record = table.get(keyOf(agent.id,captureRunId(run_id)));
    if (!record || !terminalCapture(record.observation) || record.observation.state === 'CANCELED') throw Error('Only a settled task owned by this session can record a blocker; active work remains tracked');
    if (![reason,missing_condition].every(value=>typeof value==='string'&&value.trim().length>=12)) throw Error('Describe the specific blocker and the concrete missing condition');
    if (!Array.isArray(evidence) || !evidence.length) throw Error('A blocker requires saved evidence');
    const folder = await fs.realpath(artifacts);
    for (const file of evidence) {
      const resolved = await fs.realpath(file), relative = path.relative(folder,resolved);
      if (relative.startsWith('..') || path.isAbsolute(relative) || !relative.startsWith(record.run_id+'.') || !(await fs.stat(resolved)).isFile())
        throw Error('Blocker evidence must belong to this service capture. Use the original_source_path returned by benchforge_scene_evidence when copying a file. For an accepted scene with missing S3 evidence, resume benchforge_pipeline_run with the collection bindings.');
    }
    if (kind === 'no_progress') {
      const previous = records(agent.id).filter(row=>row.run_id!==record.run_id &&
        row.scene_id===record.scene_id && row.task_seq===record.task_seq && row.submitted_at<record.submitted_at)
        .sort((a,b)=>b.submitted_at-a.submitted_at)[0];
      if (!record.scene_id || !previous || !repeatedRepairFailure(previous.observation,record.observation))
        throw Error('Two consecutive captures of this scene must document the same unresolved failure or retain the same repair baseline');
    } else if (kind === 'external') {
      if (!record.error && !(record.observation.tasks || []).some(task=>task.failure && !task.failure.scene_review))
        throw Error('A repairable scene-quality failure is not evidence of an external blocker; repair it or document consecutive unchanged failures');
    } else throw Error('Blocker kind must be external or no_progress');
    await save({...record,state:'blocked',blocker:{kind,reason,missing_condition,evidence},blocked_at:now()});
    return {run_id:record.run_id,state:'blocked',reason,missing_condition,evidence,accepted:false};
  }
  /** Restart background observation for all still-observable persistent records after host reload. */
  function restore() {
    for (const [,record] of table.entries()) if (observable(record)) start(record);
  }
  /** Rebind recovered Agents and start their unsettled collection observations. */
  async function resume(agent) {
    if (!canObserve(agent.id)) return;
    if (!readOwner) agents.set(agent.id,agent);
    const context = history(agent.session);
    await reconcileRetained(agent,context);
    await reconcileWaits(agent,context,lifetime);
    for (const record of records(agent.id)) {
      if (observable(record)) start(record);
    }
  }
  /** Continuously wait for all registering and observing collection operations to settle. */
  async function settled() {
    while (registration.size || active.size)
      await Promise.allSettled([...registration.values(),...[...active.values()].map(observer=>observer.work)]);
  }
  /** Prohibit new observations, cancel the entire continuation lifetime, and wait for held tasks to exit. */
  async function dispose() {closed = true;lifecycle.abort();await settled();}
  return {register,wait,hasPendingWait,reconcile,reconcileRetained,stopping,block,restore,resume,dispose,settled,records,waitingForCapture,currentBudget,pendingOwner};
}
