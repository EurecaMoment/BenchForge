import path from 'node:path';
import {within} from './workspaces.mjs';

/** Revoke only the default sidebar entries registered by the legacy plugin for a single session; files and DSH sessions are managed by their respective hosts. */
export async function retireSessionRegistrations(store, registry) {
  const byPath = new Map([...store.table.entries()].map(([, row]) => [row.rootPath, row]));
  for (const entry of registry.list()) {
    const row = byPath.get(entry.path);
    if (!row || row.registeredProject || row.state !== 'active' || row.hostId !== store.hostId || row.ownerId !== store.ownerId ||
        row.rootPath !== path.join(store.workspaceRoot, row.workspaceId) ||
        entry.title !== 'BenchForge' || entry.sessionIds.length !== 1 || entry.sessionIds[0] !== row.sessionId) continue;
    // Legacy workbench artifact links include registry IDs. Save IDs first to ensure existing links remain resolvable during migration retries.
    await store.table.put(row.sessionId, {...row, artifactRootId: entry.id});
    await registry.delete(entry.id);
  }
}

/** Provide the file root directory for the current session family from managed bindings; other explicit workspaces continue to be managed by DSH. */
export function lookupWorkspaceRoots(store, registry, sessionIds, configuredPaths = []) {
  const publicRoots = [...registry.list(), ...configuredPaths.map(directory => ({
    id: 'path:' + directory, path: directory, title: path.basename(directory),
  }))];
  const boundRoots = new Map();
  for (const id of new Set(sessionIds)) {
    const row = id && store.table.get(id);
    if (!row || row.state !== 'active' || row.hostId !== store.hostId || row.ownerId !== store.ownerId ||
        (!row.registeredProject && row.rootPath !== path.join(store.workspaceRoot, row.workspaceId))) continue;
    const registered = publicRoots.find(entry => entry.path === row.rootPath);
    boundRoots.set(row.rootPath, {id: row.artifactRootId || registered?.id || row.workspaceId,
      path: row.rootPath, title: registered?.title || 'BenchForge'});
  }
  return [...boundRoots.values(), ...publicRoots.filter(root => !boundRoots.has(root.path) && !within(store.workspaceRoot, root.path))];
}
