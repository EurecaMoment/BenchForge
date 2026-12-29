import {historyTool} from './history_results.mjs';
import {delegatedFocus, pruneReceipts, receiptMessage, withReceipt} from './production_focus.mjs';
import {toolPairingBalancedAfter, toolPairingBalancedBefore} from '@deepseek-ai/dsh-compaction';
import {productionCompactor, recoverCheckpoint} from './production_checkpoint.mjs';

// Only the replayed conversation counts. System prompts and tool definitions are fixed overhead.
const standardHistory = {threshold: 192 * 1024, tail: 64 * 1024};
const referencedHistory = {threshold: 96 * 1024, tail: 32 * 1024};

function historyBudget(view, assignment) {
  if (assignment?.assignment) return referencedHistory;
  const work = view?.decision?.recovery_work;
  const tasks = work?.tasks;
  if (!Array.isArray(tasks) || !tasks.length || JSON.stringify(tasks.slice(8).map(task => task.task_id)).length > 2048 ||
      !Number.isSafeInteger(work.revision) || !tasks.every(task =>
        task.task_id && task.step && task.completion?.binding && task.completion?.tool))
    return standardHistory;
  return referencedHistory;
}

function productionRange(session, measurement, {threshold, tail}) {
  const surface = session.surface.nodes;
  const {nodes} = measurement;
  if (!nodes.length || nodes.length !== surface.length ||
      nodes.some((node, index) => node.seq !== surface[index])) return null;
  const first = session.eventAt(surface[0])?.type === 'system/message' ? 1 : 0;
  let history = 0;
  for (let i = first; i < nodes.length; i++) history += nodes[i].tokens;
  if (history < threshold || !toolPairingBalancedAfter(session, surface.at(-1))) return null;
  let retained = 0;
  let cut = nodes.length;
  while (cut > first && (retained < tail || !toolPairingBalancedBefore(session, surface[cut]))) {
    retained += nodes[--cut].tokens;
  }
  if (cut <= first || history - retained < tail ||
      !toolPairingBalancedBefore(session, surface[first])) return null;
  return {start: surface[first], end: surface[cut - 1], history, retained};
}

// Only resumed production and explicitly delegated workers use this policy.
export function productionHistory({ctx, projection, logger, createMessage}) {
  const retryAfter = new WeakMap();
  const failures = new WeakMap();
  return async function checkpoint({agent, signal}, decision) {
    const {session} = agent;
    if (decision.kind !== 'enter') return decision;
    const child = session.header.origin === 'subagent';
    const current = () => projection.stateOf(session).view;
    let admission = decision;
    try {
      const assignment = child ? delegatedFocus(ctx, session) : null;
      const view = child ? null : current();
      const anchored = child ? Boolean(assignment) : (view.active && view.plan && view.run &&
        view.state !== 'completed' && Number.isSafeInteger(view.decision?.state_rev));
      // Older presets can still own an unconditional reader until release.
      const canRetrieve = Boolean(ctx.get('benchforgeAccess')?.historyAvailable?.(agent, signal) ||
        agent.ctx?.get?.('tools')?.executable?.(historyTool, agent));
      // A recoverable local result needs no parent decision. Summaries still
      // require an authoritative current plan or an explicit worker assignment.
      if (!anchored && !(canRetrieve && session.header.agentPreset === 'benchforge' &&
          (child || view?.active && view.state !== 'completed'))) return decision;
      signal.throwIfAborted();
      const {plan, run} = view ?? {};
      const ownerKey = JSON.stringify(assignment);
      const isCurrent = () => {
        if (child) return JSON.stringify(delegatedFocus(ctx, session)) === ownerKey;
        const owner = current();
        return owner.active && owner.plan === plan && owner.run === run && owner.state !== 'completed'
          && Number.isSafeInteger(owner.decision?.state_rev);
      };
      const recovered = anchored && !child && recoverCheckpoint(session, view, createMessage);
      if (recovered) {
        const {seq, message} = recovered;
        logger.info({sessionId: agent.id, summarySeq: seq}, 'Recovered inline production checkpoint');
        const reference = receiptMessage(view, createMessage, seq);
        return {...decision, messages: [...decision.messages, message, reference]};
      }
      if (anchored && !child) admission = withReceipt(session, decision, view, createMessage);
      // Compaction is isolated inside the agent's mounted preset. Its revision may
      // differ from the host generation after a rolling update.
      const presets = agent.ctx?.get('agentPresets') || ctx.get('agentPresets');
      const service = name => presets?.serviceFor?.(agent, name) || agent.ctx?.get(name) || ctx.get(name);
      const meter = service('tokenMeter');
      const saved = pruneReceipts(session, anchored ? view : null, meter, canRetrieve);
      if (saved) logger.info({sessionId: agent.id, stateRev: view?.decision?.state_rev, child,
        estimatedTokensRemoved: saved}, 'Archived production receipts shortened');
      // Backoff applies only to model summaries. Reference pruning is local.
      if (!anchored || (retryAfter.get(session) || 0) > Date.now()) return admission;
      const engine = service('compaction');
      if (!meter?.measure || !engine?.compactRegion) return admission;
      const budget = historyBudget(view, assignment);
      const range = productionRange(session, meter.measure(session), budget);
      if (!range) return admission;
      retryAfter.set(session, Date.now() + 120_000);
      const guarded = productionCompactor(engine, isCurrent);
      const result = await guarded.compactRegion(range.start, range.end, agent, signal);
      signal.throwIfAborted();
      if (!isCurrent()) return decision;
      if (!result) {
        logger.info({sessionId: agent.id, event:'production_compaction', outcome:'not_committed',
          historyTokens: range.history, threshold: budget.threshold}, 'Production checkpoint not committed');
        return admission;
      }
      failures.delete(session);
      const latest = child ? null : current();
      logger.info({event:'production_compaction', outcome:'committed', sessionId: agent.id, historyTokens: range.history, retainedTokens: range.retained,
        threshold: budget.threshold, summarySeq: result.summarySeq, stateRev: latest?.decision.state_rev, child}, 'Production history compacted');
      const reference = child ? createMessage({
        source: {kind: 'benchforge/production-continue', form: 'notice',
          noticeKey: JSON.stringify(['benchforge/assignment', session.header.id, result.summarySeq])},
        content: [{type: 'text', text: 'Resume only your delegated work from the granted snapshot: ' + ownerKey +
          '. Check submitted jobs and local results before starting more work.'}],
      }) : receiptMessage(latest, createMessage, result.summarySeq);
      return {...decision, messages: [...decision.messages, reference]};
    } catch (error) {
      signal.throwIfAborted();
      retryAfter.set(session, Date.now() + 120_000);
      const count = (failures.get(session) || 0) + 1;
      failures.set(session, count);
      logger.warn({event:'production_compaction', outcome:'deferred', sessionId:agent.id, child,
        reason:error.message, code:error.code || 'checkpoint_error', consecutiveFailures:count,
        retryAt:retryAfter.get(session)}, 'Production compaction deferred');
      return admission;
    }
  };
}
