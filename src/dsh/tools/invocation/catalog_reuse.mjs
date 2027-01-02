import {stat, realpath} from 'node:fs/promises';
import path from 'node:path';
import {receiptKey} from './stage_tools.mjs';

// A production session pins its Python release. Plan schemas and recipes
// do not depend on a run revision. Workspace-aware queries additionally
// require the same receipt and the current owner-scoped registry revision.
const releaseSections = new Set(['plan_template', 'pipelines']);
const workspaceSections = new Set(['capabilities', 'tasks', 'templates']);

async function receiptVersion(directory) {
  try {
    const file = path.join(directory, 'result.json');
    if (await realpath(file) !== file) return;
    const info = await stat(file, {bigint: true});
    if (info.isFile()) return [info.dev, info.ino, info.size, info.ctimeNs].join('/');
  } catch {
    // A moved, missing or retired receipt is a cache miss.
  }
}

// Created per loaded plugin, after native approval and scope activation.
// Retain serialized values to prevent result rendering mutating future hits.
export function catalogReader(readRevision) {
  const sessions = new WeakMap();
  return async function read(tool, request, exec, access, invoke) {
    if (!access?.root_path || !access.session_id || access.session_id !== exec.agent?.session?.id) return invoke();
    const section = tool === 'pipeline_catalog' ? request.section ?? 'pipelines' : null;
    const stable = releaseSections.has(section);
    const registry = workspaceSections.has(section) || section === 'template_inventory';
    if (!stable && !registry && section !== 'protocol' &&
        !(tool === 'spatial_catalog' && request.section === 'graph')) return invoke();
    exec.signal?.throwIfAborted();
    const receipt = receiptKey(exec.agent);
    if (!receipt) return invoke();
    async function currentRevision() {
      try {
        const values = await readRevision?.(access, exec.signal);
        if (Array.isArray(values)) return JSON.stringify(values);
      } catch {
        exec.signal?.throwIfAborted();
      }
    }
    const revision = registry ? await currentRevision() : null;
    if (registry && revision === undefined) return invoke();
    const scope = JSON.stringify(access);
    let cache = sessions.get(exec.agent);
    if (cache?.scope !== scope) {
      cache = {scope, entries: new Map(), release: new Map(), pending: new Map()};
      sessions.set(exec.agent, cache);
    }
    // Object property order varies between model turns. Preserve array order,
    // value types and the entire payload, including long query suffixes.
    // Match benchmark.page defaults only where the Python catalog applies
    // them. A different query, filter, slice or selection remains a miss.
    const normalized = tool === 'pipeline_catalog' ? {...request, section} : request;
    if (registry || section === 'pipelines') {
      if (normalized.offset === 0) delete normalized.offset;
      if (normalized.limit === 12) delete normalized.limit;
    }
    const key = JSON.stringify([stable ? null : receipt, revision, tool, normalized], (_, value) => {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
      return Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]]));
    });
    const entries = stable ? cache.release : cache.entries;
    // Only coalesce within one receipt and approval scope. A failed,
    // aborted or uncacheable leader never supplies a follower's response.
    const pendingKey = JSON.stringify([receipt, key]);
    const pending = cache.pending.get(pendingKey);
    if (pending) {
      await pending;
      exec.signal?.throwIfAborted();
    }
    const prior = entries.get(key);
    if (prior && await receiptVersion(prior.directory) === prior.version &&
        receiptKey(exec.agent) === receipt) {
      exec.signal?.throwIfAborted();
      return {...JSON.parse(prior.json), reused_operation_id: prior.operation};
    }
    if (pending || sessions.get(exec.agent) !== cache || receiptKey(exec.agent) !== receipt) return invoke();
    let finish;
    cache.pending.set(pendingKey, new Promise(resolve => { finish = resolve; }));
    try {
      return await capture();
    } finally {
      cache.pending.delete(pendingKey);
      finish();
    }

    async function capture() {
      const value = await invoke();
      if (!value?.artifact_dir || typeof value.operation_id !== 'string' ||
          !/^[a-zA-Z0-9_-]+$/.test(value.operation_id) || value.error ||
          value.artifact_dir !== path.join(access.root_path, 'operations', value.operation_id) ||
          value.state && !['completed','succeeded'].includes(value.state)) return value;
      const json = JSON.stringify(value);
      if (json.length > 262144) return value;
      const version = await receiptVersion(value.artifact_dir);
      if (registry && revision !== await currentRevision()) return value;
      if (version && receiptKey(exec.agent) === receipt && !exec.signal?.aborted) {
        if (entries.size >= (stable ? 3 : 8)) entries.delete(entries.keys().next().value);
        entries.set(key, {directory:value.artifact_dir, operation:value.operation_id, version, json});
      }
      return value;
    }
  };
}
