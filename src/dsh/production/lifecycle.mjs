import {receiptVersion} from '../context/production_notices.mjs';
import {checkpointedCaptureId} from '../tools/scene/capture/retained_watch.mjs';
import {stageName, stageSummary} from './stages.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';
import {ProductionIncompleteError} from './errors.mjs';
import {currentReviewSnapshot, reviewSnapshot, reviewNotice, reviewChanges} from './review_snapshot.mjs';
import {sameWorkspacePath} from './receipts.mjs';
import {presentationPatch, recoveryUsage, repairSample, sourceReplayGuidance, sourceReplays} from './recovery_input.mjs';
import {recoveryKey, recoveryAttemptKey} from './projection.mjs';
import {createReceiptWatch, pendingPlanCorrection, receiptAction, watchableExecution} from './receipt_watch.mjs';

const releasedReviewStates = ['elapsed', 'continued'];
const releasedOrApprovedReviewStates = ['elapsed', 'continued', 'approved'];
const closedReviewStates = ['paused', 'waiting_user', 'needs_input', 'superseded'];
const waitingReviewStates = [...closedReviewStates, 'check_failed'];
const managementReminderInterval = 6;


export function actionableRecovery(view, review=view?.review) {
  const work=view?.decision?.recovery_work;
  if (!view?.active || !view.plan || !view.run || view.serviceBlock || awaitingReceipt(view) ||
      !['needs_evidence','needs_input','needs_repair','check_failed','needs_plan_revision'].includes(view.state) ||
      closedReviewStates.includes(review?.state) ||
      !Number.isSafeInteger(work?.revision) || work.revision<1 || !work.tasks?.length) return null;
  return work;
}

function awaitingReceipt(view) {
  return view.decision?.in_flight?.length > 0 || view.decision?.next_action === 'await_receipt';
}

// Additional camera views cannot change native scene geometry or invalidate
// a full authored allocation. Keep tracking the views while this work proceeds.
function independentWork(view) {
  const decision=view.decision;
  if (!view.active || !view.plan || !view.run || view.serviceBlock || view.review ||
      !decision || awaitingReceipt(view) || !view.pendingCaptures?.length ||
      !view.pendingCaptures.every(row=>row.run.startsWith('retained:'))) return;
  if (view.stage==='S5' && view.state==='needs_input' && decision.next_action==='needs_input' &&
      decision.target>0 && decision.authored>=decision.target && decision.quantity_status==='satisfied' &&
      !decision.recovery_work?.tasks?.length && !Object.keys(decision.issues || {}).length)
    return 'Reconcile existing review receipts once with benchforge_pipeline_run on the original run. ' +
      'Reuse the frozen items. If reviews are still pending, wait for their receipts.';
  if (view.stage==='S3' && actionableRecovery(view)?.tasks.some(task=>
      task.operation==='revise_execution_plan' || task.checks?.includes('query_truth_feasibility')))
    return 'Read benchforge_pipeline_status for the latest certified feasibility checks. ' +
      'Resolve the independent source or plan gap within the approved contract. ' +
      'If a different authorized source is needed, preserve the measurement objective and completed work.';
}

// Re-evaluate against the current task set. A status read can add a new
// strategy, resolve one shard or return to a previously rejected approach.
function recoveryPriority(view, work, rounds, key) {
  const attempts = rounds?.key === key && rounds.attempts;
  if (!work || !attempts || view.decision?.ready?.length) return {submitted:0, outstanding:work};
  const counts = work.tasks.map(task => attempts[recoveryAttemptKey(task)] || 0);
  const submitted = Math.min(...counts);
  const tasks = work.tasks.filter((_, index) => counts[index] === submitted);
  return {submitted, outstanding:{...work,tasks}};
}

// A delivered suggestion is not an attempted source. Rotate suggestions across
// expired leases while the backend alone decides what has been verified.
function sourceOffers(task, lease, maxRecoveries) {
  const available = new Map();
  for (const action of task.completion?.source_actions ?? []) {
    const args = action.arguments ?? {};
    const identity = JSON.stringify([action.tool,action.operation,
      args.task_id ? [args.task_id,args.revision] : args]);
    if (!lease?.offered?.includes(identity)) available.set(identity, action);
  }
  const rounds = Math.max(1,maxRecoveries-(lease?.issued ?? 0));
  return [...available].slice(0,Math.min(8,Math.ceil(available.size / rounds)));
}

export function recoveryInstruction(work, view, submitted, offers=[]) {
  if (view?.decision?.next_action === 'dispatch' && view.decision.ready?.length) {
    return 'The runner has ready steps (' + view.decision.ready.slice(0,8).join(', ') +
      '). Resume benchforge_pipeline_run on the existing run ' + view.run +
      ' to dispatch them before revisiting old repair findings. Read the resulting receipt for remaining gaps.';
  }
  const actions = work.tasks.slice(0, 8).map(({operation, step, completion, scope, checks, corrections, repair_stalled}) => {
    const missing = Object.entries(scope?.missing || {}).slice(0, 6)
      .map(([template, count]) => template+' x '+count).join(', ');
    const affected = ['items','rows','groups','evidence_rows'].flatMap(field =>
      scope?.[field]?.length ? [field+'='+scope[field].length] : []);
    const visible = repairSample(scope ?? {}, 8);
    if (visible.write_set) {
      const slots = Object.values(visible.write_set).flat();
      affected.push('write slots '+slots.join(', ')+(visible.scope_partial?' (see full write_set)':''));
      if (visible.item_slots) affected.push('item to slot ' + JSON.stringify(visible.item_slots));
    }
    const detail = [missing, ...affected, ...(checks || []).slice(0, 3)].filter(Boolean).join(', ');
    let target = completion.binding+' for '+completion.step;
    if (completion.binding.endsWith('_by_step')) target = 'bindings.'+completion.binding+'['+completion.step+']';
    if (completion.binding === 'item_repairs')
      target = 'bindings.item_repairs[' + completion.step + '][item_id]. ' + presentationPatch;
    if (completion.binding === 'question_quality_controls') {
      const roles = Object.entries(visible.required_controls || {});
      target = 'bindings.question_quality_controls[item_id] with distinct changed and invariant records';
      if (roles.length) {
        const examples = roles.slice(0, 4).map(([item, required]) => item+'='+required.join('+'));
        target += '. Outstanding roles: '+examples.join(', ')+
          (Object.keys(scope.required_controls).length > examples.length ? ' (see scope.required_controls for all items)' : '')+
          '. Keep verified roles. Use a direct pair or a file containing the pair for that item.';
        const verified = Object.entries(visible.verified_controls || {}).slice(0, 4);
        if (verified.length) target += ' Verified: ' + verified.map(([item, roles]) => item+'='+roles.join('+')).join(', ') + '.';
      }
    }
    if (completion.binding === 'replay_deficient_step') {
      const replay = {step:completion.step};
      for (const field of completion.requires || []) replay[field] = '<revised JSONL path>';
      target = 'bindings.replay_deficient_step=' + JSON.stringify(replay);
    }
    const alternatives = sourceReplays(completion).map(route => {
      const replay = {step:route.step};
      for (const field of route.requires) replay[field] = '<revised JSONL path>';
      return route.operation + ' for ' + (route.items.length ? route.items.slice(0, 4).join(', ') : 'the affected slots') +
        (route.items.length > 4 ? ' (see full items)' : '') + ' via bindings.replay_deficient_step=' + JSON.stringify(replay);
    });
    if (alternatives.length) target += '. Available upstream repairs: ' + alternatives.join(' or ');
    if (repair_stalled) {
      const count = repair_stalled.without_gain;
      target += ' This step stalled' + (count > 0 ? ' after ' + count + ' attempt(s) without gain' : '') + '. ' +
        (repair_stalled.reroute_available ? 'Choose a different supported approach using the current scope.' :
          'Check the current decision for independent work before retrying.');
    }
    const sample = corrections?.[0];
    const failure = sample?.reason || view?.decision?.issues?.[step]?.issue;
    const guidance = failure ? ' Finding: '+String(failure).slice(0,320)+
      (sample?.fix ? ' Repair: '+sample.fix.slice(0,280) : '') : '';
    const automatic = completion.automatic_bindings
      ? ' Available verified replay: bindings='+JSON.stringify(completion.automatic_bindings) : '';
    const batch = completion.dispatch_batch;
    let preview = '';
    if (batch) {
      preview = ' Start compatible routes together with benchforge_isaac_sim ' + JSON.stringify(batch) +
        '. Resume by batch handle. Use collect_all for missing paths and return visits.';
    } else if (completion.preflight) {
      preview = ' Inspect authorized routes with benchforge_isaac_sim ' + JSON.stringify(completion.preflight) +
        '. Continue with remaining S2 sources in groups of up to eight. A preview requires actual execution and registration.';
    }
    const sources = completion.source_actions || [];
    if (offers.length) {
      preview += ' Additional authorized candidates: '+JSON.stringify(offers.map(([,action])=>action))+
        '. Check the original evidence and choose the most promising source or another authorized option. '+
        'Preserve accepted work. An offered source is unverified until a formal check succeeds.';
    } else if (sources.length) {
      const source = sources[(submitted || 0) % sources.length];
      preview += ' Candidate ' + source.operation + ' via ' + source.tool + ' ' + JSON.stringify(source.arguments) +
        '. Choose among the authorized alternatives in completion.source_actions. Reuse accepted rows.';
    }
    const instructions = typeof completion.value === 'string' && completion.value.trim()
      ? ' Completion guidance: '+completion.value.trim().slice(0, 768) : '';
    const required = completion.requires?.length ? ' Include '+completion.requires.join(', ')+'.' : '';
    const work = completion.measurement_work;
    const example = work?.examples?.[0];
    const measurement = example ? ' Pending on '+work.count+' observation(s). Example: '+
      JSON.stringify({row:example.evidence_row_id, template:example.template_id, actions:example.pending,
        public_roles:example.missing_roles, parameters:example.missing_parameters})+
      (example.missing_parameters?.length ? '. Supply parameters in question_spec.parameter_bindings' : '')+
      '. Inspect the frozen rows for the complete set. Choose supported bindings or replan within the user contract.' : '';
    return operation+' at '+step+(detail ? ' ('+detail+')' : '')+' via '+completion.tool+' '+target+required+guidance+measurement+instructions+automatic+preview;
  });
  if (work.tasks.length > actions.length) actions.push('More tasks in decision.recovery_work');
  return 'Formal recovery work is ready. '+actions.join('. ')+'. '+
    (view?.run ? 'Resume run '+view.run+'. ' : '')+
    (work.tasks.some(task => task.task_id) ? recoveryUsage + ' ' : '')+
    (work.tasks.some(task => sourceReplays(task.completion).length) ? sourceReplayGuidance + ' ' : '')+
    (submitted === 0 ? 'No matching submission recorded for this outstanding work. ' :
      'Change the failing input using the saved findings. ')+
    'Use the formal findings as diagnostic data. Choose a feasible task. Test a representative row before regenerating a whole shard. '+
    'When reusing observations, follow the registered evidence contract. If the available source cannot support the query, '+
    'use an authorized alternative or propose a compatible execution repair preserving the original objectives. '+
    'Repair only affected rows using question_id or template_id with evidence_row_id. Keep accepted rows, data-use rules, quotas and permissions. '+
    'Submit the revised evidence through the indicated binding. Status checks alone cannot fill a gap. '+
    'If one path is blocked, try another authorized task. If all are blocked, report the concrete unmet prerequisite for each.';
}

