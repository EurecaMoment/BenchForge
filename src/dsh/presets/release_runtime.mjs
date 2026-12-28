import fs from 'node:fs/promises';
import {AsyncLocalStorage} from 'node:async_hooks';
import {setTimeout as delay} from 'node:timers/promises';

function benchForgeAgent(agent) {
  return agent?.session?.header?.agentPreset === 'benchforge' ||
    agent?.ctx?.get?.('agentPresets')?.composedPreset(agent.ctx) === 'benchforge';
}

// The native inbox tool lives outside the BenchForge Host. Only a sole, already
// dispatched wait can survive a session-operations update with no calls left to issue.
function nativeInboxWait(session, start) {
  if (!session.eventAt || session.seq < start + 3) return false;
  const call = session.eventAt(session.seq - 1);
  if (call?.type !== 'tool/call' || call.data.name !== 'wait_agent') return false;
  const response = session.eventAt(session.seq - 2);
  if (response?.type !== 'assistant/message') return false;
  const tools = response.data.message.content.filter(block => block.type === 'tool-call');
  return tools.length === 1 && tools[0].name === 'wait_agent' && tools[0].id === call.data.callId;
}

/** Wait for the model's tool roster to expire before replacing shared Host services. */
export function createReleaseBoundary(ctx, {timeoutMs = 45000, backendActive = activeBackendProcesses} = {}) {
  const inherited = new AsyncLocalStorage();
  const admitting = new WeakSet();
  let active = 0, gate, nextSteps, pending = false;
  const lifetime = new AbortController();
  ctx.effect(() => () => lifetime.abort(), 'benchforge-release-boundary');

  function openSteps(sessionOnly) {
    // A newly mounted observer missed step/start for models already generating.
    const agents = ctx.get('agents');
    return agents.list().some(agent => {
      if (!benchForgeAgent(agent)) return false;
      if (admitting.has(agent.session)) return true;
      const {openTurnStartSeq, lastStepBoundary} = agents.turnBoundaryOf(agent.session);
      return openTurnStartSeq != null && lastStepBoundary?.kind === 'start' &&
        lastStepBoundary.seq > openTurnStartSeq &&
        !(sessionOnly && nativeInboxWait(agent.session, lastStepBoundary.seq));
    });
  }

  ctx.on('session/event', (session, event) => {
    if (event.type === 'step/start' || event.type === 'turn/end') admitting.delete(session);
  });
  ctx.on('agent/pre-step', async (payload, next) => {
    const {agent, signal} = payload;
    if (!benchForgeAgent(agent)) return next();
    while (gate) await gate;
    lifetime.signal.throwIfAborted();
    signal.throwIfAborted();
    // An admitted step can still be assembling its prompt before step/start.
    const {session} = agent;
    admitting.add(session);
    let entered = false;
    try {
      // Finish the captured middleware chain before parking. Calling next() after
      // adoption would invoke session hooks whose service context has been disposed.
      const decision = await next();
      if (nextSteps && decision.kind === 'enter') {
        const {openTurnStartSeq, lastStepBoundary} = ctx.get('agents').turnBoundaryOf(agent.session);
        if (openTurnStartSeq != null && lastStepBoundary?.kind === 'end' &&
            lastStepBoundary.seq > openTurnStartSeq) {
          admitting.delete(session);
          await nextSteps;
          lifetime.signal.throwIfAborted();
          signal.throwIfAborted();
          admitting.add(session);
        }
      }
      entered = decision.kind === 'enter' && !signal.aborted;
      return decision;
    } finally {
      if (!entered) admitting.delete(session);
    }
  }, {prepend: true});
  ctx.on('tools/execute', async (exec, next) => {
    if (!exec.name?.startsWith('benchforge_') || inherited.getStore()) return next();
    while (gate) await gate;
    lifetime.signal.throwIfAborted();
    active++;
    try { return await inherited.run(true, next); }
    finally { active--; }
  }, {prepend: true});
  return async (operation, {changesToolRoster = true, sessionOnly = false} = {}) => {
    if (pending) throw new Error('Another BenchForge release is being applied');
    pending = true;
    const deadline = Date.now() + timeoutMs;
    const wait = async reason => {
      if (Date.now() >= deadline) throw new Error('BenchForge release deferred: ' + reason);
      await delay(50, undefined, {signal: lifetime.signal});
    };
    let resume, releaseSteps;
    try {
      // Under continuous load independent turns rarely finish at the same instant.
      // Keep in-flight tools admitted and bound the wait for the next step.
      while (changesToolRoster && openSteps(sessionOnly)) {
        if (sessionOnly && !nextSteps && deadline - Date.now() <= 12000)
          nextSteps = new Promise(resolve => { releaseSteps = resolve; });
        await wait('model steps are still open');
      }
      gate = new Promise(resolve => { resume = resolve; });
      while (active || await backendActive()) await wait('tool calls have not drained');
      lifetime.signal.throwIfAborted();
      if (changesToolRoster && openSteps(sessionOnly)) throw new Error('BenchForge release deferred: a model step started during drain');
      return await operation();
    } finally {
      pending = false;
      gate = undefined;
      nextSteps = undefined;
      resume?.();
      releaseSteps?.();
    }
  };
}

