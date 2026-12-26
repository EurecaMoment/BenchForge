import fs from 'node:fs/promises';
import {AsyncLocalStorage} from 'node:async_hooks';
import {setTimeout as delay} from 'node:timers/promises';

/** Tools already executing finish before Host services release their state. */
export function createReleaseBoundary(ctx, {timeoutMs = 60000, backendActive = activeBackendProcesses} = {}) {
  const inherited = new AsyncLocalStorage();
  let active = 0, gate = Promise.resolve(), release;
  const lifetime = new AbortController();
  ctx.effect(() => () => lifetime.abort(), 'benchforge-release-boundary');
  ctx.on('tools/execute', async (exec, next) => {
    if (!exec.name?.startsWith('benchforge_') || inherited.getStore()) return next();
    await gate;
    lifetime.signal.throwIfAborted();
    active++;
    try { return await inherited.run(true, next); }
    finally { active--; }
  }, {prepend: true});
  return async operation => {
    if (release) throw new Error('Another BenchForge release is being applied');
    gate = new Promise(resolve => { release = resolve; });
    const deadline = Date.now() + timeoutMs;
    try {
      while (active || await backendActive()) {
        if (Date.now() >= deadline) throw new Error('Current BenchForge tool calls have not drained');
        await delay(500, undefined, {signal: lifetime.signal});
      }
      lifetime.signal.throwIfAborted();
      return await operation();
    } finally {
      const resume = release;
      release = undefined;
      resume();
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
  const retiring = new Set([...domainOwners.map(component => component.id), ...retiredIds]);
  profile.overlays.splice(0, profile.overlays.length, ...structuredClone(next));
  if (retiring.size) {
    const patches = structuredClone(readPatches('dsh', profile))
      .map(patch => patch.insert ? {...patch, insert: patch.insert.flatMap(row => {
        if (retiring.has(row.id)) return [];
        const plugins = row.config?.plugins;
        return Array.isArray(plugins)
          ? [{...row, config: {...row.config, plugins: plugins.filter(plugin => !retiring.has(plugin.id))}}]
          : [row];
      })} : patch);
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
