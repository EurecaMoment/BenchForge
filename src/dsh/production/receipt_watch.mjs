import {sameWorkspacePath} from './receipts.mjs';

const sleepMs = 30000;
const pendingActions = new Set(['dispatch', 'dispatch_recovery', 'repair', 'await_receipt']);
const closed = new Set(['completed', 'failed', 'paused', 'waiting_user', 'budget_exhausted',
  'cancelled', 'plan_superseded', 'needs_infrastructure']);

function deferredAt(view) {
  if (view.state === 'waiting' && view.decision?.next_action === 'wait') {
    const due = Date.parse(view.decision.due_at);
    if (Number.isFinite(due)) return due;
  }
}

export function pendingPlanCorrection(view) {
  return view.active && view.stage==='S1' && !view.run && !view.review && !view.serviceBlock &&
    Boolean(view.planCorrection) && !view.pendingCaptures?.length &&
    (view.state==='needs_plan_revision' || view.state==='interrupted' && ['parent','disposed'].includes(view.stopReason));
}

// Store only the request identity and a wake-up deadline. The session journal
// owns delivery attempts and the runner owns every decision, including release.
export function watchableExecution(view) {
  if (!view.active || view.serviceBlock || view.review || view.stopReason === 'user') return false;
  if (view.stopReason === 'gateway_busy' && !view.running && view.state === 'completed') return true;
  if (closed.has(view.state)) return false;
  if (!view.run) return pendingPlanCorrection(view) ||
    view.stage === 'S1' && view.state !== 'blocked' && view.stopReason === 'gateway_busy' && !view.running;
  if (!view.plan) return false;
  if (!Number.isSafeInteger(view.decision?.state_rev)) return view.awaitingFirstDecision === true;
  return deferredAt(view) !== undefined || pendingActions.has(view.decision.next_action) || view.decision.in_flight?.length > 0 ||
    view.decision.recovery_work?.tasks?.length > 0;
}

export function receiptAction(view, receipt) {
  const decision = receipt?.decision;
  const localRev = view.decision?.state_rev ?? -1;
  if (!Number.isSafeInteger(decision?.state_rev) || decision.state_rev < localRev) return 'wait';
  if ((view.awaitingFirstDecision ? !Number.isSafeInteger(decision.contract_rev) :
      decision.contract_rev !== view.decision?.contract_rev) ||
      !sameWorkspacePath(view.workspace, receipt.source_plan, view.plan) ||
      ['paused','cancelled','plan_superseded'].includes(receipt.state) ||
      ['paused','needs_input','superseded'].includes(receipt.stage_review?.state)) return 'retire';
  const review = receipt.stage_review;
  if (review?.state === 'waiting_user' || receipt.state === 'waiting_user')
    return review?.state === 'waiting_user' && ['timed','automatic'].includes(review.continuation_mode)
      ? 'review' : 'retire';
  // The automatic S1 handoff contains the approved run but no decision yet.
  // A newer deferred retry also needs a status read to install its due timer.
  if (view.awaitingFirstDecision) return 'refresh';
  if (decision.next_action === 'await_receipt') return 'wait';
  if (decision.next_action === 'wait') {
    if (decision.state_rev > localRev) return 'refresh';
    return deferredAt(view) !== undefined ? 'deferred' : 'wait';
  }
  if (decision.state_rev > localRev || decision.next_action === 'dispatch' ||
      view.state === 'interrupted' || view.state === 'incomplete') return 'refresh';
  return 'current';
}

export function createReceiptWatch({table, agents, stateOf, restoreAgent, canDriveId, canDrive, busy,
  readExecution, wake, resumeRequest, adoptReview, onDeferred, onCurrent, onError, now, schedule, unschedule, signal}) {
  const timers = new Map();
  function checkpoint(agent, view, prior) {
    if ((!readExecution && !pendingPlanCorrection(view)) || !watchableExecution(view)) return;
    const startedAt = view.productionStartedAt ?? 0;
    if (view.stopReason === 'gateway_busy' || pendingPlanCorrection(view)) {
      const {requestSeq} = stateOf(agent);
      if (!Number.isSafeInteger(requestSeq)) return;
      const turn = view.turn;
      if (prior?.wake?.requestSeq === requestSeq && prior.wake.turn === turn) return prior.wake;
      return {startedAt, requestSeq, turn, at:now()+sleepMs};
    }
    const stateRev = view.decision?.state_rev ?? -1;
    if (prior?.run === view.run && prior.plan === view.plan &&
        prior.wake?.startedAt === startedAt && prior.wake.stateRev === stateRev) return prior.wake;
    return {startedAt, stateRev, at:deferredAt(view) ?? now()+sleepMs};
  }

  function cancel(id) {
    const pending = timers.get(id);
    if (pending) unschedule(pending.timer);
    timers.delete(id);
  }

  function arm(id, record, delay) {
    if (signal.aborted || record?.suspended || !record?.wake ||
        !readExecution && record.wake.requestSeq===undefined) return cancel(id);
    const key = JSON.stringify([record.plan, record.run, record.wake]);
    if (timers.get(id)?.key === key) return;
    cancel(id);
    const entry = {key};
    timers.set(id, entry);
    const valid = () => !signal.aborted && timers.get(id) === entry && !table.get(id)?.suspended;
    entry.timer = schedule(async () => {
      if (!valid()) {
        if (timers.get(id) === entry) cancel(id);
        return;
      }
      let rearm = true;
      try {
        if (!await canDriveId(id, signal) || !valid()) { rearm = false; return; }
        const agent = agents.get(id) || await restoreAgent(id);
        const current = () => {
          if (!agent || !valid() || !canDrive(agent) || agent.session.header?.origin === 'subagent') return;
          const {view} = stateOf(agent);
          if (view.run !== record.run || view.plan !== record.plan ||
              (view.productionStartedAt ?? 0) !== record.wake.startedAt || !watchableExecution(view)) return;
          return view;
        };
        const view = current();
        if (!view) { rearm = false; return; }
        if (agent.status !== 'idle' || busy(agent, view)) return;
        if (record.wake.requestSeq !== undefined) {
          rearm = false;
          const {requestSeq} = stateOf(agent);
          if (view.turn === record.wake.turn && requestSeq === record.wake.requestSeq)
            resumeRequest(agent, requestSeq);
          return;
        }
        const receipt = await readExecution(agent, view, signal);
        const latest = current();
        if (!latest || latest.revision !== view.revision || agent.status !== 'idle' || busy(agent, latest)) return;
        const action = receiptAction(latest,receipt);
        if (action === 'retire') rearm = false;
        if (action === 'review') rearm = !await adoptReview(agent,latest,receipt.stage_review);
        if (action === 'deferred' && now() >= deferredAt(latest)) {
          onDeferred(agent,latest);
          rearm = false;
        }
        if (action === 'refresh') rearm = wake(agent,latest,receipt.decision);
        if (action === 'current') onCurrent(agent);
      } catch (error) {
        if (valid()) onError(error);
      } finally {
        if (timers.get(id) === entry) {
          timers.delete(id);
          if (rearm) arm(id, table.get(id), sleepMs);
        }
      }
    }, delay ?? Math.max(0,record.wake.at-now()));
    entry.timer?.unref?.();
  }

  return {arm, checkpoint, dispose() {for (const id of timers.keys()) cancel(id);}};
}