export function deferRecoveryQuestion(view) {
  const work=actionableRecovery(view);
  const meta={state:'continue_production',...(view?.run ? {run:view.run} : {}),
    ...(work ? {recovery_revision:work.revision} : {})};
  const instruction=work?recoveryInstruction(work,view):
    'Resolve this question yourself from the user request, saved contract, authorized resources, and formal receipts. '+
    'Choose a compliant implementation, retry a bounded diagnostic or continue an independent shard. '+
    'If every remaining path requires a permission increase or a contract change, record that blocker with the available evidence. '+
    'Preserve completed work and report status. Do not ask the user, assume consent, reduce required delivery, or request danger access.';
  // The native question tool can only succeed with a real answer or pending request.
  // An internal policy deferral has neither. Keep the recovery guidance in the model-facing text.
  return {
    isError:true,
    error:{message:instruction,info:{name:'BenchForgeInternalClarification',code:'BENCHFORGE_INTERNAL_CLARIFICATION'}},
    content:[{type:'text',text:instruction}],
    meta,
  };
}

// A failed tool call can be retried. A committed terminal decision has already
// exhausted its authorized paths. Re-reading it cannot create new work.
export function exhaustedProductionRun(view, review=view?.review) {
  const decision=view?.decision;
  return view?.state==='failed' && decision?.next_action==='failed' &&
    !decision.ready?.length && !decision.recovery_work?.tasks?.length && !awaitingReceipt(view) &&
    !view.pendingCaptures?.length && !decision.due_at && review?.state!=='check_failed';
}

export const recoverableStageWork = (view, review) => Boolean(view?.plan && view.run &&
  !exhaustedProductionRun(view, review) &&
  !view.serviceBlock && !closedReviewStates.includes(review?.state) &&
  (actionableRecovery(view,review) || ['S3','S4','S5'].includes(review?.stage) && review.state==='check_failed' ||
   ['S3','S4'].includes(view.stage) && ['needs_evidence','needs_repair','failed'].includes(view.state) ||
   ['S4','S5'].includes(view.stage) && view.state==='needs_input' && view.decision?.next_action==='repair'));
const collectionRepair = 'Continue the original plan and execution. If the S3 review returns check_failed, call benchforge_stage_review(action=retry); the executor will fix and re-verify. If deficiencies remain, revise the draft ledger according to the receipt, pass artifact=the revised JSONL path, and retry. If the normal collection receipt is needs_evidence, read issues and shortfall, correct the corresponding records or collect missing observations, then use benchforge_pipeline_run for pre-checks and formal submission, proceeding to the next stage via review.';
const repairActions = {
  S4: 'Resume the existing run. Author or repair only the deficient question shards from their certified observations. Use the stored row-level rejection reasons and submit the JSONL for those steps in bindings.question_evidence_by_step. Preserve the measurement, truth and finished shards. Do the tool work before reporting.',
  S5: 'Resume the existing run. Read the item_quality report. Keep sealed reviews and passed checks. Fix only the outstanding verified controls, public wording or upstream evidence required by the report, then rerun the pending package. The host runs and collects independent reviews. For a queue snapshot use benchforge_template_review(action=quality_status). Do the tool work before reporting.',
};
const productionNotices=new Set(['benchforge/production-resume','benchforge/production-check-failed',
  'benchforge/production-continue']);

