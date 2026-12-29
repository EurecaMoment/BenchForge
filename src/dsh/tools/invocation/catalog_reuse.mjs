import {stat, realpath} from 'node:fs/promises';
import path from 'node:path';
import {receiptKey} from './stage_tools.mjs';

// Only release-owned catalogs. Inventory, custom templates, live status,
// evidence, files, simulations and writes must consult their actual owners.
const sections = new Set(['protocol', 'plan_template', 'capabilities', 'tasks', 'pipelines']);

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
export function catalogReader() {
  const sessions = new WeakMap();
  return async function read(tool, request, exec, access, invoke) {
    const eligible = tool === 'pipeline_catalog' ? sections.has(request.section ?? 'pipelines') :
      tool === 'spatial_catalog' && request.section === 'graph';
    if (!eligible || !access?.root_path || access.session_id !== exec.agent?.session?.id) return invoke();
    exec.signal?.throwIfAborted();
    const receipt = receiptKey(exec.agent);
    if (!receipt) return invoke();
    const scope = JSON.stringify([receipt, access]);
    let cache = sessions.get(exec.agent);
    if (cache?.scope !== scope) {
      cache = {scope, entries: new Map()};
      sessions.set(exec.agent, cache);
    }
    // Object property order varies between model turns. Preserve array order,
    // value types and the entire payload, including long query suffixes.
    const key = JSON.stringify([tool, request], (_, value) => {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
      return Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]]));
    });
    const prior = cache.entries.get(key);
    if (prior && await receiptVersion(prior.directory) === prior.version &&
        receiptKey(exec.agent) === receipt) {
      exec.signal?.throwIfAborted();
      return {...JSON.parse(prior.json), reused_operation_id: prior.operation};
    }
    const value = await invoke();
    if (!value?.artifact_dir || typeof value.operation_id !== 'string' ||
        !/^[a-zA-Z0-9_-]+$/.test(value.operation_id) || value.error ||
        value.artifact_dir !== path.join(access.root_path, 'operations', value.operation_id) ||
        value.state && !['completed','succeeded'].includes(value.state)) return value;
    const json = JSON.stringify(value);
    if (json.length > 262144) return value;
    const version = await receiptVersion(value.artifact_dir);
    if (version && receiptKey(exec.agent) === receipt && !exec.signal?.aborted) {
      if (cache.entries.size >= 8) cache.entries.delete(cache.entries.keys().next().value);
      cache.entries.set(key, {directory:value.artifact_dir, operation:value.operation_id, version, json});
    }
    return value;
  };
}
