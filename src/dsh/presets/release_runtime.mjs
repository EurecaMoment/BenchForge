import fs from 'node:fs/promises';
import {AsyncLocalStorage} from 'node:async_hooks';
import {setTimeout as delay} from 'node:timers/promises';
import {holdAfterBatch} from '../tools/invocation/resident.mjs';

function benchForgeAgent(agent) {
  return agent?.session?.header?.agentPreset === 'benchforge' ||
    agent?.ctx?.get?.('agentPresets')?.composedPreset(agent.ctx) === 'benchforge';
}

// Session and capture services are injected into the preset tool plugins.
// Retiring either temporarily unregisters those plugins, including on rollback.
export function releaseOptions(changed) {
  return {
    changesToolRoster: changed.some(id => id !== 'benchforge-workbench-ui'),
    replacesAccess: changed.includes('benchforge-access'),
    // These plugins are generation-pinned. They own neither native approvals
    // nor the resident executor. Keep access-host changes on the full drain.
    preservesNativeApproval: changed.every(id => [
      'benchforge-session-operations', 'benchforge-tools', 'spatial-learning-tools', 'benchforge-invocation',
    ].includes(id)),
    sessionOnly: changed.length === 1 && changed[0] === 'benchforge-session-operations',
  };
}

// These tools live in the native host. Only an outstanding approval on the
// first call, with native read-only siblings, can outlive session operations.
// The native approval owner keeps its decision and the original audit trail.
const nativeReads = new Set(['read', 'glob', 'grep']);
function nativeApproval(session, index, request) {
  const call = session.eventAt(index - 1);
  const response = session.eventAt(index - 2);
  if (!request?.callId || call?.type !== 'tool/call' ||
      request.callId !== call.data.callId || request.toolName !== call.data.name ||
      response?.type !== 'assistant/message') return false;
  const tools = response.data.message.content.filter(block => block.type === 'tool-call');
  return tools[0]?.id === request.callId && tools[0].name === request.toolName &&
    (request.toolName === 'bash' || nativeReads.has(request.toolName)) &&
    tools.slice(1).every(tool => nativeReads.has(tool.name)) &&
    tools.every(tool => tool.id) && new Set(tools.map(tool => tool.id)).size === tools.length;
}

// A single already-dispatched harness job is independent of session operations.
// Match the actual call before allowing its lease to span an update.
function nativeWait(session, start, approvalOnly = false) {
  if (!session.eventAt || session.seq < start + 3) return false;
  let index = session.seq - 1;
  while (index > start && session.eventAt(index)?.type === 'agent/inbox/spliced') index--;
  const tail = session.eventAt(index);
  if (tail?.type === 'approval/asked' && index >= start + 3)
    return nativeApproval(session, index, tail.data);
  if (approvalOnly) return false;
  const job = tail?.type === 'job/registered' ? tail.data : null;
  const call = job ? session.eventAt(--index) : tail;
  if (call?.type !== 'tool/call') return false;
  if (job) {
    if (job.kind !== 'bash' || call.data.name !== 'bash' ||
        job.toolCall?.callId !== call.data.callId || job.toolCall.rootCallId !== call.data.callId) return false;
  } else if (call.data.name !== 'wait_agent') return false;
  const response = session.eventAt(index - 1);
  if (response?.type !== 'assistant/message') return false;
  const tools = response.data.message.content.filter(block => block.type === 'tool-call');
  return tools.length === 1 && tools[0].name === call.data.name && tools[0].id === call.data.callId;
}

