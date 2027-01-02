import {boundRunStatus,completedRunStatus,newPlanAfterCompletion,sameWorkspacePath,toolReceipt,trajectoryCheckpoint} from './receipts.mjs';
import {backgroundWaitRun, trackedSubmission} from '../tools/scene/capture/capture_watch.mjs';
import {checkpointedCapture} from '../tools/scene/capture/retained_watch.mjs';
import {terminalCapture} from '../tools/scene/capture/continuation_state.mjs';
import {currentReviewSnapshot, reviewSnapshot} from './review_snapshot.mjs';
import {budgetMatches, budgetRejection, captureProducers} from '../tools/scene/capture/budget.mjs';
import {STAGES} from './stages.mjs';
import {visible, parse, patch} from './projection_helpers.mjs';

const formalMutations = new Set(['benchforge_pipeline_plan','benchforge_pipeline_run','benchforge_stage_review']);

// Older CLI validation failures carry the authoring source inside an error
// string. Only a draft diagnostic can authorize another planning attempt.
function draftCorrection(call, receipt, text, failed) {
  const diagnostic = receipt ?? parse(text.trim().replace(/^Error:\s*/, ''));
  const issue = failed ? String(diagnostic?.error || text) :
    (receipt.issues || []).join('\n') || receipt.error || receipt.next || 'Review the S1 evidence requirements.';
  if (diagnostic?.repair_owner || diagnostic?.retryable===false ||
      /permission|denied|forbidden|unauthori[sz]ed|security|access control|outside (?:the )?workspace|\b(?:401|403)\b/i.test(issue)) return;
  if (failed && !/Saved authoring sources:|quota|allocation|target_items|assessment_path|request_path/i.test(issue)) return;
  const sources = diagnostic?.authoring_sources ?? parse(issue.match(/Saved authoring sources:\s*(\{[^\n]+\})/)?.[1]);
  const source = sources?.request_path || sources?.assessment_path;
  return {seq:call.seq,issue:issue.slice(0,1000),...(typeof source==='string' && {source})};
}

// A retry, a surplus observation or a temporary drop followed by recovery
// cannot renew the production window. The projection survives host reloads.
function receiptProgress(previous, decision, time) {
  const progress = decision.recovery_work?.progress ?? [];
  const counts = [
    decision.certified_coverage ?? progress[0],
    decision.validated_coverage ?? progress[1],
    decision.authored,
    decision.packaged ?? progress[2],
    decision.delivered,
  ];
  if (!Number.isSafeInteger(decision.target) || decision.target <= 0 || !Number.isFinite(time)) return;
  const best = counts.map((value, index) => {
    const prior = previous?.counts[index] ?? 0;
    if (!Number.isSafeInteger(value)) return prior;
    return Math.max(prior, Math.min(value, decision.target));
  });
  if (best.some((value, index) => value > (previous?.counts[index] ?? 0))) {
    return {at: Math.max(time, previous?.at ?? 0), counts: best};
  }
}

function serviceFailure(call, receipt, text) {
  if (!formalMutations.has(call.name)) return null;
  const diagnostic = receipt ?? parse(text.trim().split('\n').at(-1).replace(/^Error:\s*/, ''));
  if (diagnostic?.repair_owner === 'benchforge_service' && diagnostic.retryable !== true)
    return String(diagnostic.error || diagnostic.code);
  // Historical CLI failures only carried a Python traceback in tool text.
  if (text.includes('Traceback (most recent call last):') &&
      /^(?:AttributeError|TypeError|KeyError):[^\r\n]+\s*$/m.test(text)) {
    return text.trimEnd().split('\n').at(-1);
  }
  return null;
}

const executionStages = new Set(STAGES.slice(1).map(stage=>stage.id));
const releasedReviewStates = new Set(['elapsed','continued']);
const executionStates = new Set(['failed','needs_evidence','needs_input','needs_plan_revision','paused','running',
  'needs_infrastructure','waiting','waiting_capture','waiting_user','check_failed']);
