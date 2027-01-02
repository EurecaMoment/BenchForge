import fs from 'node:fs/promises';
import path from 'node:path';

export class ApiError extends Error {
  /** Create workbench access error with HTTP response status. */
  constructor(message, status = 400) { super(message); this.status = status; }
}

/** Read JSON files; return null if the file does not exist, and propagate other read or parse errors. */
export async function readJson(file) {
  try { return JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
}

/** Check if path exists; convert only non-existence errors to false. */
export async function exists(file) {
  try { await fs.access(file); return true; }
  catch (error) { if (error.code === 'ENOENT') return false; throw error; }
}

/** Encode root directory identity and relative paths into opaque workbench record identifiers. */
export const token = (root, relative) => Buffer.from(JSON.stringify([root.id, relative])).toString('base64url');
/** Parse session scope and explicit workspace history view flags from request query parameters. */
export const scopeOf = (url, sessions = []) => ({session_id: url.searchParams.get('session_id') || '', session_ids: sessions,
  history: url.searchParams.get('scope') === 'workspace'});
/** Convert the current session or workspace history scope into query parameters required for subsequent links. */
export const scopeParams = (scope) => scope.history ? {scope: 'workspace'} : {session_id: scope.session_id};
/** Check if the record context belongs to the selected session family; workspace history scope may directly include all records. */
export const matchesSession = (context, scope) => scope.history || !!scope.session_id &&
  [scope.session_id, ...(scope.session_ids || [])].some((id) => context?.session_id === id || context?.session_ids?.includes(id));

/** Resolve the real location of paths, rejecting files outside registered workspaces. */
export async function inside(root, file) {
  const resolved = await fs.realpath(path.resolve(root.path, file));
  const relative = path.relative(root.path, resolved);
  if (relative === '..' || relative.startsWith('..' + path.sep) || path.isAbsolute(relative)) {
    throw new ApiError('Path is outside the registered workspace', 403);
  }
  return resolved;
}

/** Record identifiers in the decoding workbench; confirm the root directory remains registered and resolves restricted directories. */
export async function resolveToken(id, roots) {
  let parts;
  try { parts = JSON.parse(Buffer.from(id || '', 'base64url').toString()); }
  catch { throw new ApiError('Invalid record identity'); }
  if (!Array.isArray(parts) || parts.length !== 2 || parts.some((value) => typeof value !== 'string')) throw new ApiError('Invalid record identity');
  const root = roots.find((item) => item.id === parts[0]);
  if (!root) throw new ApiError('Workspace is no longer registered', 404);
  return {root, directory: await inside(root, parts[1])};
}

/** Verify the directory is not excluded by the scenario library policy, and search parent directories for request or state records belonging to the current session. */
export async function assertSessionDirectory(root, directory, scope) {
  const policy = await readJson(path.join(root.path, 'scene-library', 'policy.json'));
  if (policy?.enabled && (policy.excluded_paths || []).some((folder) => directory === folder || directory.startsWith(folder + path.sep)))
    throw new ApiError('The cube scene used by this artifact has been deleted; please recreate it.', 410);
  if (scope.history) return;
  let current = directory;
  while (current !== root.path) {
    const request = await readJson(path.join(current, 'request.json'));
    if (matchesSession(request?.context, scope)) return;
    const state = await readJson(path.join(current, 'state.json'));
    if (matchesSession(state?.context, scope)) return;
    const parent = path.dirname(current);
    if (parent === current) break;
    current = parent;
  }
  throw new ApiError('This artifact is not associated with the current conversation', 403);
}

/** Merge and deduplicate real root directories from registered and explicitly configured sources, returning only workspaces explicitly requested and still existing. */
export async function workspaceRoots(config, registered, requestedPath) {
  const roots = new Map();
  const inputs = [...registered, ...(config.workspacePaths || []).map((value) => ({id: 'path:' + value, path: value, title: path.basename(value)}))];
  for (const input of inputs) {
    try {
      const directory = await fs.realpath(input.path);
      if (!roots.has(directory)) roots.set(directory, {id: String(input.id), path: directory, title: input.title || path.basename(directory)});
    } catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
  const values = [...roots.values()];
  if (!requestedPath) return [];
  let resolved;
  try { resolved = await fs.realpath(requestedPath); }
  catch (error) { if (error.code === 'ENOENT') return []; throw error; }
  return values.filter((root) => root.path === resolved);
}
