import {delegatedFocus, pruneReceipts, receiptMessage, withReceipt} from './production_focus.mjs';
import {toolPairingBalancedAfter, toolPairingBalancedBefore} from '@deepseek-ai/dsh-compaction';
import {productionCompactor, recoverCheckpoint} from './production_checkpoint.mjs';

// Only the replayed conversation counts. System prompts and tool definitions are fixed overhead.
const historyThreshold = 192 * 1024;
const recentHistory = 64 * 1024;

function productionRange(session, measurement) {
  const surface = session.surface.nodes;
  const {nodes} = measurement;
  if (!nodes.length || nodes.length !== surface.length ||
      nodes.some((node, index) => node.seq !== surface[index])) return null;
  const first = session.eventAt(surface[0])?.type === 'system/message' ? 1 : 0;
  let history = 0;
  for (let i = first; i < nodes.length; i++) history += nodes[i].tokens;
  if (history < historyThreshold || !toolPairingBalancedAfter(session, surface.at(-1))) return null;
  let retained = 0;
  let cut = nodes.length;
  while (cut > first && (retained < recentHistory || !toolPairingBalancedBefore(session, surface[cut]))) {
    retained += nodes[--cut].tokens;
  }
  if (cut <= first || history - retained < recentHistory ||
      !toolPairingBalancedBefore(session, surface[first])) return null;
  return {start: surface[first], end: surface[cut - 1], history, retained};
}

// Only resumed production and explicitly delegated workers use this policy.
export function productionHistory({ctx, projection, logger, createMessage}) {
  const retryAfter = new WeakMap();
  return async function checkpoint({agent, signal}, decision) {
    const {session} = agent;
    if (decision.kind !== 'enter') return decision;
    const child = session.header.origin === 'subagent';
    const current = () => projection.stateOf(session).view;
    let admission = decision;
    try {
      const assignment = child ? delegatedFocus(ctx, session) : null;
      if (child && !assignment) return decision;
      const view = child ? null : current();
      if (!child && (!view.active || !view.plan || !view.run || view.state === 'completed' ||
          !Number.isSafeInteger(view.decision?.state_rev))) return decision;
      signal.throwIfAborted();
      const {plan, run} = view ?? {};
      const ownerKey = JSON.stringify(assignment);
      const isCurrent = () => {
        if (child) return JSON.stringify(delegatedFocus(ctx, session)) === ownerKey;
        const owner = current();
        return owner.active && owner.plan === plan && owner.run === run && owner.state !== 'completed'
          && Number.isSafeInteger(owner.decision?.state_rev);
      };
      const recovered = !child && recoverCheckpoint(session, view, createMessage);
      if (recovered) {
        const {seq, message} = recovered;
        logger.info({sessionId: agent.id, summarySeq: seq}, 'Recovered inline production checkpoint');
        const reference = receiptMessage(view, createMessage, seq);
        return {...decision, messages: [...decision.messages, message, reference]};
      }
      if (!child) admission = withReceipt(session, decision, view, createMessage);
      // Compaction is isolated inside the agent's mounted preset. Its revision may
      // differ from the host generation after a rolling update.
      const presets = agent.ctx?.get('agentPresets') || ctx.get('agentPresets');
      const service = name => presets?.serviceFor?.(agent, name) || agent.ctx?.get(name) || ctx.get(name);
      const meter = service('tokenMeter');
      if ((retryAfter.get(session) || 0) > Date.now()) return admission;
      if (!child) {
        const saved = pruneReceipts(session, view, meter);
        if (saved) logger.info({sessionId: agent.id, stateRev: view.decision.state_rev,
          estimatedTokensRemoved: saved}, 'Archived production receipts shortened');
      }
      const engine = service('compaction');
      if (!meter?.measure || !engine?.compactRegion) return admission;
      const range = productionRange(session, meter.measure(session));
      if (!range) return admission;
      retryAfter.set(session, Date.now() + 120_000);
      const guarded = productionCompactor(engine, isCurrent);
      const result = await guarded.compactRegion(range.start, range.end, agent, signal);
      signal.throwIfAborted();
      if (!isCurrent()) return decision;
      if (!result) return admission;
      const latest = child ? null : current();
      logger.info({sessionId: agent.id, historyTokens: range.history, retainedTokens: range.retained,
        summarySeq: result.summarySeq, stateRev: latest?.decision.state_rev, child}, 'Production history compacted');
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
      logger.warn({sessionId: agent.id, reason: error.message}, 'Production compaction deferred');
      return admission;
    }
  };
}
