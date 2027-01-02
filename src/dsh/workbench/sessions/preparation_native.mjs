import path from 'node:path';
import {SynthesisError, inside, nonempty} from './synthesis_contract.mjs';

const nativeIdleProbes = new WeakMap();
const NATIVE_ACTIVITY_PROBE_MS = 50;
export const TERMINAL_AGENT_STATUSES = new Set(['inactive', 'completed', 'terminated']);

/** Extract the native activity error name, message and optional code. */
function activityError(error) {
  return {name: error?.name || 'Error', message: error?.message || String(error),
    ...(error?.code !== undefined ? {code: error.code} : {})};
}

/** Bound the idle probe so an unresponsive read cannot stall status updates. */
function nativeIdleProbe(agent) {
  const cached = nativeIdleProbes.get(agent);
  if (cached?.state === 'pending') return cached;
  const probe = {state: 'pending'};
  let finishRead;
  let timer;
  // Reads await this bounded promise, never the Agent's unbounded promise.
  // Once timed out, subsequent reads of a pending probe return immediately.
  probe.readReady = new Promise(resolve => {
    finishRead = /** Clear the idle probe timer and release the pending wait. */ () => { clearTimeout(timer); resolve(); };
    timer = setTimeout(resolve, NATIVE_ACTIVITY_PROBE_MS);
  });
  nativeIdleProbes.set(agent, probe);
  try {
    probe.idlePromise = agent.whenIdle();
    if (!probe.idlePromise || typeof probe.idlePromise.then !== 'function') {
      probe.state = 'unknown';
      probe.reason = 'Agent.whenIdle() did not return a promise';
      finishRead();
    } else {
      // Exactly one completion listener for an unfinished Agent probe. Readers
      // reuse readReady instead of racing or reattaching to idlePromise.
      Promise.resolve(probe.idlePromise).then(() => {
        probe.state = 'settled'; finishRead();
      }, error => {
        probe.state = 'error'; probe.error = activityError(error); finishRead();
      });
    }
  } catch (error) {
    probe.state = 'error'; probe.error = activityError(error); finishRead();
  }
  return probe;
}