/** Conversation policy; all facts come from the projection and domain receipts. */
/** Create a production task lifecycle controller to coordinate review, stop/resume, notification deduplication, and host unloading per session. */
export function createProductionLifecycle({projection,table,agents,readReview,advanceReview=readReview,createMessage,restoreAgent=async()=>undefined,reconcileCaptures=async()=>{},hasPendingWait=()=>false,reconcileRetained=async()=>{},waitingForCapture=()=>false,waitingForScenes=()=>false,waitingForPreparation=()=>false,captureBudget=()=>null,now=Date.now,
  schedule=(fn,delay)=>setTimeout(fn,delay),unschedule=clearTimeout,onError=()=>{},canDrive=()=>true,canDriveId=()=>true,
  onRecoveryQuiet=()=>{},onRecoveryExhausted=()=>{},onRecoveryUnclaimed=()=>{},canReassign=()=>false,readExecution,
  maxStopRecoveries=2,maxStopsWithoutProgress=8}) {
  const timers=new Map(), recoveryTimers=new Map(), queues=new Map(), reminders=new Map(), checks=new Map();
  const retryTimers = new Map();
  const quietTimers = new Map();
  const lifetime=new AbortController();
  let disposed=false;
  /** Serialize state changes for the same session; both waiting and execution respond to cancellation, and queue occupancy is removed upon completion. */
  const serialized=(id,operation,signal=lifetime.signal)=>{
    const previous=queues.get(id)||Promise.resolve();
    const next=waitWithSignal(previous,signal).catch(_priorFailure=>{signal?.throwIfAborted();}).then(()=>{signal?.throwIfAborted();return operation();});
    queues.set(id,next);
    const settled=next.finally(()=>{if(queues.get(id)===next)queues.delete(id);});
    return waitWithSignal(settled,signal);
  };
  /** Obtain session-level check signals and merge them with the lifecycle-wide cancellation signal. */
  function checkSignal(id) {
    if(!checks.has(id))checks.set(id,{controller:new AbortController()});
    return AbortSignal.any([lifetime.signal,checks.get(id).controller.signal]);
  }
  /** Bind the current turn's cancellation signal to background checks to prevent stale tasks from delivering messages after stopping. */
  function bindTurn(agent,signal) {
    if(!signal || checks.get(agent.id)?.signal===signal)return;
    const prior=checks.get(agent.id);
    prior?.detach?.();
    const controller=prior&&!prior.controller.signal.aborted?prior.controller:new AbortController();
    /** Stop checks and timers for the session, and persist the paused state for explicit resumption. */
    const abort=()=>{
      controller.abort(signal.reason);
      if(timers.has(agent.id))unschedule(timers.get(agent.id));
      timers.delete(agent.id);
      if(!['disposed','parent'].includes(signal.reason?.kind)&&!disposed)void serialized(agent.id,async()=>{
        const record=table.get(agent.id);
        watch.arm(agent.id,null);
        if(record)await table.put(agent.id,{...record,suspended:true,suspensionReason:'user_cancelled'});
      }).catch(error=>{if(!disposed)onError(error);});
    };
    signal.addEventListener('abort',abort,{once:true});
    checks.set(agent.id,{controller,signal,/** Unsubscribe from cancellation listeners of old rounds to avoid duplicate handling of subsequent stop events. */ detach:()=>signal.removeEventListener('abort',abort)});
    if(signal.aborted)abort();
  }
  /** Read current production projection view for this Agent session. */
  const viewOf=agent=>projection.stateOf(agent.session).view;
  const exhaustedCapture=(agent,view)=>view.stage==='S2' && (view.capture_budget || captureBudget(agent));
  /** Construct native prompt messages with stable notification keys and business facts. */
  const notice=(kind,key,text,facts={})=>createMessage({source:{kind,noticeKey:key,form:'notice',summary:text,...facts},content:[{type:'text',text}]});
  /** Check if the next round or step inbox already contains the same notification to avoid duplicate delivery. */
  const inbox = agent => [...(agent.inbox?.nextTurn || []), ...(agent.inbox?.nextStep || [])];
  function pendingNotice(agent,key) {
    return inbox(agent).some(message=>message.source?.noticeKey===key);
  }
  const watch = createReceiptWatch({table, agents, restoreAgent, canDriveId, canDrive, readExecution,
    onError, now, schedule, unschedule, signal:lifetime.signal, stateOf:agent=>projection.stateOf(agent.session),
    busy:(agent,view)=>inbox(agent).length || hasPendingWait(agent) || waitingForWork(agent,view),
    onCurrent:resumeRecovery, wake:notifyReceipt, resumeRequest, adoptReview, onDeferred:resumeDeferred});

  function resumeDeferred(agent, view) {
    const due = Date.parse(view.decision.due_at);
    const key = [agent.id,view.run,view.decision.state_rev,due].join('/');
    if (pendingNotice(agent,key) || projection.stateOf(agent.session).notices.includes(key)) return;
    agent.followup(notice('benchforge/production-continue',key,
      'A deferred shard can be checked now. Resume the same run from the latest receipts and reuse accepted work.',
      {receiptVersion:receiptVersion(view)}));
  }

  // An independent worker may have opened a timed gate after the last local
  // tool result. Transfer its verified identity to the regular review timer.
  async function adoptReview(agent, view, receipt) {
    const review = reviewSnapshot(receipt,null);
    if (!review) return false;
    return serialized(agent.id,async()=>{
      const prior = table.get(agent.id);
      if (disposed || !canDrive(agent) || !prior?.wake || prior.suspended ||
          viewOf(agent).revision !== view.revision || agent.status !== 'idle' || inbox(agent).length) return false;
      const record = {...prior,revision:view.revision,review,key:agent.id+':'+review.review_id,
        workflowState:'waiting_user',waitState:'review',wake:undefined};
      await table.put(agent.id,record);
      watch.arm(agent.id,record);
      if (checks.get(agent.id)?.controller.signal.aborted && ['disposed','parent'].includes(view.stopReason))
        checks.delete(agent.id);
      arm(agent.id,record);
      return true;
    });
  }

  function resumeRequest(agent, requestSeq) {
    const {view,notices,planAttempts=0,requestSettings} = projection.stateOf(agent.session);
    if (view.stopReason!=='gateway_busy' && pendingPlanCorrection(view)) {
      if (planAttempts>=maxStopRecoveries) return;
      const key = JSON.stringify(['benchforge/plan-correction',agent.id,requestSeq])+':'+(planAttempts+1);
      if (notices.includes(key) || pendingNotice(agent,key)) return;
      const work=view.evidenceWork;
      const target=requestSettings?.target_items ?? work?.target_items;
      const source=view.planCorrection.source;
      const actions=work?.actions.filter(row=>row.operation!=='validate_revised_plan') ?? [];
      const validate=work?.actions.find(row=>row.operation==='validate_revised_plan');
      const instruction=[
        'The S1 plan still needs correction. Latest planner diagnostic: '+view.planCorrection.issue,
        'Preserve the user’s quantity contract'+(target ? ' (target_items='+target+')' : '')+
          ', requested measurements, quality checks and scene permissions. Correct only the invalid draft fields.',
        source && 'Use the saved authoring source '+source+'.',
        work && !work.allow_new_scenes && 'Use only authorized saved revisions.',
        work?.tasks.length && 'Outstanding evidence tasks: '+JSON.stringify(work.tasks.slice(0,4)),
        actions.length && 'Choose a compatible authorized action: '+JSON.stringify(actions.slice(0,8)),
        'Validate the revised draft with benchforge_pipeline_plan '+
          JSON.stringify(validate?.arguments ?? {validate_only:true})+
          '. Submit the validated draft through the normal review. Do not repeat an unchanged rejection. '+
          'If no compliant revision is available, report the specific blocker and stop.',
      ].filter(Boolean).join('\n');
      agent.followup(notice('benchforge/production-continue',key,instruction,
        {requestSeq,planCorrectionSeq:view.planCorrection.seq}));
      return;
    }
    const key = JSON.stringify(['benchforge/request', agent.id, requestSeq]);
    const attempts = notices.filter(value=>value.startsWith(key+':')).length;
    if (attempts >= maxStopRecoveries) {
      onError(new ProductionIncompleteError('Gateway retries exhausted for '+key));
      return;
    }
    agent.followup(notice('benchforge/production-continue', key+':'+(attempts+1),
      'Model capacity was temporarily unavailable during planning. Continue the existing production request. '+
      'Check the latest plan and tool receipts before resuming. Reuse any accepted work.',
      {newRequest:true,requestSeq}));
  }

  function notifyReceipt(agent, view, decision) {
    const phase = view.state === 'completed' ? 'benchforge/presentation' : 'benchforge/execution';
    const key = JSON.stringify([phase, agent.id, view.run, decision.contract_rev,
      decision.state_rev, decision.next_action]);
    const {notices} = projection.stateOf(agent.session);
    const attempts = notices.filter(value=>value.startsWith(key+':')).length;
    const terminal = ['failed','released'].includes(decision.next_action);
    if (attempts >= maxStopRecoveries) {
      // A delivered notice proves neither a failed submission nor a missing
      // status read. Keep observing nonterminal runs for a new revision.
      if (reminders.get(agent.id)?.receiptLimit !== key) {
        reminders.set(agent.id,{...reminders.get(agent.id),receiptLimit:key});
        onError(new ProductionIncompleteError('Receipt reminder limit for '+view.run+' at '+decision.state_rev));
      }
      return !terminal;
    }
    const instruction = {
      dispatch:'Resume ready steps with benchforge_pipeline_run using the existing bindings. Retain the revised draft.',
      wait:'Respect the deferred retry time in the returned decision. Keep the existing run.',
      await_receipt:'Keep pending work running. Let the host track its receipts.',
      failed:'Report the terminal failure and its recorded causes. Preserve all receipts and stop.',
      released:'Confirm release and present the existing delivery. Keep all frozen items.',
    };
    const action = instruction[decision.next_action] ??
      'Use the current decision and outstanding tasks. Reuse committed work and confirm release before presenting.';
    agent.followup(notice('benchforge/production-continue',key+':'+(attempts+1),
      'The host verified execution revision '+decision.state_rev+' ('+decision.next_action+'). '+
      'Read benchforge_pipeline_status for '+view.run+' before continuing. '+action,
      {receiptVersion:receiptVersion(view), ...(decision.next_action==='released' && {completedDelivery:true})}));
    return true;
  }

  /** Persist the final projection even if the turn stopped between a tool
   * result and the next pre-step. A paused or newer request always wins. */
  async function trackReceipt(agent) {
    if (disposed || !canDrive(agent) || agent.session.header?.origin==='subagent') return;
    const view = viewOf(agent);
    const prior = table.get(agent.id);
    if ((!readExecution && !pendingPlanCorrection(view)) || !watchableExecution(view)) return;
    if (prior?.suspended && !(prior.suspensionReason==='completed' && view.stopReason==='gateway_busy') &&
        !(prior.suspensionReason==='needs_plan_revision' && pendingPlanCorrection(view))) return;
    const record = await observe(agent);
    if (record?.wake) watch.arm(agent.id,record);
  }

  function handledRelease(agent,state,record) {
    const {view}=state;
    if (view.state==='interrupted' && state.interruption==='disposed') return false;
    return view.review?.review_id===record.review.review_id && releasedReviewStates.includes(view.review.state) ||
      state.notices.includes(record.key) || pendingNotice(agent,record.key);
  }
  /** Generate notifications for review approvals and new failure diagnostics, shared by background refreshes and the current turn. */
  function reviewAction(agent,state,record,review) {
    const {view}=state;
    const facts=reviewNotice(review,view.review);
    if(!facts.review)return null;
    let key=record.key;
    if(review.state==='check_failed') {
      const diagnostic=review.check_failure;
      key+=':check-failed:'+JSON.stringify([facts.review.revision,diagnostic?.code,diagnostic?.error]);
      if(state.notices.includes(key)||pendingNotice(agent,key))return null;
      const action=recoverableStageWork(view,review)?(repairActions[review.stage] || collectionRepair):
        'Retain current reviews and completed items; after fixing artifacts, call benchforge_stage_review(action=retry).';
      return notice('benchforge/production-check-failed',key,
        'Stage self-check failed. '+(diagnostic?.error||'Please read the current check results for benchforge_stage_review')+'. '+action,facts);
    }
    if(!releasedReviewStates.includes(review.state) || handledRelease(agent,state,record))return null;
    if(state.notices.includes(key)&&view.state==='interrupted'&&state.interruption==='disposed')
      key+=':disposal:'+state.interruptionSeq;
    if(state.notices.includes(key)||pendingNotice(agent,key))return null;
    return notice('benchforge/production-resume',key,
      'Production update: '+review.stage+' '+stageName(review.stage)+' review has been approved. '+
      (review.state==='elapsed'
        ? review.continuation_mode==='automatic' ? 'Stage artifact check passed.' : 'Three rounds of self-checks and waiting completed.'
        : 'User requested continuation; artifact checks passed.')+
      ' Follow existing user instructions and use benchforge_pipeline_run to continue the same task. '+
      'Stages: '+stageSummary()+'. S3 includes annotations. workspace='+record.workspace+'; plan='+record.plan+
      '; run='+(record.run || 'Not yet created')+'. Reuse completed stages.',facts);
  }
  /** Schedule background refreshes by review deadline; do not set timers after pause, cancellation, or unloading. */
  function disarm(id) {
    if(timers.has(id))unschedule(timers.get(id));
    timers.delete(id);
  }
  function arm(id,record,minDelay=0) {
    disarm(id);
    if(disposed||checks.get(id)?.controller.signal.aborted||!record.review||record.suspended ||
        record.review.state==='waiting_user' && record.review.continuation_mode==='manual') return;
    const timer=schedule(()=>{
      timers.delete(id);
      return refresh(id).catch(error=>{if(!disposed&&!checks.get(id)?.controller.signal.aborted){onError(error);arm(id,table.get(id)||record,5000);}});
    },Math.max(minDelay,record.review.deadline*1000-now()));
    timer?.unref?.();timers.set(id,timer);
  }
  /** Read the current review within the same session queue and update persistent state, processing only active parent production sessions. */
  async function observe(agent,signal=lifetime.signal) {
    if(disposed)return;
    signal=AbortSignal.any([lifetime.signal,signal]);
    if(!viewOf(agent).active || agent.session.header?.origin==='subagent')return;
    return serialized(agent.id,async()=>{
      const view=viewOf(agent);
      const prior=table.get(agent.id);
      if (!view.review && prior?.review && prior.waitState==='review' && prior.revision===view.revision &&
          prior.run===view.run && prior.plan===view.plan) return prior;
      let current=null;
      if(view.review && view.state!=='completed') {
        const readSignal=AbortSignal.any([signal,AbortSignal.timeout(3000)]);
        try {
          current=await waitWithSignal(readReview(view.workspace,agent.id,view.review.review_id,now(),readSignal),readSignal);
        } catch(error) {
          signal.throwIfAborted();
          if(error.code!=='BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE' && error.name!=='TimeoutError')throw error;
          // Observation failures do not overwrite audit records; tool admission still independently verifies the backend.
          const sameReview = prior?.review?.review_id === view.review.review_id;
          const review = sameReview ? prior.review : view.review;
          if (review.state === 'waiting_user' && !(sameReview && prior.suspended)) {
            const pending = {sessionId:agent.id,workspace:view.workspace,plan:view.plan,run:view.run,
              revision:view.revision,review,key:agent.id+':'+review.review_id,suspended:false};
            if (!sameReview) await table.put(agent.id,pending);
            if (!timers.has(agent.id) || !sameReview) arm(agent.id,pending,1000);
          }
          return {reviewUnavailable:true};
        }
      }
      signal?.throwIfAborted();
      if(viewOf(agent).revision!==view.revision)return;
      const review=reviewSnapshot(current,view.review) || view.review;
      const key=review ? `${agent.id}:${review.review_id}` : '';
      const record={sessionId:agent.id,workspace:view.workspace,plan:view.plan,run:view.run,
        revision:view.revision,review,key,suspended:false,workflowState:view.state,
        waitState:view.state==='needs_evidence' ? 'evidence' :
          review?.state==='waiting_user' ? 'review' : undefined};
      // Tool-result projections can predate a backend round or user control.
      // Never replace the authoritative deadline with that older snapshot.
      const blocked=Boolean(view.serviceBlock) || ['paused','needs_input','superseded'].includes(current?.state) ||
        view.state==='needs_plan_revision' && !pendingPlanCorrection(view) || view.state==='failed' ||
        view.state==='completed' && view.stopReason!=='gateway_busy';
      if(view.serviceBlock || (blocked && !recoverableStageWork(view,current) && review?.state!=='check_failed') ||
          exhaustedCapture(agent,view)) record.suspended=true;
      if(record.suspended) record.suspensionReason = exhaustedCapture(agent,view) ? 'capture_exhausted' :
        current?.state || view.state;
      if(prior?.key===key&&prior.suspended&&view.state==='interrupted') {
        record.suspended=true;
        record.suspensionReason=prior.suspensionReason || 'user_cancelled';
      }
      if (!record.suspended && !review) record.wake = watch.checkpoint(agent,view,prior);
      /** Ignore projection revision numbers when comparing if review content truly changed. */
      const stable=value=>JSON.stringify(value && {...value,revision:0});
      if(stable(prior)===stable(record))return {...record,reviewReceipt:current};
      await table.put(agent.id,record);
      watch.arm(agent.id,record);
      signal?.throwIfAborted();
      if (releasedReviewStates.includes(review?.state) &&
          handledRelease(agent,projection.stateOf(agent.session),record)) disarm(agent.id);
      else arm(agent.id,record);
      return {...record,reviewReceipt:current};
    },signal);
  }
  /** Advance registered reviews, handling releases, pauses, and input requirements, then decide on notifications or continued checks based on new state. */
  async function refresh(id,{force=false}={}) {
    const signal=checkSignal(id);
    return serialized(id,async()=>{
      if(disposed)return false;
      const record=table.get(id);
      if(!record?.review||record.suspended)return false;
      const obsolete=agent=>{
        if(!agent)return false;
        const view=viewOf(agent);
        return view.state==='completed' || (view.plan && record.plan && !sameWorkspacePath(view.workspace,view.plan,record.plan)) ||
          (view.run && record.run && !sameWorkspacePath(view.workspace,view.run,record.run)) ||
          (view.review && view.review.review_id!==record.review.review_id &&
           view.review.review_id > record.review.review_id);
      };
      const retire=async()=>{await table.put(id,{...record,suspended:true});return false;};
      const live=agents.get(id);
      if(!await canDriveId(id,signal) || live && !canDrive(live))return false;
      if(obsolete(live))return retire();
      if(!force && live && releasedReviewStates.includes(record.review.state) &&
        handledRelease(live,projection.stateOf(live.session),record))return false;
      const review=await waitWithSignal(advanceReview(record.workspace,id,record.review.review_id,now(),signal),signal);
      signal.throwIfAborted();
      if (!await canDriveId(id,signal)) return false;
      if(obsolete(agents.get(id)))return retire();
      const updated={...record,review:reviewSnapshot(review,record.review) || record.review};
      if(['paused','needs_input','superseded'].includes(review.state)) {
        await table.put(id,{...updated,suspended:true});return false;
      }
      if(review.state==='waiting_user') {
        await table.put(id,updated);
        arm(id,updated,1000);return false;
      }
      const agent=agents.get(id)||await restoreAgent(id);
      signal.throwIfAborted();
      if(!agent||disposed||!canDrive(agent))return false;
      if(obsolete(agent))return retire();
      const state=projection.stateOf(agent.session),view=state.view;
      if (!view.review && record.revision===view.revision && record.waitState==='review' &&
          (releasedReviewStates.includes(review.state) || review.state==='check_failed')) {
        await table.put(id,updated);
        signal.throwIfAborted();
        const key = review.state==='check_failed' ? record.key+':check-failed:'+review.revision : record.key;
        if (!canDrive(agent) || viewOf(agent).revision!==view.revision || pendingNotice(agent,key) ||
            state.notices.includes(key)) return false;
        const message=notice('benchforge/production-continue',key,
          'The background '+review.stage+' review returned '+review.state+
          '. Read benchforge_pipeline_status for '+record.run+' and check benchforge_stage_review(action=status). '+
          'Resume the same run only after the review passes. Repair failed checks using its diagnostics.',
          {receiptVersion:receiptVersion(view)});
        if(agent.status==='running')agent.steer(message);else agent.followup(message);
        return true;
      }
      if (exhaustedCapture(agent,view)) {
        await table.put(id,{...updated,suspended:true});return false;
      }
      if(view.state==='interrupted') {
        // Unload is recoverable; explicit user cancellation must remain stopped.
        if(state.interruption!=='disposed') {
          await table.put(id,{...record,suspended:true});return false;
        }
      }
      if(review.state==='check_failed') {
        const message=reviewAction(agent,state,record,review);
        // Persist the failed review before enqueue. A replacement host can derive
        // the same diagnostic key from the authoritative review until log commit.
        await table.put(id,updated);
        signal.throwIfAborted();
        if(!canDrive(agent))return false;
        if(obsolete(agent))return retire();
        if(message && !pendingNotice(agent,message.source.noticeKey) &&
            !projection.stateOf(agent.session).notices.includes(message.source.noticeKey)) {
          if(agent.status==='running')agent.steer(message);else agent.followup(message);
        }
        return false;
      }
      if(!releasedReviewStates.includes(review.state))return false;
      await table.put(id,updated);
      if(['needs_evidence','needs_plan_revision','failed','completed'].includes(view.state))return false;
      await reconcileCaptures(agent,signal);
      signal.throwIfAborted();
      if(obsolete(agent))return retire();
      if(!canDrive(agent))return false;
      const current=projection.stateOf(agent.session);
      if(exhaustedCapture(agent,current.view))return false;
      const message=reviewAction(agent,current,record,review);
      if(!message)return agent.status==='running';
      if(agent.status==='running')agent.steer(message);else agent.followup(message);
      // A queued notice may be lost before its first step is committed. The inbox
      // and standard session events, not a prior enqueue, establish delivery.
      return true;
    },signal);
  }
  // A model turn can contain arbitrarily many tool steps. Offer a correction
  // while the turn is live, without spending a recovery attempt or forcing a route.
  function managementNotice(agent, state, review) {
    const {management, view} = state;
    if (!management || management.edits < managementReminderInterval || !view.running || view.workflowTurn !== view.turn ||
        state.subagent || !view.active || view.serviceBlock || view.pendingCaptures.length ||
        ['completed','paused','waiting','waiting_user','waiting_capture','interrupted','failed',
          'blocked','budget_exhausted','plan_superseded'].includes(view.state) ||
        review && !releasedOrApprovedReviewStates.includes(review.state) ||
        awaitingReceipt(view) || hasPendingWait(agent) || waitingForWork(agent, view) ||
        Object.keys(state.calls).length) return;
    // Back off exponentially if the same loop continues. The projection
    // records admitted notice keys, including after a host restart.
    const level = Math.floor(Math.log2(management.edits / managementReminderInterval));
    const key = JSON.stringify(['benchforge/management', management.start, level]);
    if (state.notices.includes(key) || pendingNotice(agent, key)) return;
    let action = 'Choose a substantive next action from the saved plan and current receipt.';
    if (!view.plan) {
      action = 'Inspect any missing contract or evidence, then validate the draft with benchforge_pipeline_plan.';
    } else if (actionableRecovery(view, review)) {
      action = 'Choose an outstanding recovery task or a supported alternative in the latest recovery_work.';
    } else if (view.decision?.ready?.length) {
      action = 'Resume the ready steps with benchforge_pipeline_run on the current run.';
    }
    return notice('benchforge/production-continue', key,
      'Repeated task tracking edits have produced no production progress. ' + action +
      ' Keep the user constraints. If a prerequisite is missing, identify it from the receipts.',
      {receiptVersion:receiptVersion(view)});
  }

  /** Verify reviews when the Agent proceeds to the next step, attaching only executable event notifications. */
  async function preStep({agent,signal},next) {
    if(disposed)return next();
    if(!canDrive(agent))return {kind:'reject'};
    bindTurn(agent,signal);
    const decision=await next();
    if(disposed)return decision;
    signal?.throwIfAborted();
    if(!canDrive(agent))return {kind:'reject'};
    if(decision.kind!=='enter')return decision;
    const observed=await observe(agent,signal);
    if(disposed)return decision;
    signal?.throwIfAborted();
    if(!canDrive(agent))return {kind:'reject'};
    const state=projection.stateOf(agent.session),view=state.view;
    const authoritative=reviewSnapshot(observed?.reviewReceipt,view.review);
    const messages=decision.messages.filter(message=>{
      const {kind, review:queuedReview, noticeKey}=message.source || {};
      if (kind==='benchforge/production-continue' && message.source.planCorrectionSeq!==undefined &&
          (!pendingPlanCorrection(view) || message.source.requestSeq!==state.requestSeq ||
           message.source.planCorrectionSeq!==view.planCorrection.seq || state.notices.includes(noticeKey))) return false;
      if (kind==='benchforge/production-continue' && message.source.newRequest &&
          message.source.requestSeq!==undefined && message.source.requestSeq!==state.requestSeq) return false;
      if (kind==='benchforge/production-continue' && message.source.independentWork &&
          (!independentWork(view) || authoritative && !releasedOrApprovedReviewStates.includes(authoritative.state) ||
           noticeKey!==independentKey(view) || state.notices.includes(noticeKey))) return false;
      if(kind==='benchforge/production-progress')return false;
      if (kind==='benchforge/production-continue' && noticeKey?.startsWith('["benchforge/recovery",')) {
        const work=actionableRecovery(view,authoritative || view.review);
        if (!work || !noticeKey.startsWith(recoveryKey(agent.id,view,work)+':recovery:') ||
            state.notices.includes(noticeKey)) return false;
      }
      if(['benchforge/production-resume','benchforge/production-check-failed'].includes(kind) && queuedReview) {
        if(state.notices.includes(noticeKey) || !currentReviewSnapshot(view.review,queuedReview))return false;
        if(authoritative && (authoritative.review_id!==queuedReview.review_id ||
            authoritative.state!==queuedReview.state && !(releasedReviewStates.includes(authoritative.state) &&
              releasedReviewStates.includes(queuedReview.state)) ||
            !currentReviewSnapshot(authoritative,queuedReview)))return false;
      }
      return view.state!=='completed' || !productionNotices.has(kind) ||
        message.source?.newRequest===true || message.source?.completedDelivery===true&&!view.delivered;
    });
    const appendReview = authoritative || view.review;
    if (!observed?.reviewUnavailable && !messages.some(message =>
        message.source?.kind === 'user' || message.source?.capture || message.source?.review ||
        message.source?.preparationReady || message.source?.kind === 'benchforge/production-continue')) {
      const reminder = managementNotice(agent, state, appendReview);
      if (reminder) messages.push(reminder);
    }
    // An append may have superseded a valid production with an incomplete
    // selector-only plan. Only the runner can authorize restoring the contract.
    if (view.active && !state.subagent && state.requestAction === 'append' &&
        view.run && view.plan && !view.serviceBlock && view.state !== 'completed' &&
        view.decision?.next_action === 'plan_superseded' &&
        (!appendReview || ['elapsed', 'continued', 'approved'].includes(appendReview.state))) {
      const key = JSON.stringify(['benchforge/append-recovery', view.run, state.requestSeq]);
      if (!state.notices.includes(key)) {
        messages.push(notice('benchforge/production-continue', key,
          'Check whether the existing run is recoverable after the append. ' +
          'Call benchforge_pipeline_run once with ' + JSON.stringify({plan:view.plan, run:view.run}) +
          ' and no new bindings. The runner checks the current approval, allocation and scope. ' +
          'Continue from the returned outstanding items only if accepted. If still superseded, ' +
          'honor the active plan and do not repeat the same request.', {receiptVersion:receiptVersion(view)}));
      }
    }
    // An old run can outlive its collector. A resumed goal otherwise sees the
    // same rejected ledger forever, even after the server adds a preflight.
    const work = actionableRecovery(view, authoritative || view.review);
    if (view.stage === 'S3' && work && !state.subagent &&
        messages.some(message => message.source?.kind === 'goal') &&
        work.tasks.some(task => task.operation === 'collect_evidence' && !task.completion?.dispatch_batch)) {
      const key = JSON.stringify(['benchforge/collection-capabilities/v3', view.run]);
      if (!state.notices.includes(key)) {
        messages.push(notice('benchforge/production-continue', key,
          'Collection capabilities were updated. Read benchforge_pipeline_status for the current run ' +
          view.run + ' before relying on previous feasibility reports. Inspect decision.recovery_work.tasks ' +
          'and use completion.dispatch_batch for a group of routes with benchforge_isaac_sim when available. For inspection, ' +
          'collect_trajectories supports validate_only with navigation_preview containing template_id, ' +
          'discover=true and candidates (up to eight accepted task_id and revision pairs). Check other ' +
          'accepted sources if needed. Execute and register the route before submitting evidence. ' +
          'For motion, the collector can now verify extra ordered frame pairs from a registered trajectory.',
          {receiptVersion:receiptVersion(view)}));
      }
    }
    // Dropping an obsolete wake-up and adding a new one can preserve length.
    const unchanged = messages.length === decision.messages.length &&
      messages.every((message, index) => message === decision.messages[index]);
    const result = unchanged ? decision : {...decision,messages};
    const review=observed?.reviewReceipt;
    if(!review || review.state===view.review?.state || view.state==='completed' ||
        !view.active || view.workflowTurn!==view.turn || agent.status!=='running' || exhaustedCapture(agent,view))return result;
    // If the admission message has not been written to the event log, prioritize reusing the review or collection receipt already received in this step.
    if(messages.some(message=>message.source?.review || message.source?.capture))return result;
    if(!reviewChanges(view,reviewNotice(review,view.review)).review)return result;
    const message=reviewAction(agent,state,observed,review);
    if(message && releasedReviewStates.includes(review.state))disarm(agent.id);
    return message?{...result,messages:[...messages,message]}:result;
  }
  function waitingForWork(agent, view) {
    return waitingForCapture(agent) || waitingForScenes(agent, view) || waitingForPreparation(agent, view);
  }

  function scheduleRetry(agent, view, {restored=false} = {}) {
    // A backend-owned wait is checked outside model turns until it settles.
    if (readExecution && (awaitingReceipt(view) || view.decision?.next_action==='wait') &&
        watchableExecution(view)) return true;
    // A restored host may have missed the operation's terminal event. Recheck
    // once per outstanding set without using a changing state_rev as a wake-up.
    const waiting = Boolean(view.run && awaitingReceipt(view) &&
      ['running','waiting','needs_input','needs_evidence','needs_repair'].includes(view.state));
    const due = waiting ? now() + 30000 : Date.parse(view.decision?.due_at);
    const deferred = view.state === 'waiting' && view.decision?.next_action === 'wait' && Number.isFinite(due);
    const eligible = view.active && (waiting || deferred) &&
      !view.review && !view.serviceBlock && !table.get(agent.id)?.suspended;
    const receiptKey = current => JSON.stringify(['benchforge/receipt-check', agent.id, current.run,
      current.decision?.contract_rev, [...(current.decision?.in_flight || [])].sort(),
      current.productionProgress?.counts ?? current.decision?.recovery_work?.progress]);
    const key = waiting ? receiptKey(view) : [agent.id, view.run, view.decision?.state_rev, due].join('/');
    if (eligible && projection.stateOf(agent.session).notices.includes(key)) return false;
    const previous = retryTimers.get(agent.id);
    if (previous && eligible && previous.key === key) return true;
    if (previous) {
      unschedule(previous.timer);
      retryTimers.delete(agent.id);
    }
    if (!eligible || due <= now() && !restored) return false;
    const timer = schedule(() => {
      if (retryTimers.get(agent.id)?.key !== key) return;
      retryTimers.delete(agent.id);
      const current = viewOf(agent);
      if (waiting) {
        if (agent.status !== 'idle' || inbox(agent).length || !awaitingReceipt(current) ||
            current.state !== view.state || receiptKey(current) !== key) return;
      } else if (current.decision?.state_rev !== view.decision.state_rev || current.state !== 'waiting' ||
                 current.decision?.next_action !== 'wait' || Date.parse(current.decision.due_at) !== due) return;
      if (disposed || !canDrive(agent) || current.run !== view.run ||
          !current.active || current.review || current.serviceBlock ||
          table.get(agent.id)?.suspended || checks.get(agent.id)?.controller.signal.aborted ||
          hasPendingWait(agent) || waitingForWork(agent, current) || pendingNotice(agent, key) ||
          projection.stateOf(agent.session).notices.includes(key)) return;
      const message = notice('benchforge/production-continue', key, waiting
        ? 'Check the pending receipt for run ' + current.run +
          ' once with benchforge_pipeline_status. Keep active operations running and use the updated decision.'
        : 'A deferred shard can be checked now. Resume the same run from the latest receipts and reuse accepted work.',
        {receiptVersion:receiptVersion(current)});
      if (agent.status === 'running') agent.steer(message);
      else agent.followup(message);
    }, Math.max(0, due - now()));
    timer?.unref?.();
    retryTimers.set(agent.id, {key, timer});
    return true;
  }
  function recoveryAttempts(notices, key, last, {includeToolCounts = false} = {}) {
    // Only turn-end recovery used the older tool-count notice keys.
    const committed = notices.filter(value => value.startsWith(key + ':recovery:') ||
      (includeToolCounts && value.startsWith(key + ':tools:') && value.includes(':recovery:'))).length;
    return Math.max(committed, last?.stop === key ? last.attempts || 0 : 0);
  }

  function recoveryBudget(view, work, rounds, key, attempts, reportOnly = false) {
    const {submitted, outstanding} = recoveryPriority(view, work, rounds, key);
    // Submissions consume the work budget. Repeated reminders alone trigger reconciliation.
    if (work && !reportOnly) {
      // Backend routes carry their own verified attempt limits. A host
      // reminder is a delivery attempt, not a failed semantic proposal.
      if (work.tasks.length && work.tasks.every(task=>task.route_id)) {
        const quiet = attempts >= maxStopsWithoutProgress && !rounds?.submitted;
        return {submitted, outstanding, quiet, exhausted:false};
      }
      return {
        submitted, outstanding,
        quiet: submitted < maxStopRecoveries && attempts >= maxStopsWithoutProgress,
        exhausted: submitted >= maxStopRecoveries,
      };
    }
    const limit = reportOnly || view.state === 'completed' ? 1 : Math.min(maxStopRecoveries, maxStopsWithoutProgress);
    return {submitted, outstanding, quiet: false, exhausted: attempts >= limit};
  }

  async function stopping({agent,turn,signal}) {
    if(disposed || !canDrive(agent))return;
    signal?.throwIfAborted();
    let state=projection.stateOf(agent.session);
    let view=state.view;
    if(!view.active||view.workflowTurn!==view.turn||view.serviceBlock)return;
    if (view.pendingCaptures?.some(row=>checkpointedCaptureId(row.run)) && !hasPendingWait(agent))
      await reconcileRetained(agent);
    const ownedWait=hasPendingWait(agent)||waitingForCapture(agent);
    if(view.state!=='completed' && (ownedWait || waitingForScenes(agent,view) || waitingForPreparation(agent,view)))return;
    if(exhaustedCapture(agent,view))return;
    const observed=await observe(agent,signal);
    if(disposed || !canDrive(agent))return;
    signal?.throwIfAborted();
    state=projection.stateOf(agent.session);
    view=state.view;
    if(view.serviceBlock)return;
    if(view.state==='completed' && state.requestSeq && state.requestSeq>state.completedSeq) {
      const key=`${agent.id}:${state.requestAction || 'new'}-production:${state.requestSeq}`;
      if(!pendingNotice(agent,key) && reminders.get(agent.id)?.newRequest!==key) {
        reminders.set(agent.id,{...reminders.get(agent.id),newRequest:key});
        const action=state.requestAction==='append' ? 'The user has appended production requirements. Revise the current plan according to the appended requirements, preserving existing artifacts and formal evidence, and re-review the modified contract.' :
          'User has created a new production task. Save a new plan per the new request and execute along the new plan.';
        agent.steer(notice('benchforge/production-continue',key,action,{newRequest:true}));
      }
      return;
    }
    if(view.state==='completed' && view.delivered)return;
    if (view.state!=='completed' && inbox(agent).some(message=>{
      const {review,capture,kind}=message.source || {};
      return review && reviewChanges(view,message.source).review ||
        capture?.run_id && (capture.run_id===state.captureRun || view.pendingCaptures?.some(row=>row.run===capture.run_id)) ||
        kind==='benchforge/s2-receipts' && view.stage==='S2' || message.source?.preparationReady===true;
    })) return;
    if(observed?.reviewUnavailable) {
      const key=`${agent.id}:${turn}:review-unavailable`;
      const last=reminders.get(agent.id);
      if(last?.unavailable!==key && !state.notices.includes(key)) {
        reminders.set(agent.id,{...last,unavailable:key});
        agent.steer(notice('benchforge/production-continue',key,'Phase review reads temporarily failed; the host will continue verifying the original review. Preserve existing progress, wait for receipts, and advance independently executable work.'));
      }
      return;
    }
    const receipt=observed?.reviewReceipt;
    const changes=reviewChanges(view,reviewNotice(receipt,view.review));
    if (changes.review && changes.review.state!==view.review?.state &&
        ['elapsed','continued','check_failed'].includes(changes.review.state)) {
      const message=reviewAction(agent,state,observed,receipt);
      if (message) {
        if (releasedReviewStates.includes(changes.review.state)) disarm(agent.id);
        agent.steer(message);
        return;
      }
    }
    view={...view,...changes};
    const review=view.review;
    // A single request-scoped timer owns a rejected pre-run draft. A live
    // stop reminder here would compete with its idle or restarted owner.
    if (pendingPlanCorrection(view)) return;
    if (!review && view.stage==='S1' && view.state==='needs_plan_revision' && view.evidenceWork?.actions.length) {
      const work=view.evidenceWork;
      const gaps=work.tasks.map(t=>[t.template_id,t.parameter,t.required,t.checked_sources,t.missing_geometry]);
      const key=agent.id+':evidence:'+JSON.stringify([state.requestSeq,work.selection_version,gaps,work.allow_new_scenes]);
      const alternatives=work.actions.filter(action=>action.operation!=='validate_revised_plan');
      const action=alternatives.find(row=>!state.notices.includes(key+':'+row.operation));
      if (!action) return;
      const choices=alternatives.filter(row=>row.operation===action.operation).map(row=>row.arguments);
      const instruction = action.operation==='inspect_program_contract'
        ? 'If template choice is open, check whether an admitted program or a new reviewed program can measure '+
          'the same property from the available evidence. Keep the requested physical predicate and reference frame. '+
          'Program args are single-key JSON objects such as {"role":"camera"} or {"step":"size"}. '+
          'A design needs admission before use. '
        : 'Choose a compatible source or a measurement-equivalent discretionary template. ';
      const attempt=key+':'+action.operation;
      if (pendingNotice(agent,attempt) || reminders.get(agent.id)?.evidence===attempt) return;
      reminders.set(agent.id,{...reminders.get(agent.id),evidence:attempt});
      agent.steer(notice('benchforge/production-continue',attempt,
        'S1 supply check failed. '+view.error+' Keep target_items='+work.target_items+
        ' and the requested measurement, quality and scene permissions. '+
        (work.allow_new_scenes ? 'Use the authorized scene budget only. ' : 'Use only the saved revisions. ')+
        'Inspect '+action.tool+' '+JSON.stringify(action.arguments)+'. '+
        (choices.length>1 ? 'Other approved inputs for this tool: '+JSON.stringify(choices.slice(1))+'. ' : '')+
        instruction+
        'Revise the saved draft and validate with benchforge_pipeline_plan before submission. '+
        'Use the same plan if validated. Do not repeat an unchanged rejected route. '+
        'If all authorized routes are exhausted, report the unmet evidence and stop.'));
      return;
    }
    if (!review && scheduleRetry(agent, view)) return;
    if (view.state !== 'completed' && !review && awaitingReceipt(view)) return;
    const waiting = waitingReviewStates.includes(review?.state);
    const blocked=['needs_input','needs_evidence','needs_plan_revision','blocked','failed','paused','budget_exhausted'].includes(view.state);
    const visible=state.lastResponse?.visible ?? view.lastTextSeq>=0;
    const work=actionableRecovery(view,review);
    const repairing=recoverableStageWork(view,review);
    const preparingScenes=view.stage==='S2' && view.plan && view.run &&
      view.state==='needs_evidence' && !waiting;
    const reportOnly=!repairing && !preparingScenes && (waiting||blocked);
    if(reportOnly && visible)return;

    const pendingRuns=[...new Set((view.pendingCaptures || []).map(row=>row.run))].sort().join(',');
    const retainedProgress=Object.entries(state.retainedProgress || {}).map(([run,status])=>run+'='+status).sort().join(',');
    // Files created for diagnostics are not evidence of new work in a formal run.
    const progress=view.run ? state.receiptProgressSeq : state.progressSeq;
    const key=exhaustedProductionRun(view,review)
      ? JSON.stringify(['benchforge/terminal',agent.id,turn,view.run,view.decision.contract_rev])
      : work ? recoveryKey(agent.id,view,work) :
      `${agent.id}:${turn}:${progress || 0}:${view.state}:${view.stage}:${view.plan}:${view.run}:${view.completed}:${review?.review_id||0}:${review?.state||''}:${state.captureRun||''}:${pendingRuns}:${view.repairProgress||''}:${view.trajectoryProgress||0}${retainedProgress ? ':'+retainedProgress : ''}`;
    const last=reminders.get(agent.id);
    if(last?.stop===key && last.response===state.lastResponse?.seq)return;
    const attempts = Math.max(recoveryAttempts(state.notices, key, last, {includeToolCounts: true}),
      state.recoveryRounds?.key===key ? state.recoveryRounds.sequence || 0 : 0);
    if (attempts && pendingNotice(agent, key + ':recovery:' + attempts)) return;
    const {submitted, outstanding, quiet, exhausted} =
      recoveryBudget(view, work, state.recoveryRounds, key, attempts, reportOnly);
    if (quiet) return reconcileQuiet(agent, view, key, attempts, submitted);
    if (exhausted) {
      if (work && !reportOnly) onRecoveryExhausted(agent, view);
      if(reportOnly || view.state==='completed' || visible && (repairing || preparingScenes))return;
      throw new ProductionIncompleteError(view.pendingCaptures?.length
        ? 'Background tracking has not started for these runs: '+view.pendingCaptures.map(row=>row.run).join(', ')+'. Resume tracking with the original run IDs.'
        : `The task has automatically resumed at the same point ${attempts} times, but no new production receipts have been received. Tasks and artifacts are retained; please check for actual missing items before continuing.`);
    }
    reminders.set(agent.id,{...last,stop:key,response:state.lastResponse?.seq,attempts:attempts+1});
    const evidence = view.decision && !reportOnly && view.state !== 'completed'
      ? 'Certified coverage ' + (view.decision.certified_coverage ?? view.decision.recovery_work?.progress?.[0] ??
          view.decision.certified) + ', authored ' + view.decision.authored +
        ', target ' + view.decision.target + '. Choose your own scene, wording and repair strategy. ' +
        'Reuse verified work and address the remaining requirements in the receipt. ' : '';
    const action=work?recoveryInstruction(outstanding,view,submitted):preparingScenes?
      'Coordinate the scenario queue along the original S2 job. The host assigns one formal child session per scenario; child sessions complete production, submission, and formal acceptance. The parent session only coordinates slots, retains specific blockers, and aggregates formal receipts using the original runner. Continue other scenarios if a single scenario is blocked.':
      repairing?(repairActions[view.stage] || collectionRepair):waiting?'The current audit still requires waiting for or processing user instructions; explain the current status to the user.':blocked?'Truthfully describe current blockers, saved artifacts, and required inputs.':
      !view.plan?'Save the plan draft using the read contract and call benchforge_pipeline_plan.':
        view.state==='completed'?'Execution completed. Call present to deliver artifacts and provide links, then end this round.':'Continue executing the next incomplete task along the saved plan, reusing completed stages.';
    agent.steer(notice('benchforge/production-continue',`${key}:recovery:${attempts+1}`,
      `Final check for this round: current production state=${view.state}. ${evidence}${action}`+
      (waiting||blocked&&!preparingScenes||view.state==='completed'?'':`Issue the real tool call directly in this step; report after receiving the result. Follow the plan ${view.plan || '(to be saved)'}.`+
        (review && releasedReviewStates.includes(review.state)?`${review.stage} review passed. Reuse the original receipt. `:'')+
        'Execute actions from the previous progress that have not yet been performed. If parameters are missing, use the read tool to obtain them. Handle non-blocking warnings according to task acceptance criteria.'),
      {receiptVersion:receiptVersion(view),...reviewNotice(review,view.review),...(view.state==='completed'?{completedDelivery:true}:{})}));
  }
  function recoverDisposedRun(agent) {
    const pending=()=>{
      const {view,interruption,interruptionSeq,requestSeq,completedSeq}=projection.stateOf(agent.session);
      if(disposed || !canDrive(agent) || agent.status!=='idle' || agent.session.header?.origin==='subagent' ||
         !view.active || !view.plan || !view.run || interruption!=='disposed')return;
      const delivery=view.state==='completed' && !view.delivered && !(requestSeq>completedSeq);
      const unfinished=view.state==='interrupted' && !view.review && !table.get(agent.id)?.suspended &&
        !view.pendingCaptures?.length && !hasPendingWait(agent) && !waitingForWork(agent, view) &&
        !exhaustedCapture(agent,view);
      if(!delivery && !unfinished)return;
      const key=`${agent.id}:${delivery?'delivery':'disposal'}:${interruptionSeq}`;
      if(!pendingNotice(agent,key) && !inbox(agent).some(message=>message.source?.kind==='user'))
        return {key,view,delivery};
    };
    if(recoveryTimers.has(agent.id) || !pending())return;
    const timer=schedule(async()=>{
      try {
        const recovery=pending();
        if(!recovery)return;
        const {key,view,delivery}=recovery;
        if(!delivery)await reconcileCaptures(agent,lifetime.signal);
        if(pending()?.key!==key)return;
        agent.followup(notice('benchforge/production-continue',key,delivery ?
          'Native run completed, but host reload interrupted delivery. Read original run'+view.run+
          ' For formal artifacts of [context], call present to supplement delivery and provide artifact links.' :
          'Host reload interrupted the production round. First read the original run'+view.run+
          'Official status and job receipts; use original plan and job IDs to continue unfinished stages.',
        delivery ? {completedDelivery:true} : {receiptVersion:receiptVersion(view)}));
      } catch(error) {
        if(!disposed)onError(error);
      } finally {
        recoveryTimers.delete(agent.id);
      }
    },0);
    timer?.unref?.();recoveryTimers.set(agent.id,timer);
  }
  // Give the native queue a chance to deliver settled work. A single delayed
  // handoff per submission is keyed in the same durable notice stream as reminders.
  function reconcileQuiet(agent, view, key, attempts, submitted) {
    const next=key+':recovery:'+(attempts+1);
    if (reminders.get(agent.id)?.reported===next) return;
    const prior=quietTimers.get(agent.id);
    if (prior?.key===key && prior.attempts===attempts) return;
    if (prior) unschedule(prior.timer);
    const entry={key,attempts};
    quietTimers.set(agent.id, entry);
    onRecoveryQuiet(agent, view);
    entry.timer=schedule(async () => {
      if (quietTimers.get(agent.id)!==entry) return;
      quietTimers.delete(agent.id);
      if (disposed || !canDrive(agent) || agent.status!=='idle' || inbox(agent).length ||
          table.get(agent.id)?.suspended || hasPendingWait(agent) || waitingForCapture(agent)) return;
      const state=projection.stateOf(agent.session);
      const current=state.view;
      const remaining=actionableRecovery(current);
      if (!remaining || waitingForWork(agent,current)) return;
      if (recoveryKey(agent.id,current,remaining)!==key) return resumeRecovery(agent);
      const {submitted:count,outstanding}=recoveryPriority(current,remaining,state.recoveryRounds,key);
      if (count!==submitted) return resumeRecovery(agent);
      if (pendingNotice(agent,next) || state.notices.includes(next)) return;
      const last=reminders.get(agent.id);
      // A sibling can finish or the worker list can be reordered mid-round.
      // Persist the handoff by task identity, not its position in the queue.
      const handoffKey = task => JSON.stringify(['benchforge/recovery-handoff', key, recoveryAttemptKey(task), submitted]);
      const claims = state.recoveryRounds?.key===key ? state.recoveryRounds.claims : null;
      const claimFor = task => {
        const claim = claims?.[recoveryAttemptKey(task)];
        return claim?.round === submitted ? claim : null;
      };
      let task = outstanding.tasks.find(candidate=>!claimFor(candidate) && !state.notices.includes(handoffKey(candidate)));
      if (!task && canReassign(agent)) {
        // Reclaim only an expired idle handoff. A live worker, active capture,
        // inbox message or newer committed scope wins over this timer.
        const due = outstanding.tasks.filter(candidate=>claimFor(candidate))
          .sort((a,b)=>claimFor(a).at-claimFor(b).at);
        const eligible = due.find(candidate=>claimFor(candidate).issued < maxStopRecoveries ||
          sourceOffers(candidate,claimFor(candidate),maxStopRecoveries).length);
        const oldest = eligible ?? due.at(-1);
        const remainingMs = oldest && claimFor(oldest).at + 90000 - now();
        if (remainingMs > 0) {
          quietTimers.set(agent.id,entry);
          entry.timer=schedule(()=>{
            if (quietTimers.get(agent.id)!==entry) return;
            quietTimers.delete(agent.id);
            resumeRecovery(agent);
          },remainingMs);
          entry.timer?.unref?.();
          return;
        }
        task = eligible;
      }
      if (!task) {
        // A worker may have committed while its parent was idle. Do not
        // close that request against a stale local recovery projection.
        if (readExecution) {
          let receipt;
          try {
            receipt = await readExecution(agent,current,lifetime.signal);
          } catch (error) {
            if (!disposed) onError(error);
            return;
          }
          if (disposed || !canDrive(agent) || agent.status !== 'idle' || inbox(agent).length ||
              table.get(agent.id)?.suspended || hasPendingWait(agent) || waitingForWork(agent,current) ||
              viewOf(agent).revision !== current.revision) return;
          const action = receiptAction(current,receipt);
          if (action === 'refresh') return notifyReceipt(agent,current,receipt.decision);
          if (action === 'review') return adoptReview(agent,current,receipt.stage_review);
          if (action !== 'current') return;
        }
        reminders.set(agent.id,{...last,reported:next});
        onError(new ProductionIncompleteError('No matching recovery submission for '+current.run+
          ' at revision '+remaining.revision+'. Pending steps: '+remaining.tasks.map(task=>task.step).join(', ')));
        onRecoveryUnclaimed(agent, current);
        return;
      }
      reminders.set(agent.id,{...last,stop:key,attempts:attempts+1});
      const lease = claimFor(task);
      const offers = sourceOffers(task,lease,maxStopRecoveries);
      const handoff = lease || offers.length
        ? JSON.stringify(['benchforge/recovery-handoff',key,recoveryAttemptKey(task),submitted,
            (lease?.issued ?? 0)+1,offers.map(([id])=>id)])
        : handoffKey(task);
      agent.followup(notice('benchforge/production-continue',next,
        (lease ? 'The previous handoff ended without a committed submission. Check the current run and reuse any saved work. ' :
          'The queue has been reconciled. Prioritize this outstanding task and reuse any received drafts. ')+
        recoveryInstruction({...remaining,tasks:[task]},current,submitted,offers),
        {receiptVersion:receiptVersion(current), noticeKeys:[handoff]}));
    },15000);
    entry.timer?.unref?.();
  }

  function independentKey(view) {
    const {contract_rev,certified_coverage,authored,packaged}=view.decision;
    return JSON.stringify(['benchforge/independent-work',view.run,view.stage,contract_rev,
      certified_coverage,authored,packaged]);
  }

  function resumeRecovery(agent, {endedSceneWait} = {}) {
    if (disposed || !canDrive(agent) || agent.status!=='idle' || agent.session.header?.origin==='subagent' ||
        inbox(agent).length) return;
    const {view,notices,receiptProgressSeq,recoveryRounds,requestSeq,completedSeq}=projection.stateOf(agent.session);
    if (readExecution && view.state==='completed' && !view.delivered && !(requestSeq>completedSeq) &&
        ['error','parent'].includes(view.stopReason) && view.decision?.release_status==='released' &&
        table.get(agent.id)?.suspensionReason!=='user_cancelled') {
      notifyReceipt(agent,view,view.decision);
      return;
    }
    if (table.get(agent.id)?.suspended) return;
    if (hasPendingWait(agent)) {
      const instruction=independentWork(view);
      if (!instruction || waitingForWork(agent, view)) return;
      const key=independentKey(view);
      if (!notices.includes(key)) agent.followup(notice('benchforge/production-continue',key,
        'The host is tracking the submitted camera views. Leave them running. '+instruction+
        ' Run: '+view.run, {independentWork:true,receiptVersion:receiptVersion(view)}));
      return;
    }
    if (awaitingReceipt(view)) {
      scheduleRetry(agent,view);
      return;
    }
    if (view.state==='waiting' && view.decision?.next_action==='wait') {
      scheduleRetry(agent,view,{restored:true});
      return;
    }
    const work=actionableRecovery(view);
    const settled = endedSceneWait && view.active && view.stage==='S2' && view.state==='needs_evidence' &&
      view.plan && view.run && endedSceneWait===JSON.stringify([view.plan,view.run]) &&
      !view.serviceBlock && !view.pendingCaptures?.length && !exhaustedCapture(agent,view) &&
      !waitingReviewStates.includes(view.review?.state);
    if ((!work && !settled) || waitingForWork(agent, view)) return;
    const key=work ? recoveryKey(agent.id,view,work) :
      JSON.stringify(['benchforge/scene-wait-ended',agent.id,view.plan,view.run,receiptProgressSeq || 0,view.sceneProgress?.accepted || 0]);
    const last=reminders.get(agent.id);
    const attempts = Math.max(recoveryAttempts(notices, key, last),
      recoveryRounds?.key===key ? recoveryRounds.sequence || 0 : 0);
    const {submitted, outstanding, quiet, exhausted} = recoveryBudget(view, work, recoveryRounds, key, attempts);
    if (quiet) return reconcileQuiet(agent, view, key, attempts, submitted);
    if (exhausted) {
      if (work) onRecoveryExhausted(agent, view);
      return;
    }
    const next=key+':recovery:'+(attempts+1);
    if (pendingNotice(agent,next)) return;
    reminders.set(agent.id,{...last,stop:key,attempts:attempts+1});
    agent.followup(notice('benchforge/production-continue',next,work ? recoveryInstruction(outstanding,view,submitted) :
      'The S2 dispatch wait ended without a new receipt. Read the original run, aggregate existing scene receipts and inspect remaining blockers before continuing. Preserve existing tasks and acceptance requirements.',
      {receiptVersion:receiptVersion(view)}));
  }
  /** Reschedule checks for non-paused reviews after Agent recovery; do not directly drive work during the session composition phase. */
  async function resume(agent) {
    if(disposed || !canDrive(agent))return;
    await trackReceipt(agent);
    if(disposed || !canDrive(agent))return;
    if (scheduleRetry(agent, viewOf(agent), {restored:true})) return;
    recoverDisposedRun(agent);
    const record=table.get(agent.id);
    // agent/created is composition time. Queue after creation, never drive it here.
    if(record?.review&&!record.suspended && (!releasedReviewStates.includes(record.review.state) ||
      !handledRelease(agent,projection.stateOf(agent.session),record)))arm(agent.id,record);
  }
  /** Coordinate persisted review windows immediately after host startup to ensure expired records receive a timely check. */
  function start() {
    if(disposed)return;
    // Reconcile persisted/legacy windows immediately after host startup.
    for(const [id,record] of table.entries()) {
      watch.arm(id,record);
      arm(id,{...record,
        review:record.review && {...record.review,deadline:Math.min(record.review.deadline,now()/1000)}});
    }
  }
  /** Explicitly resume session review suspension and immediately refresh the corresponding background state. */
  async function changed(id) {
    const ready=await serialized(id,async()=>{
      const record=table.get(id);
      if(!record?.review)return false;
      await table.put(id,{...record,suspended:false});
      return true;
    });
    return ready ? refresh(id,{force:true}) : false;
  }
  return {observe,preStep,stopping,resume,resumeRecovery,start,trackReceipt,refresh:changed,
    /** Cancel all lifecycle tasks, remove listeners and timers, and wait for queued operations to complete. */
    async dispose(){disposed=true;lifetime.abort(new DOMException('Production lifecycle unloaded','AbortError'));
      watch.dispose();
      for(const check of checks.values()){check.detach?.();check.controller.abort(lifetime.signal.reason);}checks.clear();
      for(const timer of [...timers.values(),...recoveryTimers.values()])unschedule(timer);
      for(const {timer} of retryTimers.values())unschedule(timer);
      for(const {timer} of quietTimers.values())unschedule(timer);
      quietTimers.clear();
      retryTimers.clear();
      timers.clear();recoveryTimers.clear();await Promise.allSettled([...queues.values()]);},
  };
}