/** Wait for the model's tool roster to expire before replacing shared Host services. */
export function createReleaseBoundary(ctx, {timeoutMs = 45000, backendActive, backendSnapshot = backendProcesses} = {}) {
  const inherited = new AsyncLocalStorage();
  const admitting = new WeakSet();
  const parked = new WeakSet();
  let active = 0, preparing = 0, gate, nextSteps, pending = false;
  let heldBatches;

  function holdResident(agent) {
    if (!heldBatches) return false;
    const {session} = agent;
    if (heldBatches.has(session)) return true;
    const barrier = nextSteps;
    const release = holdAfterBatch(agent, () => park(session, barrier));
    if (!release) return false;
    heldBatches.set(session, release);
    return true;
  }

  async function park(session, barrier) {
    if (!barrier || barrier !== nextSteps) return;
    parked.add(session);
    try { await barrier; }
    finally { parked.delete(session); }
  }

  const lifetime = new AbortController();
  ctx.effect(() => () => lifetime.abort(), 'benchforge-release-boundary');

  let pendingStep;
  function openSteps(sessionOnly, preservesNativeApproval) {
    // A newly mounted observer missed step/start for models already generating.
    const agents = ctx.get('agents');
    return agents.list().some(agent => {
      if (!benchForgeAgent(agent)) return false;
      // Idle agents may retain a step/start from an interrupted turn.
      if (agent.status === 'idle' || parked.has(agent.session)) return false;
      holdResident(agent);
      if (admitting.has(agent.session)) {
        pendingStep = 'admission';
        return true;
      }
      const {openTurnStartSeq, lastStepBoundary} = agents.turnBoundaryOf(agent.session);
      const started = openTurnStartSeq != null && lastStepBoundary?.kind === 'start' &&
        lastStepBoundary.seq > openTurnStartSeq;
      if (started && (sessionOnly || preservesNativeApproval) &&
          nativeWait(agent.session, lastStepBoundary.seq, !sessionOnly)) return false;
      // A driver can be resolving tools before pre-step or between two steps.
      if (!started && agent.status !== 'running') return false;
      const last = agent.session.eventAt?.(agent.session.seq - 1);
      pendingStep = [agent.session.header?.id, agent.status, last?.type, last?.data?.name].filter(Boolean).join('/');
      return true;
    });
  }

  // Newly created drivers must also wait before tools.resolve(), which runs
  // before agent/pre-step and cannot refresh a partially assembled tool set.
  ctx.on('agent/created', async ({agent}) => {
    if (benchForgeAgent(agent) && gate) await gate;
  }, {prepend: true});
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
    preparing++;
    let entered = false;
    try {
      // The native driver has already resolved this step's tools. Let it use
      // those exact registrations before retiring the host generation.
      const decision = await next();
      entered = decision.kind === 'enter' && !signal.aborted;
      return decision;
    } finally {
      preparing--;
      if (!entered) admitting.delete(session);
    }
  }, {prepend: true});
  // The harness commits post-execute results in model order. Hold only the
  // last root result, after its body and policies have finished. Parking in
  // pre-step would let tools.resolve() capture registrations we then retire.
  ctx.on('tools/post-execute', async (exec, result, next) => {
    const decision = await next();
    if (!nextSteps || exec.parent || !benchForgeAgent(exec.agent)) return decision;
    const {session} = exec.agent;
    // New drivers can join while another step is draining. A resident
    // executor must cross its batch boundary before its host can be retired.
    if (holdResident(exec.agent)) return decision;
    const {lastStepBoundary} = ctx.get('agents').turnBoundaryOf(session);
    if (lastStepBoundary?.kind !== 'start' || !session.eventAt) return decision;
    for (let seq = session.seq - 1; seq > lastStepBoundary.seq; seq--) {
      const event = session.eventAt(seq);
      if (event?.type !== 'assistant/message') continue;
      const last = event.data.message.content.findLast(block => block.type === 'tool-call');
      if (last?.id === exec.callId && last.name === exec.name) {
        await park(session, nextSteps);
      }
      break;
    }
    return decision;
  }, {prepend: true});
  ctx.on('tools/execute', async (exec, next) => {
    if (!exec.name?.startsWith('benchforge_') || inherited.getStore()) return next();
    while (gate) await gate;
    lifetime.signal.throwIfAborted();
    active++;
    try { return await inherited.run(true, next); }
    finally { active--; }
  }, {prepend: true});
  return async (operation, {changesToolRoster = true, sessionOnly = false, replacesAccess = false,
                            preservesNativeApproval = false} = {}) => {
    if (pending) throw new Error('Another BenchForge release is being applied');
    pending = true;
    const deadline = Date.now() + timeoutMs;
    const wait = async reason => {
      if (Date.now() >= deadline) {
        const detail = reason === 'model steps are still open' && pendingStep ? ' (' + pendingStep + ')' : '';
        throw new Error('BenchForge release deferred: ' + reason + detail);
      }
      await delay(50, undefined, {signal: lifetime.signal});
    };
    let resume, releaseSteps;
    const reservations = [];
    try {
      if (changesToolRoster) {
        if (replacesAccess) heldBatches = new Map();
        nextSteps = new Promise(resolve => { releaseSteps = resolve; });
        while (openSteps(sessionOnly, preservesNativeApproval && !replacesAccess)) await wait('model steps are still open');
      }
      gate = new Promise(resolve => { resume = resolve; });
      if (changesToolRoster) {
        // Claim idle drivers synchronously before the first await. Native
        // maintenance preserves their inbox and replays any wake after release.
        for (const agent of ctx.get('agents').list()) {
          if (agent.status !== 'idle' || !benchForgeAgent(agent)) continue;
          try {
            reservations.push(agent.runMaintenance(() => gate));
          } catch (cause) {
            throw new Error('BenchForge release deferred: an idle agent is under maintenance', {cause});
          }
        }
      }
      // Our hooks hold every new root dispatch at the gate. Only invocations
      // already in progress can predate those hooks. A background collector
      // may keep starting independent processes for the entire experiment.
      const draining = backendActive || await backendDrain(backendSnapshot);
      while (preparing || active || await draining()) await wait('tool calls have not drained');
      lifetime.signal.throwIfAborted();
      if (changesToolRoster && openSteps(sessionOnly, preservesNativeApproval && !replacesAccess)) throw new Error('BenchForge release deferred: a model step started during drain');
      return await operation();
    } finally {
      if (heldBatches) {
        for (const release of heldBatches.values()) release();
        heldBatches = undefined;
      }
      pending = false;
      gate = undefined;
      nextSteps = undefined;
      resume?.();
      releaseSteps?.();
      await Promise.allSettled(reservations);
    }
  };
}

async function backendDrain(snapshot) {
  const initial = await snapshot();
  return async () => {
    if (!initial.size) return false;
    const current = await snapshot(initial);
    for (const identity of initial) if (current.has(identity)) return true;
    return false;
  };
}

/** Use the PID and Linux process start ticks to distinguish a recycled PID. */
async function backendProcesses(initial) {
  const identities = new Set();
  if (process.platform !== 'linux') return identities;
  if (initial) {
    for (const key of initial) {
      const pid = key.split(':')[0];
      if (await processIdentity(pid) === key) identities.add(key);
    }
    return identities;
  }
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
        ['server.cli', 'server.operations', 'server.stage_review_cli', 'server.plan_request_cli'].includes(argument))) {
      const identity = await processIdentity(pid);
      if (identity) identities.add(identity);
    }
  }
  return identities;
}

async function processIdentity(pid) {
  try {
    const stat = await fs.readFile('/proc/' + pid + '/stat', 'utf8');
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
    return fields[0] === 'Z' ? null : pid + ':' + fields[19];
  } catch (error) {
    if (error.code !== 'ENOENT' && error.code !== 'ESRCH') throw error;
    return null;
  }
}

export async function activeBackendProcesses() {
  return (await backendProcesses()).size > 0;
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
