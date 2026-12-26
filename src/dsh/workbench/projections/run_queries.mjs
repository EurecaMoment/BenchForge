import path from 'node:path';
import {executePython} from '../../host/python_process.mjs';
import {ApiError, inside, matchesSession, readJson, resolveToken, token} from '../../host/session_scope.mjs';

const PIPELINE_TOOLS = new Set(['pipeline_run', 'pipeline_status', 'pipeline_artifacts', 'pipeline_repair_plan']);

/** Batch read database snapshots for the current workspace and trusted session families in one go, without using file copies as a state fallback. */
export async function queryRunSnapshots(config, root, scope, runs, signal, view = 'summary') {
  const paths = [...new Set(runs)];
  if (!paths.length) return new Map();
  if (!['summary', 'detail'].includes(view) || view === 'detail' && paths.length !== 1)
    throw new Error('Pipeline detail requires one run; batches use summary');
  const sessions = [...new Set([scope.session_id, ...(scope.session_ids || [])].filter(Boolean))];
  const args = ['-B', '-m', 'server.workbench_runs', '--workspace', root.path,
    '--sessions', JSON.stringify(sessions), '--runs', JSON.stringify(paths), '--view', view];
  if (scope.history) args.push('--history');
  if (config.productionConfig) args.push('--config', config.productionConfig);
  const {stdout} = await (config._executePython || executePython)(config.productionPython, args,
    {signal, timeout: 12000, maxBuffer: (view === 'detail' ? 20 : 16) * 1024 * 1024});
  const result = JSON.parse(stdout);
  if (!Array.isArray(result.runs)) throw new Error('Invalid authoritative run response');
  const requested = new Set(paths.map(value => path.resolve(root.path, value)));
  for (const row of result.runs) {
    if (!requested.has(row.run) || row.authority !== 'postgresql' || !row.state ||
        !matchesSession({session_id: row.session_id}, scope))
      throw new Error('Authoritative run response does not match its query scope');
  }
  return new Map(result.runs.map(row => [row.run, row]));
}

/** Read the authoritative state of a single run; paths that are unregistered or do not belong to the current session uniformly return not found. */
export async function readRunSnapshot(config, root, scope, directory, signal) {
  const records = await queryRunSnapshots(config, root, scope, [directory], signal, 'detail');
  const record = records.get(directory);
  if (!record) throw new ApiError('No authoritative pipeline state is available for this conversation', 404);
  return record;
}

/** Extract run references from the bounded operation ledger, then batch query once; files provide only references and artifact content. */
export async function operationRunEntries(config, root, scope, rows, signal) {
  const entries = [];
  for (const row of rows) {
    signal?.throwIfAborted();
    const entry = {row};
    entries.push(entry);
    if (!matchesSession({session_id: row.session_id}, scope)) continue;
    try {
      entry.directory = await inside(root, row.artifact);
      entry.request = await readJson(path.join(entry.directory, 'request.json')) || {};
      if (row.tool === 'pipeline_plan' || row.tool === 'plan') {
        entry.result = await readJson(path.join(entry.directory, 'result.json')) || {};
      }
      if (!PIPELINE_TOOLS.has(row.tool)) continue;
      const requested = entry.request.arguments?.run
        || (await readJson(path.join(entry.directory, 'result.json')))?.run
        || path.join(entry.directory, 'pipeline_run');
      entry.folder = await inside(root, requested);
      entry.id = token(root, path.relative(root.path, entry.folder));
    } catch (error) {
      if (signal?.aborted || error.name === 'AbortError') throw error;
      entry.error = error;
    }
  }
  const candidates = entries.filter(entry => entry.folder && !entry.error);
  try {
    const records = await queryRunSnapshots(config, root, scope, candidates.map(entry => entry.folder), signal);
    for (const entry of candidates) entry.snapshot = records.get(entry.folder);
  } catch (error) {
    if (signal?.aborted || error.name === 'AbortError') throw error;
    for (const entry of candidates) entry.error = error;
  }
  return entries;
}

/** Parse run identifiers and validate session ownership, reading pipeline status, artifact manifests, repair records, and plans. */
export function createRunReader({manifest, tailJsonl, publicPlan, runProducts}) {
  /** Retrieve status from the database, then read display artifacts from the authorized run directory. */
  return async function readRun(id, roots, config, signal, scope) {
    const {root, directory} = await resolveToken(id, roots);
    const {state, plan, updated_at, authority} = await readRunSnapshot(config, root, scope, directory, signal);
    const [artifacts, repairs] = await Promise.all([
      manifest(directory, config.maxArtifacts, signal),
      tailJsonl(path.join(directory, 'repair-plans.jsonl'), config.maxArtifacts, signal),
    ]);
    return {id, label: path.relative(root.path, directory).split(path.sep).join('/'), workspace: root.title,
      authority, updated_at, state: Object.fromEntries(['state', 'run_id', 'next', 'missing_binding', 'step']
        .filter(key => key in state).map(key => [key, state[key]])),
      steps: Object.entries(state.steps || {}).map(([key, value]) => ({id: key, state: value.state,
        error: value.error, artifact_id: value.artifact?.artifact_id})),
      plan: publicPlan(plan), scene_ids: pipelineSceneIds(state), stage_artifacts: await runProducts(id, root, directory, state, plan, scope),
      plan_source: plan ? {plan_path: path.join(directory, 'plan.json'), run_id: id} : null,
      artifacts: artifacts.artifacts, artifact_total: artifacts.total, artifact_counts: artifacts.counts,
      artifacts_truncated: artifacts.truncated, repairs: repairs.rows, repair_total: repairs.total};
  };
}

/** Collect all valid scenario run identifiers from authoritative pipeline results for per-scenario authorization. */
export function pipelineSceneIds(state) {
  const ids = new Set();
  /** Add unique scene identifiers from nested step results. */
  const collect = (result) => {
    if (!result) return;
    if (typeof result.run_id === 'string' && /^sf_[a-zA-Z0-9_-]+$/.test(result.run_id)) ids.add(result.run_id);
    for (const scene of Array.isArray(result.scenes) ? result.scenes : []) {
      if (typeof scene?.run_id === 'string' && /^sf_[a-zA-Z0-9_-]+$/.test(scene.run_id)) ids.add(scene.run_id);
    }
    for (const step of Object.values(result.steps || {})) collect(step.result);
  };
  for (const step of Object.values(state?.steps || {})) collect(step.result);
  return [...ids];
}
