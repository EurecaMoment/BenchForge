import {waitWithSignal} from '../runtime/cancellation.mjs';

/** Close dispatch and reconcile the owned work when a production request stops. */
export function createProductionControl({ctx, projection, closures, cancelSceneWork, onError, timeoutMs, idleTimeoutMs = timeoutMs, now = Date.now, retryDelays = [0, 1000, 3000, 10000]}) {
  const timers = new Map(), closed = new Map(), aborts = new Map(), cleanup = new Map();
  const lifetime = new AbortController();
  const releasedChildren = new Set();
  const viewOf = agent => agent.coldView ?? projection.stateOf(agent.session).view;
  const inactive = new Set(['completed', 'cancelled', 'aborted', 'budget_exhausted', 'plan_superseded']);

  function parentOf(id) {
    const header = ctx.agents.get(id)?.session?.header;
    if (header?.parentSession) return header.parentSession;
    try { return ctx.get('benchforgeAccess')?.get(id)?.parentSessionId; }
    catch { return undefined; }
  }

  function rootId(id) {
    const seen = new Set();
    for (; id && !seen.has(id);) {
      seen.add(id);
      const parent = parentOf(id);
      if (!parent) return id;
      id = parent;
    }
    return undefined;
  }

  function closure(id, startedAt) {
    const resident = closed.get(id), persisted = closures.get(id);
    const row = resident && (!persisted || resident.startedAt > persisted.startedAt) ? resident : persisted || resident;
    return row && (!startedAt || startedAt <= row.startedAt) ? row : undefined;
  }

  function isClosedId(sessionId) {
    if (releasedChildren.has(sessionId)) return true;
    const id = rootId(sessionId);
    if (!id) return false;
    const root = ctx.agents.get(id);
    const started = root ? viewOf(root).productionStartedAt : timers.get(id)?.started;
    const record = closure(id);
    if (!record) return false;
    if (sessionId !== id) {
      // Reopening a conversation cannot revive children of the cancelled request.
      const child = ctx.get('benchforgeAccess')?.get(sessionId);
      if (!child || child.createdAt <= record.stoppedAt) return true;
    }
    return !started || started <= record.startedAt;
  }
  const isClosed = agent => isClosedId(agent.id);

  function disarm(id) {
    clearTimeout(timers.get(id)?.timer);
    timers.delete(id);
  }

  /** Bound a single cleanup call and retry transport interruptions for the same request. */
  async function reconcile(root, record) {
    const stop = lifetime.signal;
    let lastReceipt;
    for (const delay of retryDelays) {
      if (delay) {
        let timer;
        try { await waitWithSignal(new Promise(resolve => {timer = setTimeout(resolve, delay);}), stop); }
        finally { clearTimeout(timer); }
      }
      if (stop.aborted) return;
      try {
        const receipt = await cancelSceneWork(root, record.stoppedAt, AbortSignal.any([stop, AbortSignal.timeout(10000)]));
        lastReceipt = receipt;
        if (receipt?.task_code_pending_cancel > 0) continue;
        if (closure(root.id)?.startedAt > record.startedAt) return;
        const settled = {...record, cleanup: 'settled', receipt};
        await closures.put(root.id, settled);
        if (closed.get(root.id)?.startedAt === record.startedAt) closed.set(root.id, settled);
        return;
      } catch (error) {
        if (stop.aborted) return;
        if (error.status && ![408, 425, 429, 500, 502, 503, 504].includes(error.status)) {
          onError(error);
          break;
        }
        onError(error);
      }
    }
    if (!stop.aborted && !(closure(root.id)?.startedAt > record.startedAt)) {
      const unresolved = {...record, cleanup: 'unconfirmed', ...(lastReceipt ? {receipt:lastReceipt} : {})};
      await closures.put(root.id, unresolved);
      if (closed.get(root.id)?.startedAt === record.startedAt) closed.set(root.id, unresolved);
    }
  }

  function cancelAgent(agent, reason) {
    try { agent.cancel({kind: reason === 'user_cancelled' ? 'user' : 'parent'}, {keepInbox: false}); }
    catch (error) { onError(error); }
  }

  function settleChildren(root, view) {
    // The parent still owes the user a presentation. Retire only workers
    // created for this production request, never the entire conversation.
    if (view.state !== 'completed' || view.decision?.release_status !== 'released' ||
        !view.run || !view.productionStartedAt || !view.releasedAt) return;
    const access = ctx.get('benchforgeAccess');
    for (const member of ctx.agents.list()) {
      if (member.session?.header?.origin !== 'subagent' || rootId(member.id) !== root.id ||
          releasedChildren.has(member.id)) continue;
      const grant = access?.get(member.id);
      if (!grant?.parentSessionId || !(grant.createdAt >= view.productionStartedAt &&
          grant.createdAt <= view.releasedAt)) continue;
      if (grant.sceneAssignment?.plan_path && grant.sceneAssignment.plan_path !== view.plan) continue;
      releasedChildren.add(member.id);
      if (member.status === 'running' || member.inbox?.nextStep?.length || member.inbox?.nextTurn?.length)
        cancelAgent(member, 'released');
    }
  }

  function stop(root, reason, unclaimed) {
    const view = viewOf(root);
    if (lifetime.signal.aborted || !view.active || inactive.has(view.state) || rootId(root.id) !== root.id) return;
    if (closure(root.id, view.productionStartedAt)) return cleanup.get(root.id);
    const record = {sessionId: root.id, run: view.run, plan: view.plan, stage: view.stage,
      startedAt: view.productionStartedAt ?? view.startedAt, stoppedAt: now(), reason, cleanup: 'pending'};
    if (unclaimed) record.unclaimed = {
      revision:unclaimed.revision,
      tasks:unclaimed.tasks.map(task => ({id:task.task_id || task.id, step:task.step, operation:task.operation})),
    };
    closed.set(root.id, record);
    disarm(root.id);
    const admitted = aborts.get(root.id);
    admitted?.abort(new DOMException('Production request closed', 'AbortError'));
    for (const member of ctx.agents.list()) {
      if (rootId(member.id) === root.id) cancelAgent(member, reason);
    }
    const task = closures.put(root.id, record).then(() => reconcile(root, record)).catch(error => {
      if (!lifetime.signal.aborted) onError(error);
    }).finally(() => {if (cleanup.get(root.id) === task) cleanup.delete(root.id);});
    cleanup.set(root.id, task);
    return task;
  }

  function arm(agent) {
    if (lifetime.signal.aborted || rootId(agent.id) !== agent.id) return;
    const view = viewOf(agent), started = view.productionStartedAt;
    settleChildren(agent, view);
    const record = closure(agent.id, started);
    if (record) {
      disarm(agent.id);
      const needsCleanup = record.cleanup !== 'settled' || record.receipt?.task_code_pending_cancel > 0;
      if (!closed.has(agent.id) && needsCleanup && !cleanup.has(agent.id)) {
        closed.set(agent.id, record);
        const task = reconcile(agent, record).catch(error => {
          if (!lifetime.signal.aborted) onError(error);
        }).finally(() => {if (cleanup.get(agent.id) === task) cleanup.delete(agent.id);});
        cleanup.set(agent.id, task);
      }
      return;
    }
    if (!view.active || !started || inactive.has(view.state)) {
      disarm(agent.id);
      return;
    }
    // Bound idle time using durable receipt timestamps, including after hot reload.
    const lastGain = Math.max(started, view.productionProgress?.at ?? started);
    const deadline = Math.min(started + timeoutMs, lastGain + idleTimeoutMs);
    const remaining = deadline - now();
    if (remaining <= 0) {
      void stop(agent, 'production_deadline_exceeded');
      return;
    }
    const armed = timers.get(agent.id);
    if (armed?.started === started && armed.deadline === deadline) return;
    disarm(agent.id);
    if (aborts.get(agent.id)?.signal.aborted) aborts.delete(agent.id);
    const id = agent.id;
    const snapshot = {id, session:{header:agent.session.header}, coldView:view};
    const timer = setTimeout(() => {
      timers.delete(id);
      const current = ctx.agents.get(id) ?? snapshot;
      // Re-read the projection in case a receipt arrived at the timer boundary.
      arm(current);
    }, remaining);
    timer.unref?.();
    timers.set(agent.id, {timer, started, deadline});
  }

  // Restore ownership without starting a cold parent agent or advancing its review.
  async function ensure(id, signal) {
    const owner = rootId(id);
    if (!owner) throw new Error('Invalid production owner chain');
    const root = ctx.agents.get(owner);
    if (root) return arm(root);
    if (timers.get(owner)?.deadline > now()) return;
    const observation = await ctx.get('sessionQuery').observeSession(owner, {signal});
    try {
      const {header} = observation;
      const coldView = observation.projections?.values.benchforgeProduction;
      if (header.id !== owner || !coldView) throw new Error('Production owner projection unavailable');
      arm(ctx.agents.get(owner) ?? {id:owner,session:{header},coldView});
    } finally {
      observation[Symbol.dispose]();
    }
  }

  function signal(sessionId, external) {
    const id = rootId(sessionId);
    if (!id || isClosedId(sessionId)) return AbortSignal.abort();
    if (!aborts.has(id)) aborts.set(id, new AbortController());
    return AbortSignal.any([external, aborts.get(id).signal]);
  }

  return {arm, ensure, stop, isClosed, signal,
    isClosedId,
    receipt: id => isClosedId(id) ? closure(rootId(id)) : undefined,
    forget(agent) {
      releasedChildren.delete(agent.id);
      if (agent.id !== rootId(agent.id)) return;
      // Agent eviction does not end the request or its deadline.
      if (timers.has(agent.id) || cleanup.has(agent.id)) return;
      aborts.get(agent.id)?.abort();
      aborts.delete(agent.id);
      closed.delete(agent.id);
    },
    async dispose(){
      lifetime.abort();
      for (const id of timers.keys()) disarm(id);
      for (const item of aborts.values()) item.abort();
      await Promise.allSettled(cleanup.values());
    },
  };
}