/** Keep later stages only for server-confirmed reuse of an approved plan. */
function retainsExecution(state,call,receipt,snapshot) {
  const revision=receipt.review_revision;
  return state.view.active && executionStages.has(state.view.stage) && call.name==='benchforge_pipeline_plan' &&
    receipt.production_contract==='benchforge.production-stages/v1' && receipt.state==='planned' &&
    typeof receipt.plan==='string' && Boolean(receipt.plan) && revision?.kind==='execution_repair' &&
    revision.review_reused===true && Boolean(state.view.plan) && sameWorkspacePath(call.workspace,revision.base_plan,state.view.plan) &&
    snapshot?.stage==='S1' && snapshot.review_id===state.planReview?.review_id && ['elapsed','continued'].includes(snapshot.state);
}

/** Reduce one paired tool receipt after the session event dispatcher has selected it. */
export function projectToolResult(state, event) {
  const {view} = state;
  const message = event.data.message, callId = message?.source?.callId || message?.toolCallId;
  const recorded = state.calls[callId];
  const resolved = event.data.meta?.benchforgeInvocation?.resolved;
  const call = recorded && {...recorded, name: resolved?.name || recorded.name,
    workspace: resolved?.arguments?.workspace || recorded.workspace,
    plan: resolved?.arguments?.plan || recorded.plan};
  if(!call) return state;
  const calls = {...state.calls}; delete calls[callId];
  const next = {...state,calls};
  if(!call.name.startsWith('benchforge_') || call.seq < state.roundStartSeq) return next;
  // Large receipts may be truncated. Prefer the compact metadata receipt.
  const text = visible(message);
  const receipt = toolReceipt(call.name,parse(text),event.data.meta);
  const draft = call.name==='benchforge_pipeline_plan' && !view.run && view.stage==='S1';
  if (draft && (call.seq < state.requestSeq || call.seq < view.planCorrection?.seq)) return next;
  if(call.name==='benchforge_pipeline_run' && view.plan && call.plan &&
    !sameWorkspacePath(call.workspace,call.plan,view.plan)) return next;
  if(view.state==='completed') {
    // Only a later, distinct server-approved plan can move this conversation out of its terminal run.
    if(call.name!=='benchforge_pipeline_plan' || call.seq <= state.completedSeq ||
       !newPlanAfterCompletion(call.workspace,receipt,view.plan))return next;
  }
  const budget = captureProducers.has(call.name) && budgetRejection(receipt || text);
  if (budget && view.active && ['S1','S2'].includes(view.stage)) {
    if (!state.captureRun || budgetMatches(budget, state.captureRun))
      return patch({...next,errorTool:call.name,errorCallSeq:call.seq},event,{workflowTurn:view.turn,
        stage:'S2',state:'blocked',capture_budget:budget,error:receipt?.detail || 'The formal capture budget for this scene is exhausted.'});
    return next;
  }
  if(message?.isError || event.data.error) {
    const reason = view.active && serviceFailure(call,receipt,text);
    const error = (reason || text).slice(0,700);
    if (draft && !view.review && !reason && !view.serviceBlock && Number.isSafeInteger(state.requestSeq)) {
      const planCorrection = draftCorrection(call,receipt,text,true);
      return patch({...next,errorTool:call.name,errorCallSeq:call.seq},event,{
        state:planCorrection ? 'needs_plan_revision' : 'blocked',workflowTurn:view.turn,
        error:planCorrection?.issue || error,planCorrection,evidenceWork:undefined});
    }
    return patch({...next,errorTool:call.name,errorCallSeq:call.seq},event,reason
      ? {state:'blocked',workflowTurn:view.turn,error,serviceBlock:{tool:call.name,reason:error}}
      : {error:view.serviceBlock?.reason || view.planCorrection?.issue || error});
  }
  if(!receipt || typeof receipt !== 'object') return next;
  if(call.name==='benchforge_pipeline_run' && receipt.preflight_only===true) {
    if(view.run && !sameWorkspacePath(call.workspace,receipt.run,view.run))return next;
    // Candidate validation never releases a stage or delivers a run.
    const error=receipt.ready ? '' : String(receipt.issue || receipt.next || 'Supply the missing capture evidence and repeat the preflight.').slice(0,700);
    return patch(next,event,{workflowTurn:view.turn,error:view.serviceBlock?.reason || error,repairProgress:String(receipt.repair_progress || '')});
  }
  // Draft preflight cannot overwrite an active stage, run or review.
  if(call.name==='benchforge_pipeline_plan' && receipt.state!=='planned') {
    if (draft && receipt.state==='needs_plan_revision' && view.review &&
        !releasedReviewStates.has(view.review.state)) return next;
    if(receipt.state==='needs_execution_repair') return patch(next,event,{
      state:'needs_repair',stage:receipt.stage || view.stage,plan:receipt.plan || view.plan,
      run:receipt.run || view.run,error:receipt.error || '',workflowTurn:view.turn,
      completed:receipt.completed ?? view.completed,total:receipt.total_steps ?? view.total,
      review:view.review?.stage===receipt.stage ? view.review : null,
    });
    if(executionStages.has(view.stage)) return patch(next,event,
      receipt.issues?.length ? {error:receipt.issues.join('\n').slice(0,700)} : {});
  }
  const activated = receipt.production_contract === 'benchforge.production-stages/v1';
  const review = receipt.stage_review || (call.name==='benchforge_stage_review'?receipt:null);
  const snapshot=reviewSnapshot(review,view.review);
  // Retain the S1 version to reject stale plan receipts after review is cleared.
  if(snapshot?.stage==='S1' && state.planReview && !currentReviewSnapshot(state.planReview,snapshot,{allowNewReview:true})) return next;
  // Reading an approved S1 receipt must not reset a later stage.
  if(call.name==='benchforge_stage_review' && executionStages.has(view.stage) &&
      snapshot?.stage==='S1' && snapshot.review_id===state.planReview?.review_id &&
      ['elapsed','continued'].includes(snapshot.state)) return {...next,planReview:snapshot};
  // Reading a released upstream review must not rewind an active execution or hide its repair work.
  if(call.name==='benchforge_stage_review' && executionStages.has(view.stage) &&
      executionStages.has(snapshot?.stage) && snapshot.stage < view.stage &&
      releasedReviewStates.has(snapshot.state)) return next;
  // Review lookups cannot reactivate completed production.
  if(call.name==='benchforge_stage_review' && view.state==='completed' &&
      snapshot && ['elapsed','continued'].includes(snapshot.state)) return next;
  const userRequestSeq=receipt.review_revision?.user_request_seq;
  const newUserRound=call.name==='benchforge_pipeline_plan' && activated && receipt.state==='planned' &&
    state.requestAction!=='append' && receipt.review_revision?.kind==='new_task' && Number.isSafeInteger(userRequestSeq) && userRequestSeq===state.requestSeq &&
    call.seq>userRequestSeq && snapshot?.stage==='S1' && sameWorkspacePath(call.workspace,snapshot.artifact,receipt.plan);
  const appendRound = call.name==='benchforge_pipeline_plan' && activated && receipt.state==='planned' &&
    state.requestAction==='append' && receipt.review_revision?.user_request_action==='append' &&
    Number.isSafeInteger(userRequestSeq) && userRequestSeq===state.requestSeq && call.seq>userRequestSeq &&
    snapshot?.stage==='S1' && sameWorkspacePath(call.workspace,snapshot.artifact,receipt.plan);
  if(receipt.review_revision?.kind==='new_task' && userRequestSeq!==undefined && !newUserRound) return next;
  if(receipt.review_revision?.user_request_action==='append' && !appendRound) return next;
  const retained=retainsExecution(state,call,receipt,snapshot);
  if(call.name==='benchforge_pipeline_plan' && receipt.state==='planned' &&
      executionStages.has(view.stage) && receipt.production_contract==='benchforge.production-stages/v1' &&
      !retained && !newUserRound && !appendRound && receipt.review_revision?.kind!=='user_edit' && view.state!=='completed') {
    // A new plan can start after the previous run completes.
    // An ordinary plan or forged new_task cannot rewind S2-S5.
    return patch(next,event,{state:'needs_repair',error:'The current stage cannot be reset by a new plan receipt. Repair the stage and resume the original run.',
      ...(view.review?.stage==='S1'?{review:null}:{})});
  }
  // A slower status/run response can predate a newly committed review notice.
  // Do not let that receipt restore its stale state, error or stage counters.
  if(!retained && snapshot && !currentReviewSnapshot(view.review,snapshot,{allowNewReview:true})) return next;
  const current = Object.values(receipt.steps || {}).find(row=>row.state!=='completed');
  const statusRead = call.name==='benchforge_pipeline_status';
  const runCompleted = statusRead && completedRunStatus(call.workspace,receipt,view.run,view.plan);
  const decision = receipt.decision;
  const sameRun = view.run && sameWorkspacePath(call.workspace, receipt.run, view.run);
  const committed = decision?.schema==='benchforge.decision/v2' && Number.isSafeInteger(decision.state_rev);
  if (committed && (statusRead || call.name==='benchforge_pipeline_run') && view.run) {
    if (!sameRun || decision.state_rev < view.decision?.state_rev) return next;
  }
  // After interruption, status can be the first observer of a committed gain.
  // An identical poll or preflight cannot extend a lease or spend a retry.
  const recoveredStatus = statusRead && committed && sameRun && view.active && !view.serviceBlock &&
    !receipt.preflight_only && receipt.schema==='benchforge.pipeline-state/v1' &&
    receipt.production_contract==='benchforge.production-stages/v1' && executionStages.has(view.stage) &&
    decision.state_rev > (view.decision?.state_rev ?? -1) &&
    (!receipt.source_plan || sameWorkspacePath(call.workspace,receipt.source_plan,view.plan));
  // Older automatic handoffs carried the run ID without its execution stage.
  // Restore the approved handoff from the same run's durable status receipt.
  const executionStage=receipt.stage || current?.result?.stage;
  const planReview=view.review || state.planReview;
  const handoffStatus=statusRead && view.active && view.stage==='S1' && !view.serviceBlock &&
    planReview?.stage==='S1' && releasedReviewStates.has(planReview.state) &&
    executionStates.has(receipt.state) && executionStages.has(executionStage) &&
    receipt.schema==='benchforge.pipeline-state/v1' && receipt.production_contract==='benchforge.production-stages/v1' &&
    sameWorkspacePath(call.workspace,receipt.source_plan,view.plan) &&
    sameWorkspacePath(call.workspace,planReview.artifact,view.plan) &&
    boundRunStatus(call.workspace,receipt,view.run,view.plan);
  const changes = {workspace:call.workspace,active:activated || view.active};
  if (call.name==='benchforge_pipeline_plan') {
    changes.planCorrection = draft && !view.review && Number.isSafeInteger(state.requestSeq) &&
      receipt.state==='needs_plan_revision' ? draftCorrection(call,receipt,text,false) : undefined;
    if (view.planCorrection && receipt.state==='validated') changes.error='';
    changes.evidenceWork=receipt.state==='needs_plan_revision' &&
      (!draft || !Number.isSafeInteger(state.requestSeq) || changes.planCorrection) &&
      receipt.evidence_work?.schema==='benchforge.evidence-work/v1' ? receipt.evidence_work : undefined;
    if (changes.evidenceWork || changes.planCorrection) {
      changes.stage='S1';
      changes.error=changes.planCorrection?.issue || (receipt.issues || []).join('\n').slice(0,700);
    }
  }
  if (view.serviceBlock && !receipt.error && receipt.state &&
      (runCompleted || call.name===view.serviceBlock.tool &&
       (call.name!=='benchforge_pipeline_run' || !view.run ||
        sameWorkspacePath(call.workspace,receipt.run,view.run) ||
        executionStages.has(receipt.stage) && receipt.stage > view.stage &&
        sameWorkspacePath(call.workspace,receipt.plan || receipt.source_plan || call.plan,view.plan)))) {
    changes.serviceBlock=null;
    changes.error='';
  }
  if (receipt.error) {next.errorTool=call.name;next.errorCallSeq=call.seq;changes.error=String(receipt.error).slice(0,700);}
  else if (!changes.planCorrection && state.errorTool===call.name && call.seq>state.errorCallSeq &&
      !['failed','error','rejected'].includes(receipt.state || receipt.status)) {
    next.errorTool='';changes.error='';
  }
  if(retained) return patch({...next,planReview:snapshot},event,{...changes,workflowTurn:view.turn,plan:receipt.plan});
  // A status query may also confirm completion of this run.
  const workflow = call.name==='benchforge_pipeline_plan'||call.name==='benchforge_pipeline_run'||call.name==='benchforge_stage_review'||runCompleted||handoffStatus||recoveredStatus;
  if(!workflow) {
    if (view.active && view.stage==='S1' && view.review?.stage==='S1' &&
        ['elapsed','continued'].includes(view.review.state) && call.name==='benchforge_scene_preflight' &&
        receipt.schema==='benchforge.scene-diagnostics/v1') {
      Object.assign(changes,{stage:'S2',state:'running',workflowTurn:view.turn,review:null});
    }
    const retained = view.active && view.state!=='completed' && checkpointedCapture(call.name,receipt);
    if (retained) {
      const {run_id:run,state:status} = retained;
      const pending = view.pendingCaptures.some(row=>row.run===run);
      const previous = state.retainedProgress[run];
      if (status==='pending' && !pending && (!previous || retained.request && previous!=='pending'))
        changes.pendingCaptures=[...view.pendingCaptures,{run,name:retained.task}];
      else if (status!=='pending' && pending)
        changes.pendingCaptures=view.pendingCaptures.filter(row=>row.run!==run);
      if (status!=='pending' || !previous) next.retainedProgress={...state.retainedProgress,[run]:status};
      changes.workflowTurn=view.turn;
    }
    const checkpoint=trajectoryCheckpoint(call.name,receipt);
    if (view.active && view.stage==='S3' && checkpoint) {
      const key='trajectory:'+checkpoint.request;
      const previous=state.trajectoryCheckpoints[key] || {samples:0,episodes:0};
      const samples=Math.max(previous.samples,checkpoint.samples);
      const episodes=Math.max(previous.episodes,checkpoint.episodes);
      if (samples>previous.samples || episodes>previous.episodes) {
        next.trajectoryCheckpoints={...state.trajectoryCheckpoints,[key]:{samples,episodes}};
        Object.assign(changes,{workflowTurn:view.turn,trajectoryProgress:event.seq});
      }
    }
    const watchedSubmission=captureProducers.has(call.name) && trackedSubmission(receipt);
    if(view.active && typeof receipt.run_id==='string' && (watchedSubmission || (call.name==='benchforge_wait' && backgroundWaitRun(receipt)))) {
      if(!view.pendingCaptures.some(row=>row.run===receipt.run_id))
        changes.pendingCaptures=[...view.pendingCaptures,{run:receipt.run_id,name:call.scene || receipt.task_id || receipt.run_id}];
      changes.workflowTurn=view.turn;
    }
    if((['benchforge_scene_status','benchforge_wait'].includes(call.name) && terminalCapture(receipt)) ||
      (call.name==='benchforge_cancel' && receipt.cancel_requested===true)) {
      changes.pendingCaptures=view.pendingCaptures.filter(row=>row.run!==receipt.run_id);
      if(changes.pendingCaptures.length!==view.pendingCaptures.length)changes.workflowTurn=view.turn;
    }
    if(view.active && view.state!=='completed' && captureProducers.has(call.name) && receipt.run_id) {
      next.captureRun=receipt.run_id;
      Object.assign(changes,{workflowTurn:view.turn,state:'waiting_capture',stage:view.stage==='S1'?'S2':view.stage,review:null,capture_budget:null});
      if(receipt.watch?.accepted===false) Object.assign(changes,{state:'capture_error',error:receipt.watch.error || 'Background tracking is not registered. Resume tracking with the run ID.'});
    }
    if(view.active && call.name==='benchforge_scene_blocker' && receipt.state==='blocked') {
      next.errorTool=call.name;next.errorCallSeq=call.seq;
      Object.assign(changes,{workflowTurn:view.turn,state:'blocked',error:receipt.reason});
    }
    return patch(next,event,changes);
  }
  changes.workflowTurn=view.turn;
  if(handoffStatus) changes.review=null;
  if(!view.plan&&call.plan)changes.plan=call.plan;
  if(receipt.plan && typeof receipt.plan==='string') changes.plan = receipt.plan;
  if(receipt.run && typeof receipt.run==='string') changes.run = receipt.run;
  if(receipt.state) changes.state=receipt.state;
  if(receipt.state==='needs_infrastructure') {
    const reason=String(receipt.error || receipt.next || 'Production service unavailable').slice(0,700);
    Object.assign(changes,{serviceBlock:{tool:call.name,reason},error:reason,review:null});
  }
  if(receipt.decision?.schema==='benchforge.decision/v2') {
    const work=receipt.decision.recovery_work;
    changes.decision=receipt.decision;
    changes.awaitingFirstDecision=undefined;
    if ((call.name==='benchforge_pipeline_run' || recoveredStatus || handoffStatus || runCompleted) && view.productionStartedAt) {
      const progress = receiptProgress(view.productionProgress, receipt.decision, event.time);
      if (progress) changes.productionProgress = progress;
    }
    // Recovery identity only depends on scope. Refresh the corrective instructions
    // from the latest formal receipt, even when the same shard is still deficient.
    if (work?.tasks?.length && Array.isArray(receipt.repair_actions)) {
      const tasks=work.tasks.map(task=>{
        // A package can contain multiple repairs with the same operation.
        // Never overwrite a task's own finding with a sibling's example.
        if (task.corrections?.length) return task;
        const action=receipt.repair_actions.find(row=>row.step===task.step && row.operation===task.operation);
        const examples=action?.examples?.filter(row=>typeof row?.reason==='string' && typeof row.check==='string' &&
          (!row.item_id || !task.scope?.items?.length || task.scope.items.includes(row.item_id)));
        return examples?.length ? {...task,corrections:examples.slice(0,3)} : task;
      });
      changes.decision={...receipt.decision,recovery_work:{...work,tasks}};
    }
  }
  else if(receipt.plan && receipt.plan!==view.plan)changes.decision=undefined;
  if(call.name==='benchforge_pipeline_run') changes.repairProgress=String(receipt.repair_progress || '');
  if(call.name==='benchforge_stage_review' && receipt.recovery_state==='needs_evidence')
    changes.repairProgress=String(receipt.repair_progress || '');
  if(['completed','needs_evidence','needs_input','failed','needs_plan_revision'].includes(receipt.state) || receipt.checkpoint==='soft_timeout') changes.review=null;
  if(receipt.stage) changes.stage=receipt.stage;
  else if(current?.result?.stage) changes.stage=current.result.stage;
  if(receipt.steps) changes.completed=Object.values(receipt.steps).filter(row=>row.state==='completed').length;
  if(receipt.total_steps) changes.total=receipt.total_steps;
  if(review?.review_id) {
    if(snapshot){changes.review=snapshot;changes.stage=snapshot.stage;
      if(call.name==='benchforge_stage_review' && ['elapsed','continued'].includes(snapshot.state))changes.state='running';}
  }
  // Discard stale errors on completion or stage transition.
  if(!receipt.error && (changes.state==='completed' || (changes.stage && changes.stage!==view.stage))) {
    next.errorTool='';changes.error='';
  }
  if(activated && receipt.state==='planned') {
    next.planReview=null;
    delete next.completedSeq;
    if(newUserRound || view.state==='completed' || (view.plan && !sameWorkspacePath(call.workspace,view.plan,receipt.plan)))
      next.roundStartSeq=call.seq;
    if(call.seq>state.requestSeq) {delete next.requestSeq; delete next.requestAction;}
    delete next.captureRun;
    next.retainedProgress={};
    if(receipt.review_revision?.kind==='new_task') changes.pendingCaptures=[];
    Object.assign(changes,{run:'',awaitingFirstDecision:undefined,completed:0,total:receipt.total_steps || 4,delivered:false,capture_budget:null});
    const started = newUserRound && event.data.meta?.benchforgeReceipt?.runner_start;
    if (started && executionStages.has(started.stage) && executionStates.has(started.state) &&
        sameWorkspacePath(call.workspace, started.resume?.plan, receipt.plan) &&
        sameWorkspacePath(call.workspace, started.resume?.run, started.run) &&
        snapshot?.state === 'elapsed' && snapshot?.continuation_mode === 'automatic') {
      // The runner may advance past S1 in this same event. Keep its approval for plan repairs.
      next.planReview=snapshot;
      const nextReview = reviewSnapshot(started.stage_review, null);
      Object.assign(changes,{run:started.run,stage:started.stage,state:started.state,
        lastTool:'benchforge_pipeline_run',awaitingFirstDecision:true,
        review:nextReview?.stage === started.stage ? nextReview : null});
    }
  }
  if((call.name==='benchforge_pipeline_run' || runCompleted) && receipt.state==='completed') {
    if (receipt.decision?.release_status === 'released')
      changes.releasedAt = view.state === 'completed' && view.decision?.release_status === 'released'
        ? view.releasedAt ?? event.time : event.time;
    changes.pendingCaptures=[];
    changes.review=null;
    if(activated || state.planReview)changes.stage='S5';
    if(Number.isSafeInteger(receipt.total_steps) && receipt.total_steps>0)changes.completed=receipt.total_steps;
    next.completedSeq=event.seq;
  }
  if (/^S[3-5]$/.test(changes.stage || '')) changes.capture_budget=null;
  return patch(next,event,changes);
}