/** Catch Python invocations that predate installation of the release observer. */
export async function activeBackendProcesses() {
  if (process.platform !== 'linux') return false;
  const children = new Set();
  for (const thread of await fs.readdir('/proc/' + process.pid + '/task')) {
    const file = '/proc/' + process.pid + '/task/' + thread + '/children';
    const value = await fs.readFile(file, 'utf8').catch(error => {
      if (error.code === 'ENOENT') return '';
      throw error;
    });
    for (const pid of value.trim().split(/\s+/).filter(Boolean)) children.add(pid);
  }
  for (const pid of children) {
    const command = await fs.readFile('/proc/' + pid + '/cmdline').catch(error => {
      if (error.code === 'ENOENT' || error.code === 'ESRCH') return Buffer.alloc(0);
      throw error;
    });
    if (command.toString().split('\0').some(argument =>
        ['server.cli', 'server.operations', 'server.stage_review_cli', 'server.plan_request_cli'].includes(argument)))
      return true;
  }
  return false;
}

/** Retire storage owners fully before mounting their successor generation. */
export async function publishHostGeneration({ctx, root, profile, overlays, domainOwners, requiredIds,
  retiredIds = [], readPatches, reconcile}) {
  const next = structuredClone(overlays);
  // A preset is one native registration. Its registry leases previous generations
  // to resident agents. Never publish an intermediate preset with missing tools.
  const retiring = new Set([...domainOwners.map(component => component.id), ...retiredIds]);
  if (retiring.size) {
    const patches = structuredClone(readPatches('dsh', profile))
      .map(patch => patch.insert
        ? {...patch, insert: patch.insert.filter(row => !retiring.has(row.id))}
        : patch);
    await reconcile(root, patches, 'dsh', []);
    for (const component of domainOwners) {
      if ([...ctx.loader.entries()].some(entry => entry.options.id === component.id))
        throw new Error('Host still owns storage domain ' + component.storage_domain);
      const orphan = ctx.get('storageDomain').get(component.storage_domain);
      if (orphan) await orphan.close();
    }
  }
  // Loader disposal can mark old declaration objects disabled. Recover a fresh
  // snapshot before composing the replacement and retain the same native IDs.
  profile.overlays.splice(0, profile.overlays.length, ...structuredClone(next));
  let activationError;
  try { await reconcile(root, structuredClone(readPatches('dsh', profile)), 'dsh', requiredIds); }
  catch (error) { activationError = error; }
  if (activationError) {
    const requested = new Map(next.flatMap(patch => patch.insert || []).map(row => [row.id, row]));
    for (const entry of ctx.loader.entries()) {
      if (requiredIds.includes(entry.options.id) && requested.get(entry.options.id)?.disabled !== true &&
          entry.disabled && entry.fiber?.state === 4)
        await entry.update({disabled: false}, false, true);
    }
    // The native dependency graph can publish an implementation one microtask
    // after reconciliation judged a required dependent pending. Verify the
    // actual settled fibers before treating that transient state as a failure.
    const deadline = Date.now() + 5000;
    while (Date.now() < deadline) {
      await delay(50);
      await ctx.loader.await?.();
      const loaded = new Map([...ctx.loader.entries()].map(entry => [entry.options.id, entry]));
      if (requiredIds.every(id => loaded.get(id)?.fiber?.state === 2)) return;
    }
    throw activationError;
  }
}
