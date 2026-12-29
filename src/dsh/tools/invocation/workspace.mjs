import fs from 'node:fs/promises';
import path from 'node:path';
import {currentAccessScope} from '../../access/context.mjs';

/** Check whether the candidate path resides within the specified workspace root directory. */
const within = (root, file) => {
  const relative = path.relative(root, file);
  return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
/** Identify expected query failures where files do not exist or intermediate path items are not directories. */
const missing = error => ['ENOENT', 'ENOTDIR'].includes(error.code);

// The child may read only a snapshot already granted to its own session.
// Resolve an explicit parent path (or an absent local relative path) against
// the latest grant. Keep local edits, ambiguous roots and symlinks untouched.
export async function grantedReference(file, agent, access, signal) {
  const header = agent?.session?.header;
  if (!access || header?.origin !== 'subagent' || !header.parentSession ||
      typeof file !== 'string' || !file || file.split(/[\\/]/).includes('..')) return;
  signal?.throwIfAborted();
  const row = access.get(header.id);
  if (row?.state !== 'active' || row.rootPath !== header.cwd ||
      row.parentSessionId !== header.parentSession) return;
  const parent = access.get(header.parentSession);
  if (!parent?.rootPath) return;
  if (!path.isAbsolute(file)) {
    try {
      await fs.lstat(path.resolve(header.cwd, file));
      return;
    } catch (error) {
      if (!missing(error)) throw error;
    }
  }
  const source = path.resolve(parent.rootPath, file);
  if (!within(parent.rootPath, source)) return;
  const matches = row.grants.filter(grant => grant.kind === 'input' &&
    grant.parentSessionId === header.parentSession && within(grant.source, source));
  if (!matches.length || new Set(matches.map(grant => grant.source)).size !== 1) return;
  const selected = matches.reduce((a, b) => a.revision >= b.revision ? a : b);
  const snapshot = path.resolve(selected.path, path.relative(selected.source, source));
  if (!within(selected.path, snapshot) || await fs.realpath(snapshot) !== snapshot) return;
  signal?.throwIfAborted();
  if ((await fs.stat(snapshot)).isFile()) return snapshot;
}

/** Convert secure absolute file references pointing to the current workspace into relative references; reject parent directory traversal and real path escapes. */
export async function workspaceReference(file, workspace, signal) {
  signal?.throwIfAborted();
  if (typeof file !== 'string' || !workspace || !path.isAbsolute(file) || !path.isAbsolute(workspace)) return;
  if (file.split(/[\\/]/).some(part => part === '..')) return;
  const root = path.resolve(workspace);
  if (within(root, path.resolve(file))) return;
  if (!currentAccessScope()) {
    try {
      await fs.stat(file);
      return;
    } catch (error) {
      if (!missing(error)) throw error;
    }
  }
  const parts = root.slice(path.parse(root).root.length).split(path.sep);
  // Three exact trailing directory components identify the workspace; no fuzzy
  // filename search, global filesystem scan, or deployment-specific spelling.
  if (parts.length < 3) return;
  const anchor = path.sep + parts.slice(-3).join(path.sep) + path.sep;
  const normalized = file.replaceAll(path.sep === '\\' ? '/' : '\\', path.sep);
  const index = normalized.indexOf(anchor);
  if (index < 0 || index !== normalized.lastIndexOf(anchor)) return;
  const relative = normalized.slice(index + anchor.length);
  const candidate = path.resolve(root, relative);
  if (!relative || !within(root, candidate)) return;
  try {
    const [actualRoot, actualFile, stat] = await Promise.all([fs.realpath(root), fs.realpath(candidate), fs.stat(candidate)]);
    signal?.throwIfAborted();
    if (within(actualRoot, actualFile) && stat.isFile()) return {absolute: candidate, relative};
  } catch (error) {
    if (!missing(error)) throw error;
  }
}

/** Bind relative image references to the session rather than retyping its root. */
/** Normalize file parameters only for supported read tools, preserving other parameters and native file diagnostic behavior. */
export async function resolveReadArguments(name, args, workspace, signal, agent, access) {
  if (!['read_image', 'read'].includes(name) || !args || typeof args !== 'object') return args;
  const granted = await grantedReference(args.file_path, agent, access, signal);
  if (granted) return {...args, file_path: granted};
  const reference = await workspaceReference(args.file_path, workspace, signal);
  return reference ? {...args, file_path: reference.absolute} : args;
}
