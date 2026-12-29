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

function productionReference(view, summarySeq, createMessage) {
  const {decision, plan, run, stage} = view;
  const work = decision.recovery_work;
  const reference = {plan, run, stage, state_rev: decision.state_rev, next_action: decision.next_action,
    recovery_revision: work?.revision, in_flight: decision.in_flight,
    outstanding: work?.tasks.slice(0, 8).map(({id, step, operation, completion}) =>
      ({id, step, operation, binding: completion.binding, tool: completion.tool}))};
  const text = 'Production receipt at checkpoint: ' + JSON.stringify(reference) +
    '. Use the latest saved decision and its recovery_work for exact item IDs, evidence and corrections. ' +
    'Newer receipts take precedence. Continue existing work without duplicating jobs.';
  return createMessage({source: {kind: 'benchforge/production-continue', form: 'notice',
    noticeKey: JSON.stringify(['benchforge/checkpoint',run,summarySeq])}, content: [{type: 'text', text}]});
}

/** Run native compaction after ordinary admission, leaving subagents and static reviews on their own policy. */
export function productionHistory({ctx, projection, logger, createMessage}) {
  const retryAfter = new WeakMap();
  return async function checkpoint({agent, signal}, decision) {
    const {session} = agent;
    if (decision.kind !== 'enter' || session.header.origin === 'subagent' ||
        (retryAfter.get(session) || 0) > Date.now()) return decision;
    const current = () => projection.stateOf(session).view;
    const view = current();
    if (!view.active || !view.plan || !view.run || view.state === 'completed' ||
        !Number.isSafeInteger(view.decision?.state_rev)) return decision;
    const {plan, run} = view;
    try {
      const recovered = recoverCheckpoint(session, view, createMessage);
      if (recovered) {
        const {seq, message} = recovered;
        logger.info({sessionId: agent.id, summarySeq: seq}, 'Recovered inline production checkpoint');
        const reference = productionReference(view, seq, createMessage);
        return {...decision, messages: [...decision.messages, message, reference]};
      }
      // Compaction is isolated inside the agent's mounted preset. Its revision may
      // differ from the host generation after a rolling update.
      const presets = agent.ctx?.get('agentPresets') || ctx.get('agentPresets');
      const service = name => presets?.serviceFor?.(agent, name) || agent.ctx?.get(name) || ctx.get(name);
      const meter = service('tokenMeter');
      const engine = service('compaction');
      if (!meter?.measure || !engine?.compactRegion) {
        throw new Error('Missing token meter or compaction service in the active preset');
      }
      signal.throwIfAborted();
      const range = productionRange(session, meter.measure(session));
      if (!range) return decision;
      // Bound repeated summary attempts when the provider is unavailable or a single tool result dominates.
      retryAfter.set(session, Date.now() + 120_000);
      const guarded = productionCompactor(engine, () => {
        const owner = current();
        return owner.active && owner.plan === plan && owner.run === run && owner.state !== 'completed'
          && Number.isSafeInteger(owner.decision?.state_rev);
      });
      const result = await guarded.compactRegion(range.start, range.end, agent, signal);
      signal.throwIfAborted();
      const latest = current();
      if (!result || !latest.active || latest.state === 'completed' || latest.run !== run ||
          latest.plan !== plan || !Number.isSafeInteger(latest.decision?.state_rev)) return decision;
      logger.info({sessionId: agent.id, historyTokens: range.history, retainedTokens: range.retained,
        summarySeq: result.summarySeq, stateRev: latest.decision.state_rev}, 'Production history compacted');
      const reference = productionReference(latest, result.summarySeq, createMessage);
      return {...decision, messages: [...decision.messages, reference]};
    } catch (error) {
      signal.throwIfAborted();
      retryAfter.set(session, Date.now() + 120_000);
      logger.warn({sessionId: agent.id, reason: error.message}, 'Production compaction deferred');
      return decision;
    }
  };
}