/** Inspect native ownership, idle state and model capabilities without mutating a batch. */
export function createPreparationNative(get, prompts) {
  // A terminal turn can still own a native operation or an enqueued followup.
  // Keep the same lease until both are drained, including after a Host restart.
  const pendingOperation = id => get('benchforgeCapture')?.continuation?.pendingOwner?.(id);

  /** Read child activity and idle acknowledgments with a bounded wait. */
  async function nativeActivity(agentId) {
    let agent;
    try {
      agent = get('agents')?.get(agentId);
      if (!agent) return {available: false, agentStatus: null, idleConfirmed: false, activityPending: null};
      const probe = typeof agent.whenIdle === 'function' ? nativeIdleProbe(agent) : undefined;
      if (probe) await probe.readReady;
      const agentStatus = typeof agent.status === 'string' ? agent.status : null;
      if (agent.inbox?.nextTurn?.length || agent.inbox?.nextStep?.length || pendingOperation(agentId))
        return {available:true, agentStatus, idleConfirmed:false, activityPending:true};
      if (!probe || probe.state === 'unknown') return {available: true, agentStatus,
        idleConfirmed: false, activityPending: agentStatus === 'running' ? true : null,
        reason: probe?.reason || 'Agent.whenIdle() is unavailable; agentStatus alone cannot confirm idle'};
      if (probe.state === 'error') return {available: true, agentStatus, idleConfirmed: false,
        activityPending: agentStatus === 'running' ? true : null, error: probe.error};
      const idleConfirmed = probe.state === 'settled' &&
        (agentStatus === 'idle' || TERMINAL_AGENT_STATUSES.has(agentStatus));
      return {available: true, agentStatus, idleConfirmed,
        activityPending: probe.state === 'pending' || agentStatus === 'running' ? true : idleConfirmed ? false : null};
    } catch (error) {
      return {available: Boolean(agent), agentStatus: null, idleConfirmed: false,
        activityPending: null, error: activityError(error)};
    }
  }

  /** Check one accepted child through the native session log without starting an Agent. */
  async function savedChildActivity(task, parentId, parentWorkspace, access, readCatalog, signal) {
    const unknown = {available: false, agentStatus: null, idleConfirmed: false, activityPending: null};
    const query = get('sessionQuery');
    if (!get('agents') || !query?.observeSession) return {...unknown, reason: 'Native session activity is unavailable'};
    try {
      const binding = access.get(task.childId);
      const outputRelative = path.relative(parentWorkspace, task.outputDirectory);
      const expectedOutput = path.resolve(binding.rootPath, outputRelative);
      const legacyOutput = path.join(binding.rootPath, 'tasks', 'preparation');
      if (binding.state !== 'active' || binding.parentSessionId !== parentId ||
          task.childWorkspace !== binding.rootPath || !inside(parentWorkspace, task.outputDirectory) ||
          !/^(tasks|synthesis)[\\/]/.test(outputRelative) ||
          ![expectedOutput, legacyOutput].includes(task.childOutputDirectory) ||
          !inside(binding.rootPath, expectedOutput)) {
        return {...unknown, reason: 'The saved preparation does not match the managed child workspace'};
      }
      const catalog = await readCatalog();
      if (!catalog.some(child => child.id === task.childId && child.mode === 'continuable')) {
        return {...unknown, reason: 'The native parent did not register this preparation child'};
      }
      const observed = await query.observeSession(task.childId, {signal, projectionMode: 'none'});
      try {
        signal?.throwIfAborted();
        const {header} = observed;
        if (header.id !== task.childId || header.parentSession !== parentId ||
            header.origin !== 'subagent' || header.cwd !== binding.rootPath) {
          return {...unknown, reason: 'The saved native child identity differs from the preparation'};
        }
        const {events} = observed;
        const assignment = events.find(event => event.type === 'user/message' &&
          event.data.source?.kind === 'user' && (!task.messageId || event.data.id === task.messageId));
        // Startup recovery can lack a returned message ID. Verify the original
        // native prompt names the reserved preparation directory in that case.
        const acceptedInput = task.messageId || (task.recovered && assignment?.data.content?.some(block =>
          block.type === 'text' && prompts.some(prefix => block.text.startsWith(prefix)) &&
          block.text.includes(`\nAssigned output directory: ${task.childOutputDirectory}\n`)));
        if (!assignment || !acceptedInput) return {...unknown, reason: 'The accepted preparation input is absent from the native log'};
        const boundary = events.findLast(event => event.type === 'turn/start' || event.type === 'turn/end');
        const step = events.findLast(event => event.type === 'step/start');
        const pending = Boolean(pendingOperation(task.childId)) || boundary?.type === 'turn/start' || events.some(event => event.seq > (boundary?.seq ?? -1) &&
          event.type === 'agent/inbox/spliced' && (event.data.inserted?.length || event.data.outcome === 'canceled'));
        const stop = boundary?.data?.reason?.kind;
        const idleConfirmed = boundary?.type === 'turn/end' &&
          ['completed','error','max-tokens','timeout','aborted','blocked'].includes(stop) &&
          assignment.seq < boundary.seq && step?.data.turn === boundary.data.turn && !pending;
        return {available: true, agentStatus: idleConfirmed ? stop : null, idleConfirmed,
          activityPending: pending, source: 'session_log', partial: idleConfirmed && stop !== 'completed',
          ...(idleConfirmed ? {} : {reason: 'The native child has no settled final turn'})};
      } finally { observed[Symbol.dispose](); }
    } catch (error) {
      signal?.throwIfAborted();
      return {...unknown, error: activityError(error)};
    }
  }

  /** Resolve available reasoning levels from the parent session model registry. */
  async function preparationReasoning(parent, task, signal) {
    const llm = parent.ctx?.get('llm') || get('llm');
    if (typeof llm?.resolveModelInfo !== 'function')
      throw new SynthesisError('The child model capability registry is unavailable', 503);
    const route = parent.session.requestHeader?.()?.config || parent.options;
    const provider = nonempty(task.provider ?? route?.provider, 'child provider');
    const model = nonempty(task.model ?? route?.model, 'child model');
    const info = await llm.resolveModelInfo(provider, model, signal);
    const supportedEfforts = info.reasoning?.efforts?.map(effort => effort.id) || [];
    const requestedEffort = task.reasoning_effort;
    if (requestedEffort !== undefined && !supportedEfforts.includes(requestedEffort))
      throw new SynthesisError(`The selected child model ${provider}/${model} does not support reasoning effort ${requestedEffort}`);
    const selection = {provider, model, supportedEfforts};
    if (info.reasoning?.defaultEffort) selection.providerDefaultEffort = info.reasoning.defaultEffort;
    if (requestedEffort) return {...selection, selectionMode: 'explicit_requested',
      requestedEffort, selectedEffort: requestedEffort, reason: 'Explicit task effort.'};
    if (task.model !== undefined) {
      // DSH inherits the parent effort only if the resolved route is identical.
      const inherits = provider === route?.provider && model === route?.model && route?.reasoningEffort;
      if (inherits) return {...selection, selectionMode: 'inherited_effort', selectedEffort: route.reasoningEffort,
        reason: 'The requested route matches the parent and inherits its effort.'};
      return {...selection, selectionMode: 'explicit_model_provider_default',
        reason: 'Use the requested model with its provider default.'};
    }
    const preferredEffort = 'low';
    const selectedEffort = [preferredEffort, 'minimal', 'none', 'off', 'medium', 'high', 'xhigh']
      .find(effort => supportedEfforts.includes(effort)) || supportedEfforts[0];
    if (selectedEffort) return {...selection, preferredEffort, selectedEffort,
      selectionMode: 'inherited_model_preparation_default', reason: 'Use a supported preparation effort.'};
    return {...selection, selectionMode: info.reasoning ? 'provider_default' : 'not_applicable',
      reason: 'No selectable effort was advertised.'};
  }

  return {nativeActivity, savedChildActivity, preparationReasoning};
}
