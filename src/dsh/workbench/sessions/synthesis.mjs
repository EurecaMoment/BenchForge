import {historic} from '../../production/legacy_input.mjs';

import {SynthesisError, inside, nonempty} from './synthesis_contract.mjs';
import {createPreparationNative, TERMINAL_AGENT_STATUSES} from './preparation_native.mjs';
import fs from 'node:fs/promises';
import {constants} from 'node:fs';
import path from 'node:path';
import {sameWorkspacePath} from '../../production/receipts.mjs';
import {randomUUID} from 'node:crypto';
import {isDeepStrictEqual} from 'node:util';
import {readChildCatalog} from '../../host/session_family.mjs';
import {buildSceneAssignments, readSceneDispatch} from './scene_dispatch.mjs';
import {buildCollectionAssignments, readCollectionDispatch, sameCollectionWork} from './collection_dispatch.mjs';

const queues = new Map();
const MAX_START_ATTEMPTS = 2;
const MAX_SCENE_NO_PROGRESS = 3;
const nativeCapacityMessage = /^subagent limit reached \(active child limit: \d+\)/;
const canStart = task => !task.ownerBatchKey && !task.scenePaused && (task.state === 'pending' ||
  task.state === 'failed' && ((task.startAttempts || 0) < MAX_START_ATTEMPTS || nativeCapacityMessage.test(task.error)));
const SCHEMA = 'benchforge.synthesis-sessions/v1';
const SCENE_PERSONA = 'You independently own a formal scene. Use the same specifications as the parent process to complete construction, rendering self-checks, asset publishing, formal collection, revision, and acceptance into the repository.'
  + 'Check official service receipts, retaining generated assets and jobs. Read the original plan snapshot; fill scene_plan.path with the plan_path from host authorization.';
const PERSONA = `You are a BenchForge preparation worker for one self-contained artifact assignment. Read the supplied frozen plan, contracts and relevant saved evidence. Write deliverables only inside the assigned output directory. Scene preview scratch is in the separate tasks/scene-preview/work directory under your session root. Start file operations by changing to that directory and using explicit paths; preserve parent plans, scene selections, runner state, accepted artifacts and other workers' files.
At the start of file work, batch-copy the supplied source scripts or programs into your directory and save manifest.json with status preparing, the working artifact paths and known missing inputs. List distributable dependencies as relative paths in the handoff_files array. Use the supplied source paths instead of rediscovering the workspace or checking the whole production chain first. On recovery, preserve saved edits and continue the existing working copies. If a source is actually missing, record its exact path and continue the already determined scope; when no source was supplied, save the known design or script scaffold and preparing manifest first.
Apply the smallest concrete patch. Locate and batch-read only the functions or sections needed for it, then save known changes as you work. For scene design, persist the title, descriptive summary and program draft before investigating unresolved structure. If an exact input or required structure remains unknown, state the specific question or missing field in the manifest and hand off the completed scope; do not delay all saved preparation while trying to validate the entire production pipeline.
Keep verification proportional to the actual change and unresolved evidence. Do not add complex SHA checks or compute checksums for every input, PNG, output and receipt. Preserve supplied native identities and use necessary file size/mtime version bindings. Serialize JSON/JSONL directly with explicit UTF-8 writes; do not re-read every newly written record just to check serialization. Do not repeatedly scan directories, poll unchanged state or revalidate unrelated completed stages. Run only the checks needed for the patch and its source/production boundary; broaden checks when a concrete failure requires it.
Preparation is complete when the requested edits or design artifacts are saved, checks proportional to those changes have run, and an honest manifest reports artifact paths, actual checks, missing inputs and unresolved issues. A useful saved partial preparation can be handed off with its concrete blocker. Parent production acceptance is a later responsibility and must not prevent preparation drafts from being saved or delivered. Preserve hard requirements, exact measurement and public-question contracts, provenance, physics and everyday realism. Recognizable real assets are the default; geometry explicitly declared in the frozen plan remains valid in its scope. Predictions and references are not captured evidence or GT; record unaccepted or missing inputs without inventing results.
For scene facing and functional-layout work, use only the calibrated asset-front evidence supplied in granted inputs or the public catalog. Do not inspect deployment or third-party source files. Do not infer an asset's front from AABB dimensions or an earlier visual-review pass. Unknown assets have no implied axis. Face monitors toward their operator, chairs toward their working target and conversation seats toward their conversation target; preserve uncertainty until native capture verifies it.
For a Three.js scene, copy the granted draft and its relative dependencies into your own tasks/scene-preview/work directory (or create the scene there). Call benchforge_scene_preview with empty arguments. Read preview/rgb.png from the scratch directory and copy it into the assigned handoff directory as preview.png. Read the resulting images, batch-fix visible errors, and write the final module, dependencies, preview and a manifest into the assigned output directory. The parent can collect partial files and continue other scenes when this scene has an unresolved error.
The parent owns authoritative merging, capture, acceptance, export and each production stage's user window. Do not spawn more workers, create stage windows or bypass parent-owned tools through a shell, HTTP or task code. Question workers deliver S4 preparation or shards; the parent packages S5 after aggregate S4 acceptance. Update manifest.json to reflect the actual preparation outcome and quote its path in the final handoff. Preparation completion and accepted scene/data production are separate outcomes.`;

// Only rewrite the explicitly bound inputs and destination. Use one pass so
// a rewritten child path can never be reinterpreted as another parent path.
function childAssignment(task, root) {
  const paths = new Map();
  for (const {source, path: snapshot} of task.inputSnapshots) {
    paths.set(source, snapshot);
    paths.set(path.relative(root, source), snapshot);
    paths.set(path.relative(root, source).split(path.sep).join("/"), snapshot);
  }
  paths.set(task.outputDirectory, task.childOutputDirectory);
  paths.set(path.relative(root, task.outputDirectory), task.childOutputDirectory);
  paths.set(path.relative(root, task.outputDirectory).split(path.sep).join("/"), task.childOutputDirectory);
  const names = [...paths.keys()].sort((a, b) => b.length - a.length)
    .map(name => name.replace(/[.*+?^$()|[\]\\{}]/g, '\\$&'));
  const pattern = new RegExp('(?<![\\w./-])(?:\\./)?(' + names.join('|') + ')(?![\\w-]|\\.[\\w.-])', 'g');
  return task.prompt.replace(pattern, (_, name) => paths.get(name));
}

/** Validate that the request is an object with no unsupported fields to avoid accepting ambiguous delegation parameters. */
function fields(value, allowed, name) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new SynthesisError(`${name} must be an object`);
  const extra = Object.keys(value).filter(key => !allowed.includes(key));
  if (extra.length) throw new SynthesisError(`Unsupported ${name} fields: ${extra.join(', ')}`);
}
/** Read batch JSON records; return null if not yet created. */
async function json(file) {
  try { return JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
}
/** Atomically replace batch records via a unique temporary file and clean up leftover temporary files. */
async function write(file, value) {
  const temporary = file + '.' + randomUUID() + '.tmp';
  try { await fs.writeFile(temporary, JSON.stringify(value, null, 2)); await fs.rename(temporary, file); }
  finally { await fs.unlink(temporary).catch(error => { if (error.code !== 'ENOENT') throw error; }); }
}
/** Resolve the real directory and validate its existence and correct type. */
async function directory(value, name) {
  let resolved;
  try { resolved = await fs.realpath(value); }
  catch (error) {
    if (error.code === 'ENOENT') throw new SynthesisError(`${name} must be an existing directory`);
    throw error;
  }
  if (!(await fs.stat(resolved)).isDirectory()) throw new SynthesisError(`${name} must be a directory`);
  return resolved;
}
/** Create a draft destination without following a symlink out of its workspace. */
async function preparationOutput(root, value) {
  const location = path.resolve(root, nonempty(value, 'outputDirectory'));
  const segments = path.relative(root, location).split(path.sep);
  if (segments.length < 2 || !['tasks', 'synthesis'].includes(segments[0]))
    throw new SynthesisError('Preparation handoffs must stay in parent draft directories', 403);
  const guard = constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW;
  let handle;
  let current = root;
  try {
    if (process.platform === 'linux') handle = await fs.open(root, guard);
    for (const segment of segments) {
      const anchored = path.join(handle ? `/proc/self/fd/${handle.fd}` : current, segment);
      await fs.mkdir(anchored).catch(error => { if (error.code !== 'EEXIST') throw error; });
      current = path.join(current, segment);
      if (handle) {
        const next = await fs.open(anchored, guard);
        await handle.close();
        handle = next;
      } else if (!(await fs.lstat(anchored)).isDirectory()) {
        throw new SynthesisError('Preparation handoffs must stay in parent draft directories', 403);
      }
    }
    return current;
  } catch (error) {
    if (['ELOOP', 'ENOTDIR'].includes(error.code))
      throw new SynthesisError('Preparation handoffs must stay in parent draft directories', 403);
    throw error;
  } finally {
    await handle?.close();
  }
}
/** Parse the real regular file, providing field-specific errors if missing or type-mismatched. */
async function existingFile(value, name) {
  let resolved;
  try { resolved = await fs.realpath(value); }
  catch (error) {
    if (error.code === 'ENOENT') throw new SynthesisError(`${name} must be an existing file`);
    throw error;
  }
  if (!(await fs.stat(resolved)).isFile()) throw new SynthesisError(`${name} must be a file`);
  return resolved;
}
/** Create preparation task record directories level by level, ensuring each level remains within the managed workspace. */
async function recordDirectory(root) {
  let current = root;
  for (const name of ['.benchforge', 'synthesis-sessions']) {
    const next = path.join(current, name);
    try { await fs.mkdir(next); } catch (error) { if (error.code !== 'EEXIST') throw error; }
    current = await directory(next, 'synthesis record directory');
    if (!inside(root, current)) throw new SynthesisError('Synthesis records must stay inside the workspace', 403);
  }
  return current;
}
function shardAssignment(plan, stepId) {
  const step = plan?.steps?.find(row => row.id === stepId && row.uses === 'templates.produce');
  if (!step) throw new SynthesisError('question_step must identify a templates.produce step in the saved plan');
  const selections = step.arguments?.selections === '$inputs.selections'
    ? plan.inputs.selections : step.arguments?.selections;
  if (!Array.isArray(selections) || !selections.length)
    throw new SynthesisError('The saved question step has no frozen template selection');
  const templates = [...new Set(selections.flatMap(selection => selection.template_ids))].map(id => {
    const row = plan.template_contracts?.find(contract => contract.id === id);
    if (!row?.generator_dependencies || !row.replay_contract)
      throw new SynthesisError('Question step needs a frozen generator contract for ' + id);
    const {replay_contract, generator_dependencies} = row;
    return {id, replay_contract, generator_dependencies};
  });
  return {schema:'benchforge.question-shard-handoff/v1', step:step.id, selections, templates,
    evidence:step.arguments.evidence, seed:plan.inputs.seed ?? 20261013,
    ...(step.question_group_ids ? {question_group_ids:step.question_group_ids,
      question_group_slot_start:step.question_group_slot_start} : {})};
}

/** Aggregate batch task states into accepted, failed, and waiting counts, generating deduplicated readable error receipts. */
function receipt(record, recordPath, reason) {
  const acceptedCount = record.tasks.filter(task => task.state === 'accepted').length;
  const failedCount = record.tasks.filter(task => task.state === 'failed').length;
  const pending = record.tasks.some(task => ['pending', 'starting'].includes(task.state));
  const errors = [...new Set(record.tasks.filter(task => task.error).map(task =>
    task.error.split('; known global tools:')[0]))];
  if (errors.length) reason = 'Preparation startup failed or is unconfirmed: ' + errors.join('; ');
  return {parentId: record.parentId, batchKey: record.batchKey, recordPath,
    ...(record.planPath ? {planPath: record.planPath} : {}),
    state: pending ? 'waiting' : failedCount ? acceptedCount ? 'partial_failure' : 'failed' : 'accepted',
    acceptedCount, failedCount, reason: reason || '',
    ...(record.reasoningSelection ? {reasoningSelection: record.reasoningSelection} : {}),
    ...(record.reasoningSelections ? {reasoningSelections: record.reasoningSelections} : {}),
    ...(record.parallelism ? {parallelism: record.parallelism, parallelismLimit: record.parallelismLimit} : {}),
    tasks: record.tasks.map(({prompt, ...task}) => task)};
}
/** Execute batch changes serially by record key, ensuring prior failures do not block subsequent requests. */
async function serialized(key, operation) {
  const previous = queues.get(key) || Promise.resolve();
  const current = previous.catch(() => {}).then(operation);
  queues.set(key, current);
  try { return await current; }
  finally { if (queues.get(key) === current) queues.delete(key); }
}
/** Hold batch operation rights via an exclusive file lock, providing cleanup functions to close and delete the lock file. */
async function lock(file) {
  let opened;
  try {
    const handle = opened = await fs.open(file, 'wx');
    await handle.writeFile(JSON.stringify({pid: process.pid}));
    return async () => { await handle.close(); await fs.unlink(file).catch(error => { if (error.code !== 'ENOENT') throw error; }); };
  } catch (error) {
    if (opened) {
      await opened.close();
      await fs.unlink(file).catch(remove => { if (remove.code !== 'ENOENT') throw remove; });
    }
    if (error.code !== 'EEXIST') throw error;
    const owner = await json(file);
    if (Number.isSafeInteger(owner?.pid)) {
      try { process.kill(owner.pid, 0); }
      catch (probe) {
        if (probe.code === 'ESRCH') {
          await fs.unlink(file).catch(remove => { if (remove.code !== 'ENOENT') throw remove; });
          return lock(file);
        }
      }
    }
    return null;
  }
}

/**
 * A trusted server adapter for native continuable spawn. The caller owns route
 * authentication and registered-workspace admission. The Host reserves each
 * child's independent workspace and hands off explicit input snapshots.
 */
/** Create a preparation sub-task batch interface constrained by the parent session plan, limiting concurrency and persisting native sub-session ownership. */
export function createSynthesisSessions({ctx, workspacePath, batchSize = 3, maxConcurrent = Math.max(8, batchSize), sceneBatchActive = () => false,
  resumeSceneWorker, sceneWorkerWaiting = () => false, sceneWorkerProgress = () => null, acceptedSceneProgress}) {
  if (!Number.isSafeInteger(batchSize) || batchSize < 1) throw new SynthesisError('batchSize must be a positive integer');
  if (!Number.isSafeInteger(maxConcurrent) || maxConcurrent < batchSize)
    throw new SynthesisError('maxConcurrent must be an integer at least batchSize');
  /** Retrieve available native services from the current host context. */
  const get = name => ctx.get(name);
  const {nativeActivity, savedChildActivity, preparationReasoning} =
    createPreparationNative(get, [PERSONA + '\n\n', SCENE_PERSONA + '\n']);

  /** Validate parent sessions, workspaces, and required native services to establish a trusted scope for batch operations. */
  async function scope(parentId, requireAgent = true, signal) {
    nonempty(parentId, 'parentId');
    const parent = get('agents')?.get(parentId);
    if (requireAgent && (!parent || parent.id !== parentId || parent.session?.header?.id !== parentId)) {
      throw new SynthesisError('The current parent Agent is unavailable', 409);
    }
    const root = await directory(workspacePath, 'workspace');
    const parentHeader = parent?.session?.header || (await header(parentId, signal)).header;
    const cwd = await directory(nonempty(parentHeader?.cwd, 'parent cwd'), 'parent cwd');
    if (!inside(root, cwd)) throw new SynthesisError('The parent Agent belongs to another workspace', 403);
    const service = get('subagents');
    if (requireAgent && !service?.startActivation) throw new SynthesisError('Native subagent service is unavailable', 503);
    const access = get('benchforgeAccess');
    if (!access) throw new SynthesisError('Managed conversation workspaces are unavailable', 503);
    if (access.get(parentId).rootPath !== cwd || root !== cwd)
      throw new SynthesisError('Preparation requires the parent managed workspace', 403);
    return {root, parent, service, access, dir: await recordDirectory(root)};
  }
  /** Encode non-empty batch keys into safe filenames within the workspace records directory. */
  const fileOf = (dir, batchKey) => path.join(dir, 'batch-' + Buffer.from(nonempty(batchKey, 'batchKey'), 'utf8').toString('base64url') + '.json');
  const lockOf = (dir, parentId) => path.join(dir, '.startup-' + Buffer.from(parentId, 'utf8').toString('base64url') + '.lock');

  /** Prefer reading the resident sub-session header; otherwise, confirm identity via the official observation interface and release the snapshot. */
  async function header(childId, signal) {
    signal?.throwIfAborted();
    const live = get('sessions')?.get(childId);
    if (live) return {header: live.header, absent: false};
    const query = get('sessionQuery');
    if (!query?.observeSession) return {absent: false};
    try {
      const observed = await query.observeSession(childId, {signal, projectionMode: 'none'});
      try { return {header: observed.header, absent: false}; }
      finally { observed[Symbol.dispose](); }
    } catch (error) {
      if (signal?.aborted) throw error;
      return {absent: ['SESSION_QUERY_SESSION_NOT_FOUND', 'session/not-found'].includes(error.code)};
    }
  }
  /** Use native sub-Agent directories and session headers to coordinate launching uncertain or failed tasks, avoiding duplicate sub-session creation. */
  async function reconcile(record, signal) {
    const uncertain = record.tasks.filter(task => task.state === 'starting' || (task.state === 'failed' && task.inputSnapshots));
    if (!uncertain.length) return false;
    let changed = false;
    const catalog = await readChildCatalog(get('sessionQuery'), record.parentId, signal);
    for (const task of uncertain) {
      const entry = catalog.find(child => child.id === task.childId);
      const observed = await header(task.childId, signal);
      if (observed.header && (observed.header.parentSession !== record.parentId || observed.header.origin !== 'subagent')) {
        throw new SynthesisError('Reserved child identity belongs to another parent', 409);
      }
      // Native catalog commit occurs only after initial inbox acceptance.
      if (entry?.mode === 'continuable' && observed.header) {
        task.state = 'accepted'; task.recovered = true; delete task.error;
        changed = true;
      } else if (task.state === 'starting' && observed.absent) {
        task.state = 'pending';
        changed = true;
      } else if (task.state === 'starting' && observed.header && !entry && task.error
          && !get('agents')?.get(task.childId) && Date.now()-(task.startAttemptAt || record.createdAt)>30000) {
        // The native catalog is committed only after initial inbox acceptance.
        // A failed activation may have created a durable session header before
        // that commit. It cannot be treated as accepted or restarted under the
        // same ID; retain its record and let independent review retry fresh.
        task.state = 'failed';
        task.startAttempts = MAX_START_ATTEMPTS;
        task.error = 'Native startup left a session header without a committed child inbox; use a fresh independent review attempt';
        changed = true;
      }
    }
    return changed;
  }
  /** Count active subtasks across all batches of the same parent session. */
  async function preparationQueue(dir, parentId) {
    const active = new Set(), records = [], sceneBatches = [];
    for (const name of (await fs.readdir(dir)).filter(name => name.startsWith('batch-') && name.endsWith('.json'))) {
      const record = await json(path.join(dir, name));
      if (record?.schema !== SCHEMA || record.parentId !== parentId) continue;
      records.push(record);
      if ((record.batchKey.startsWith('s2-scenes:') || record.tasks.some(task=>task.sceneDesignId)) &&
          record.tasks.some(task=>canStart(task) || task.sceneContinuationPending))
        sceneBatches.push(record);
      for (const task of record.tasks) {
        const agent = get('agents')?.get(task.childId);
        if (task.state === 'starting' || agent?.status === 'running' ||
            agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length) active.add(task.childId);
      }
    }
    return {active:active.size, sceneBatches, records};
  }
  function sceneSlots(record, sceneBatches, available) {
    const groups = new Map();
    for (const batch of [...sceneBatches,record]) {
      if (batch.batchKey!==record.batchKey && !sceneBatchActive(batch.parentId,batch.identity.planPath)) continue;
      const key = JSON.stringify([batch.parentId,batch.planFamily || batch.identity.planPath]);
      const prior = groups.get(key);
      groups.set(key,{key,lastScheduledAt:Math.max(prior?.lastScheduledAt || 0,batch.lastScheduledAt || 0),
        createdAt:Math.min(prior?.createdAt ?? Infinity,batch.createdAt)});
    }
    const waiting = [...groups.values()].sort((a,b)=>a.lastScheduledAt-b.lastScheduledAt || a.createdAt-b.createdAt);
    const key = JSON.stringify([record.parentId,record.planFamily || record.identity.planPath]);
    const position = waiting.findIndex(batch=>batch.key===key);
    return Math.floor(available/waiting.length)+Number(position<available%waiting.length);
  }
  async function refreshOwners(record,dir) {
    for (const task of record.tasks.filter(task=>task.ownerBatchKey)) {
      const owner = await json(fileOf(dir,task.ownerBatchKey));
      const original = owner?.parentId===record.parentId && owner.tasks.find(row=>row.key===task.ownerTaskKey);
      if (!original) throw new SynthesisError('The original scene owner record is unavailable',409);
      for (const field of ['childId','state','outputDirectory','childWorkspace','childOutputDirectory',
        'inputSnapshots','messageId','error','scenePaused']) {
        if (original[field]===undefined) delete task[field];
        else task[field]=structuredClone(original[field]);
      }
    }
  }

  /** Verify parent plans and task lists, idempotently creating native preparation sub-sessions within mutual exclusion and concurrency budgets. */
  async function start(request, signal, acceptedScenes, activeScenePlan, automaticCollection = false) {
    fields(request, ['parentId', 'batchKey', 'tasks', 'planPath'], 'synthesis request');
    const {root, parent, service, access, dir} = await scope(request.parentId, true, signal);
    const batchKey = nonempty(request.batchKey, 'batchKey');
    const planPath = request.planPath === undefined ? undefined : await existingFile(
      path.resolve(root, nonempty(request.planPath, 'planPath')), 'planPath');
    if (planPath && !inside(root, planPath)) throw new SynthesisError('The saved plan must stay inside the workspace', 403);
    if (!Array.isArray(request.tasks) || !request.tasks.length) throw new SynthesisError('tasks must contain preparation work');
    const savedPlan = planPath ? await json(planPath) : null;
    const shardPlan = request.tasks.some(task => task?.question_step !== undefined) ? savedPlan : null;
    const sceneDesigns = savedPlan?.production_contract==='benchforge.production-stages/v1'
      ? savedPlan.assessment?.scenes?.designs || [] : [];
    const planFamily = planPath && await existingFile(path.resolve(root,savedPlan?.stage_review_key || planPath),'plan family');
    if (planFamily && !inside(root,planFamily)) throw new SynthesisError('The plan family leaves the workspace',403);
    const tasks = await Promise.all(request.tasks.map(/** Validate each subtask field, output directory, and input file to establish distinct and independent delegation identities. */ async task => {
      fields(task, ['key', 'label', 'prompt', 'outputDirectory', 'inputFiles', 'provider', 'model', 'reasoning_effort', 'question_step', 'scene_design_id', 'collection_template_id', 'collection_run', 'collection_identity'], 'synthesis task');
      const outputDirectory = await preparationOutput(root, task.outputDirectory);
      if (task.inputFiles !== undefined && (!Array.isArray(task.inputFiles) || task.inputFiles.length > 32))
        throw new SynthesisError('inputFiles must contain at most 32 explicit parent files');
      const inputFiles = await Promise.all((task.inputFiles || []).map(async value => {
        let input;
        try { input = await fs.realpath(path.resolve(root, nonempty(value, 'input path'))); }
        catch (error) { if (error.code === 'ENOENT') throw new SynthesisError('input path must exist'); throw error; }
        const stat = await fs.stat(input);
        if (input === root || !inside(root, input) || (!stat.isFile() && !stat.isDirectory()))
          throw new SynthesisError('Preparation input must be a parent workspace file or directory', 403);
        return input;
      }));
      if ((task.provider === undefined) !== (task.model === undefined)) throw new SynthesisError('A requested child model needs both provider and model');
      if (task.reasoning_effort !== undefined) nonempty(task.reasoning_effort, 'reasoning_effort');
      if (task.scene_design_id !== undefined && !sceneDesigns.some(design=>design.id===task.scene_design_id))
        throw new SynthesisError('scene_design_id must identify a design in the saved plan');
      if (task.collection_template_id !== undefined &&
          !savedPlan?.template_contracts?.some(contract=>contract.id===task.collection_template_id))
        throw new SynthesisError('collection_template_id must identify a frozen template in the saved plan');
      return {key:nonempty(task.key,'key'),label:nonempty(task.label,'label'),prompt:nonempty(task.prompt,'prompt'),outputDirectory,
        ...(task.collection_template_id ? {collection_template_id:task.collection_template_id,
          collection_run:path.resolve(root,nonempty(task.collection_run,'collection_run')),
          ...(task.collection_identity ? {collection_identity:nonempty(task.collection_identity,'collection_identity')} : {})} : {}),
        ...(task.scene_design_id !== undefined ? {scene_design_id:task.scene_design_id} : {}),
        ...(task.question_step !== undefined ? {question_step:nonempty(task.question_step,'question_step')} : {}),
        ...(inputFiles.length?{inputFiles}:{}),...(task.provider !== undefined ? {
          provider: nonempty(task.provider, 'provider'), model: nonempty(task.model, 'model'),
        } : {}),...(task.reasoning_effort?{reasoning_effort:task.reasoning_effort}:{})};
    }));
    tasks.sort((a, b) => a.key < b.key ? -1 : a.key > b.key ? 1 : 0);
    for (let i = 0; i < tasks.length; i++) for (let j = i + 1; j < tasks.length; j++) {
      if (tasks[i].key === tasks[j].key || inside(tasks[i].outputDirectory, tasks[j].outputDirectory) || inside(tasks[j].outputDirectory, tasks[i].outputDirectory)) {
        throw new SynthesisError('Preparation tasks require distinct keys and non-overlapping output directories');
      }
    }
    const shardSteps = tasks.filter(task => task.question_step !== undefined).map(task => task.question_step);
    if (new Set(shardSteps).size !== shardSteps.length)
      throw new SynthesisError('Assign each frozen question step to a distinct child');
    const shards = new Map(shardSteps.map(id => [id, shardAssignment(shardPlan, id)]));
    const recordPath = fileOf(dir, batchKey);
    const identity = {parentId: parent.id, batchKey, workspacePath: root, ...(planPath ? {planPath} : {}), tasks};
    return serialized(lockOf(dir, parent.id), /** Verify idempotency identity and concurrency budget within the batch file lock kernel, persist the startup state, and then create native subtasks. */ async () => {
      const release = await lock(lockOf(dir, parent.id));
      if (!release) {
        const saved = await json(recordPath);
        if (saved) {
          if (saved.schema !== SCHEMA || !isDeepStrictEqual(saved.identity, identity)) {
            throw new SynthesisError('This batchKey already binds different preparation work; use a new batchKey for changes', 409);
          }
          return receipt(saved, recordPath, 'Another preparation batch in this conversation is being registered');
        }
        return {parentId: parent.id, batchKey, recordPath, state: 'waiting', acceptedCount: 0, failedCount: 0,
          tasks: [], reason: 'Another preparation batch in this conversation is being registered'};
      }
      try {
        let record = await json(recordPath);
        if (record && (record.schema !== SCHEMA || !isDeepStrictEqual(record.identity, identity))) {
          throw new SynthesisError('This batchKey already binds different preparation work; use a new batchKey for changes', 409);
        }
        if (!record) {
          record = {schema: SCHEMA, identity, parentId: parent.id, batchKey, workspacePath: root,
            ...(planPath ? {planPath,planFamily} : {}),
            createdAt: Date.now(), tasks: tasks.map(task => ({...task, childId: randomUUID(), state: 'pending',
              ...((task.scene_design_id || sceneDesigns.some(design=>design.id===task.key)) ?
                {sceneDesignId:task.scene_design_id || task.key} : {}),
              ...(task.question_step ? {questionShard:shards.get(task.question_step)} : {})}))};
          try {
            const temporary = recordPath + '.' + randomUUID() + '.tmp';
            try {
              await fs.writeFile(temporary, JSON.stringify(record, null, 2), {flag:'wx'});
              await fs.link(temporary, recordPath);
            } finally {
              await fs.unlink(temporary).catch(error => { if (error.code !== 'ENOENT') throw error; });
            }
          } catch (error) {
            if (error.code !== 'EEXIST') throw error;
            const existing = await json(recordPath);
            if (existing?.schema !== SCHEMA || !isDeepStrictEqual(existing.identity, identity))
              throw new SynthesisError('This batchKey already binds different preparation work; use a new batchKey for changes', 409);
            record = existing;
          }
        }
        await reconcile(record, signal);
        const queue = await preparationQueue(dir, parent.id);
        const familyOf = async batch => batch.planFamily ||
          (batch.planPath && (await json(batch.planPath))?.stage_review_key) || batch.planPath;
        const candidates = [];
        for (const batch of queue.records.sort((a,b)=>a.createdAt-b.createdAt)) {
          if (batch.batchKey !== batchKey && batch.parentId === parent.id &&
              await familyOf(batch) === planFamily)
            candidates.push(...batch.tasks.filter(row=>!row.ownerBatchKey).map(row=>({batch,row})));
        }
        for (const task of record.tasks) {
          const designId = task.sceneDesignId || task.scene_design_id ||
            (sceneDesigns.some(design=>design.id===task.key) ? task.key : undefined);
          if (designId) task.sceneDesignId=designId;
          if (!canStart(task)) continue;
          if (designId && acceptedScenes?.has(designId)) {task.state='skipped';continue;}
          const owner = candidates.find(({row}) => {
            if (!['accepted','starting','pending','failed'].includes(row.state)) return false;
            if (designId) return (row.sceneDesignId || row.scene_design_id || row.key) === designId;
            if (task.collection_template_id) {
              if (row.collection_template_id !== task.collection_template_id ||
                  !sameWorkspacePath(root, row.collection_run, task.collection_run)) return false;
              if (automaticCollection && row.collection_identity === task.collection_identity) return true;
              const agent = get('agents')?.get(row.childId);
              return ['pending','starting'].includes(row.state) || row.state === 'accepted' &&
                (agent?.status === 'running' || agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length);
            }
            if (!task.questionShard || !row.questionShard ||
                JSON.stringify(task.questionShard) !== JSON.stringify(row.questionShard)) return false;
            const agent = get('agents')?.get(row.childId);
            return ['pending', 'starting'].includes(row.state) || row.state === 'accepted' &&
              (agent?.status === 'running' || agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length);
          });
          if (owner) {
            task.ownerBatchKey=owner.batch.batchKey;
            task.ownerTaskKey=owner.row.key;
          }
        }
        await refreshOwners(record,dir);
        await write(recordPath, record);
        // One preparation task represents one independent scene or shard. Scale this
        // batch to its actual demand while preserving the parent conversation's preparation cap.
        const requestedParallelism = Math.min(maxConcurrent, Math.max(1, record.tasks.length));
        const {active, sceneBatches} = await preparationQueue(dir, parent.id);
        const available = Math.max(0, maxConcurrent - active);
        const sceneBatch = Boolean(acceptedScenes) || record.tasks.some(task=>task.sceneDesignId);
        const reservedForScenes = sceneBatch ? 0 : sceneBatches
          .filter(batch => sceneBatchActive(batch.parentId, batch.identity.planPath))
          .reduce((count, batch) => count + batch.tasks.filter(canStart).length, 0);
        const slots = Math.min(requestedParallelism,sceneBatch ? sceneSlots(record,sceneBatches,available) :
          Math.max(0, available - reservedForScenes));
        record.parallelism = requestedParallelism;
        record.parallelismLimit = maxConcurrent;
        const ready = record.tasks.filter(canStart).slice(0, slots);
        if (!ready.length) {
          await write(recordPath, record);
          const reason = record.tasks.some(task => task.state !== 'accepted')
            ? active >= maxConcurrent
              ? active + ' preparation tasks occupy this conversation limit (' + maxConcurrent + '); this batch will fill automatically'
              : reservedForScenes >= available && reservedForScenes > 0
                ? 'Available preparation slots are reserved for queued S2 scene construction'
                : acceptedScenes && slots === 0
                  ? 'Other scene batches in this conversation are using their turn'
                  : 'A reserved child exists but initial inbox acceptance is not yet confirmed'
            : undefined;
          return receipt(record, recordPath, reason);
        }
        if (sceneBatch) record.lastScheduledAt = Date.now();
        for (const task of ready) {
          task.state = 'starting';
          task.startAttemptAt = Date.now();
          task.startAttempts = (task.startAttempts || 0) + 1;
          delete task.error;
        }
        await write(recordPath, record); // Reserve durable identities before native creation.
        let saves = Promise.resolve();
        /** Serialize the current batch snapshot to the record file, maintaining the order of task startup states. */
        const save = () => { saves = saves.then(() => write(recordPath, record)); return saves; };
        const handoffRequest = JSON.stringify({action: 'status', batch_key: batchKey});
        await Promise.all(ready.map(/** Reserve independent workspaces for pending subtasks, create input snapshots, and invoke the native activation interface. */ async task => {
          let activationRequested = false;
          try {
            signal?.throwIfAborted();
            task.reasoningSelection = await preparationReasoning(parent, task, signal);
            const binding = await access.reserve(task.childId, parent.id);
            const outputRelative = path.relative(root, task.outputDirectory);
            const childOutputDirectory = path.resolve(binding.rootPath, outputRelative);
            if (!inside(binding.rootPath, childOutputDirectory))
              throw new SynthesisError('Worker output leaves its managed child workspace', 403);
            await fs.mkdir(childOutputDirectory, {recursive: true});
            task.childWorkspace = binding.rootPath;
            task.childOutputDirectory = childOutputDirectory;
            const assignedPlan = activeScenePlan || planPath;
            const inputs = [...new Set([...(assignedPlan ? [assignedPlan] : []), ...(task.inputFiles || [])])];
            const snapshots = [];
            for (const source of inputs) {
              signal?.throwIfAborted();
              snapshots.push({source, path: await access.snapshotInput(task.childId, parent.id, source)});
            }
            task.inputSnapshots = snapshots;
            const collectionReport = task.collection_template_id && task.inputSnapshots.find(input=>
              input.source===path.join(task.outputDirectory,'collection-assignment.json'))?.path;
            if (assignedPlan) await access.inheritSceneSelection?.(task.childId, parent.id, assignedPlan,
              collectionReport ? {sourceSnapshot:collectionReport} : undefined);
            const frozenPlan = task.inputSnapshots.find(input => input.source === assignedPlan)?.path;
            if (task.questionShard && JSON.stringify(shardAssignment(await json(frozenPlan), task.question_step)) !==
                JSON.stringify(task.questionShard))
              throw new SynthesisError('The frozen question step changed; use the revised plan in a new batch');
            const formalScene = Boolean(task.sceneDesignId);
            if (formalScene) await access.assignScene(task.childId, parent.id, assignedPlan, task.sceneDesignId);
            const independentReview = /^(assessment-template-|item-quality-)/.test(batchKey);
            const reviewDelivery = 'Independent review answers only based on authorized frozen inputs. The answer in review.json must conform to the JSON format declared in the question. Use JSON numbers for values; write calculation processes only in evidence. The delivery manifest manifest.json uses {"status":"complete","handoff_files":["review.json"]}. Save independent results in your own output directory.';
            const instructions = formalScene
              ? task.prompt.split('\n').filter(line => !line.includes('The parent remains responsible for publishing') && !line.includes(historic.parentPublishes) && !line.startsWith('Return scene.js') && !line.startsWith(`${historic.returnFile} scene.js`)).join('\n')
              : task.prompt + (independentReview ? '\n\n' + reviewDelivery : '');
            const deliveryInstructions = formalScene
              ? 'Save the project, SceneProgram, and official receipt in your workspace. Execute benchforge_task_code with workspace_id=scene-preview, verify the official ingestion identity using your own benchforge_scene_acceptance, register the task and revision in manifest.json within the assigned output directory, and list relative paths for the project and delivery dependencies in handoff_files. S1 is released and bound by the host; scene acceptance is completed by you.'
              : 'Save deliverable paths in manifest.json. The parent collects them with benchforge_prepare(' + handoffRequest + ').';
            const inputInstructions = formalScene
              ? 'Read the input snapshot. benchforge_layout omits plan_path and scene_design_id, which are automatically bound by the host. In SceneProgram\u2019s scene_plan source, fill in the host-authorized original plan path and scene ID.'
              : 'Use snapshot paths instead of their original parent paths.';
            await save();
            const {provider, model, selectedEffort} = task.reasoningSelection;
            activationRequested = true;
            const result = await service.startActivation({provider: 'spawn', agentPreset: 'benchforge', childId: task.childId, label: task.label,
              parent, cwd: binding.rootPath, delivery: 'parent', prompt: [{type: 'text', text:
                (formalScene ? SCENE_PERSONA + '\n' + JSON.stringify({
                  plan_path: assignedPlan, scene_design_id: task.sceneDesignId,
                }) : PERSONA) + '\n\n' +
                (frozenPlan ? `Saved frozen plan: ${frozenPlan}\nRead this snapshot for your assignment.\n\n` : '') +
                (task.questionShard ? `Frozen question assignment: ${JSON.stringify(task.questionShard)}\n` : '') +
                `Granted input snapshots: ${JSON.stringify(task.inputSnapshots)}\n${inputInstructions}\n` +
                `Assigned output directory: ${childOutputDirectory}\nScene preview scratch (relative to the session root, never to the output directory): ${path.join(binding.rootPath, 'tasks/scene-preview/work')}\n${deliveryInstructions}\n\n${childAssignment({...task, prompt: instructions}, root)}`}],
              agentOptions: {provider, model, ...(selectedEffort ? {reasoningEffort: selectedEffort} : {})},
              maxDepth: 1, signal: signal || new AbortController().signal});
            if (result.childId !== task.childId || typeof result.messageId !== 'string' || !result.messageId) {
              throw new Error('Native startup returned an incomplete identity receipt');
            }
            task.state = 'accepted'; task.messageId = result.messageId;
            task.acceptedAt = Date.now();
          } catch (error) {
            task.error = error.message || String(error);
            // A typed native rejection is a failed attempt; uncertain startup
            // retains the reserved id for catalog/header reconciliation.
            const rejected = error.name === 'SubagentError' && error.code !== 'DUPLICATE_CHILD' && !signal?.aborted;
            if (activationRequested && !signal?.aborted &&
                (error.code === 'ACTIVATION_LIMIT_REACHED' || nativeCapacityMessage.test(task.error))) {
              // Raw and managed children share the native tree. A full tree only delays admission.
              task.startAttempts--;
              task.state = 'pending';
            } else {
              task.state = !activationRequested || rejected ? 'failed' : 'starting';
            }
          }
          await save();
        }));
        await reconcile(record, signal?.aborted ? undefined : signal);
        record.reasoningSelections = record.tasks.filter(task => task.reasoningSelection)
          .map(task => ({key: task.key, ...task.reasoningSelection}));
        const first = record.reasoningSelections[0];
        if (first && record.reasoningSelections.every(({provider, model, selectedEffort}) =>
          provider === first.provider && model === first.model && selectedEffort === first.selectedEffort)) {
          record.reasoningSelection = record.tasks.find(task => task.reasoningSelection).reasoningSelection;
        } else delete record.reasoningSelection;
        await save();
        return receipt(record, recordPath, record.tasks.some(task => task.state === 'pending')
          ? 'Remaining preparation work is waiting for the conversation batch budget' : undefined);
      } finally { await release(); }
    });
  }
  /** Read and coordinate batch records for the specified parent session, supplementing native activity status before returning the current receipt. */
  async function read({parentId, batchKey, onlyChild, selectedChildren}, signal) {
    const {root, dir, access} = await scope(parentId, false, signal);
    let identity;

    const recordPath = fileOf(dir, batchKey);
    let value = await serialized(lockOf(dir, parentId), /** Serially read and coordinate batch records, verify parent session ownership, and then supplement native activity status. */ async () => {
      const record = await json(recordPath);
      if (!record) return {parentId, batchKey, recordPath, state: 'not_started', acceptedCount: 0, tasks: []};
      if (record.parentId !== parentId) throw new SynthesisError('This batch belongs to another parent', 403);
      if (record.schema !== SCHEMA || record.batchKey !== batchKey || record.workspacePath !== root)
        throw new SynthesisError('This preparation batch does not match its managed workspace', 403);
      identity = structuredClone(record.identity);
      const release = await lock(lockOf(dir, parentId));
      if (!release) return receipt(record, recordPath, 'Conversation preparation registration is in progress');
      try {
        const before=JSON.stringify(record.tasks);
        await refreshOwners(record,dir);
        await reconcile(record,signal);
        if (JSON.stringify(record.tasks)!==before) await write(recordPath,record);
        return receipt(record, recordPath);
      } finally { await release(); }
    });
    // A status read is also the durable refill trigger. Once a child has
    // settled, launch the next scene tasks without requiring a second start call.
    if (!onlyChild && !selectedChildren && !batchKey.startsWith('s2-scenes:') && identity && value.tasks.some(canStart) &&
        get('agents')?.get(parentId)) {
      value = await start({
        parentId, batchKey, tasks: identity.tasks,
        ...(identity.planPath ? {planPath: identity.planPath} : {}),
      }, signal);
    }
    let catalog;
    const readCatalog = () => catalog ??= readChildCatalog(get('sessionQuery'), parentId, signal);
    const [parentNativeActivity, ...taskActivities] = await Promise.all([
      selectedChildren ? undefined : nativeActivity(parentId),
      ...value.tasks.map(async task => {
        if (onlyChild && onlyChild !== task.childId) return {};
        if (selectedChildren && !selectedChildren.has(task.childId)) return {};
        const activity = await nativeActivity(task.childId);
        return !activity.available && task.state === 'accepted'
          ? savedChildActivity(task, parentId, root, access, readCatalog, signal) : activity;
      }),
    ]);
    for (let index = 0; index < value.tasks.length; index++) {
      signal?.throwIfAborted();
      const task = value.tasks[index];
      const activity = taskActivities[index];
      if (activity.source === 'session_log' && get('agents')?.get(task.childId)) {
        taskActivities[index] = {...activity, agentStatus: null, idleConfirmed: false, activityPending: true,
          reason: 'The child resumed while the saved handoff was being checked'};
        continue;
      }
      if (task.sceneDesignId || batchKey.startsWith('s2-scenes:')) {
        const progress=await sceneWorkerProgress(task.childId,signal);
        if (progress) task.scene_progress={...progress.native,
          ...(progress.reason ? {reason:progress.reason} : {}),
          blocked:Boolean(progress.blocked || progress.exhausted),
          ...(task.scenePaused ? {paused:true} : {})};
      }
      if (task.state === 'accepted' && task.childOutputDirectory && activity.idleConfirmed) {
        try {
          task.handoff = await access.exportPreparation(task.childId, parentId, task.outputDirectory, task.childOutputDirectory, signal);
          if (activity.partial || ['terminated','inactive'].includes(activity.agentStatus)) task.handoff.partial = true;
          if (task.questionShard) task.handoff.question_shard = {...task.questionShard,
            plan: value.planPath, owner: task.childId, output_directory: task.handoff.directory || task.outputDirectory};
          if (task.collection_template_id) task.handoff.collection_shard = {
            schema:'benchforge.collection-shard-handoff/v1', template_id:task.collection_template_id,
            plan:value.planPath, run:task.collection_run, owner:task.childId, output_directory:task.handoff.directory || task.outputDirectory,
          };
          if (task.handoff.sourceDirectory) task.childOutputDirectory = task.handoff.sourceDirectory;
        }
        catch (error) {
          signal?.throwIfAborted();
          task.handoff = {accepted: false, error: error.message};
        }
      }
    }
    return {...value, parentNativeActivity,
      tasks: value.tasks.map((task, index) => ({...task, nativeActivity: taskActivities[index]}))};
  }
  async function continueScenes(parent, dir, batch, dispatch, settledChildren, signal) {
    const recordPath = fileOf(dir, batch.batchKey);
    return serialized(lockOf(dir, parent.id), async () => {
      const release = await lock(lockOf(dir, parent.id));
      if (!release) return true;
      try {
        const record = await json(recordPath);
        if (!record || record.batchKey !== dispatch.batchKey) return false;
        const before = JSON.stringify(record.tasks);
        await refreshOwners(record,dir);
        const {active,sceneBatches} = await preparationQueue(dir, parent.id);
        let slots = sceneSlots(record,sceneBatches,Math.max(0,maxConcurrent-active));
        for (const task of record.tasks) {
          signal?.throwIfAborted();
          if (task.state !== 'accepted' || task.scenePaused || dispatch.accepted.has(task.key)) continue;
          try {
            if (!dispatch.designs.some(design=>design.id===task.key)) continue;
            const access = get('benchforgeAccess');
            const assignment = access.get(task.childId).sceneAssignment;
            if (assignment?.plan_path !== dispatch.planPath) {
              if (record.identity.planPath !== dispatch.planPath && !dispatch.approvedRevision) continue;
              if (!access.get(task.childId).grants.some(grant=>grant.source===dispatch.planPath))
                await access.snapshotInput(task.childId, record.parentId, dispatch.planPath, {append:true,signal});
            }
            const granted = await access.assignScene(task.childId, record.parentId, dispatch.planPath, task.key);
            const agent = get('agents')?.get(task.childId);
            const progress = await sceneWorkerProgress(task.childId, signal);
            if (progress?.key && progress.key !== task.sceneProgressKey ||
                progress?.failureKey && progress.failureKey !== task.sceneFailureKey) {
              if (progress.key) task.sceneProgressKey = progress.key;
              if (progress.failureKey) task.sceneFailureKey = progress.failureKey;
              task.sceneNoProgressResumes = 0;
              delete task.sceneContinuationError;
              delete task.sceneContinuationBlocked;
            }
            if (granted || settledChildren.has(task.childId) || !agent ||
                TERMINAL_AGENT_STATUSES.has(agent.status)) task.sceneContinuationPending = true;
            if (progress?.exhausted || progress?.blocked) {
              task.sceneContinuationPending = false;
              task.sceneContinuationError = progress.reason || 'Formal collection cannot continue; retain original service receipt.';
              task.sceneContinuationBlocked = true;
              continue;
            }
            if (!resumeSceneWorker || !slots || !task.sceneContinuationPending ||
                sceneWorkerWaiting(task.childId, agent)) continue;
            if (agent?.status === 'running' || agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length) continue;
            if ((task.sceneNoProgressResumes || 0) >= MAX_SCENE_NO_PROGRESS) {
              task.sceneContinuationPending = false;
              task.sceneContinuationBlocked = true;
              task.sceneContinuationError = 'The sub-session has ended three times consecutively with no change in formal job or acceptance progress; please check the saved scenario receipt.';
              continue;
            }
            if (await resumeSceneWorker(parent, task, dispatch.planPath, signal)) {
              task.sceneContinuations = (task.sceneContinuations || 0) + 1;
              task.sceneNoProgressResumes = (task.sceneNoProgressResumes || 0) + 1;
              task.sceneContinuationPending = false;
              record.lastScheduledAt = Date.now();
              delete task.sceneContinuationError;
              delete task.sceneContinuationBlocked;
              slots--;
            }
          } catch (error) {
            if (signal?.aborted) throw error;
            task.sceneContinuationError = error.message || String(error);
          }
        }
        if (JSON.stringify(record.tasks) !== before) await write(recordPath, record);
        return Boolean(resumeSceneWorker) && record.tasks.some(task => task.state === 'accepted' &&
          !dispatch.accepted.has(task.key) && !task.scenePaused &&
          task.sceneContinuationPending && !task.sceneContinuationBlocked);
      } finally { await release(); }
    });
  }
  async function refill(parentId, signal, settledChildren = new Set(), sceneProduction, collectionProduction,
                        alreadyDelivered = () => false) {
    const {root, dir, parent} = await scope(parentId, true, signal);
    const dispatch = sceneProduction && await readSceneDispatch(root, parent, sceneProduction, signal);
    if (dispatch && acceptedSceneProgress) {
      try {
        const progress = await acceptedSceneProgress(parent, dispatch.planPath, signal);
        const receipts = Array.isArray(progress) ? progress : progress.scenes;
        dispatch.approvedRevision = !Array.isArray(progress) && progress.plan_path === dispatch.planPath &&
          progress.plan_family === dispatch.family && progress.review_released === true;
        dispatch.receipts = receipts;
        for (const row of receipts) dispatch.accepted.add(row.design_id);
      } catch (error) {
        if (signal?.aborted || [400, 403, 409].includes(error.status)) throw error;
        // Deployment or transport may temporarily leave only the runner snapshot available.
      }
    }

    let waiting = false;
    let preparationPending = false;
    const handoffs = [];
    let automatic;
    const records = [];
    for (const name of await fs.readdir(dir)) {
      signal?.throwIfAborted();
      if (!name.startsWith('batch-') || !name.endsWith('.json')) continue;
      const record = await json(path.join(dir, name));
      if (record?.schema !== SCHEMA || record.parentId !== parentId) continue;
      records.push(record);
    }
    const sceneRecord = dispatch && records.find(record =>
      record.batchKey === dispatch.batchKey);
    if (sceneRecord) {
      const {batchKey, planPath, tasks} = sceneRecord.identity;
      automatic = {batchKey, tasks: tasks.length};
      waiting = await continueScenes(parent, dir, sceneRecord, dispatch, settledChildren, signal);
      const updatedRecord = await json(fileOf(dir, batchKey));
      automatic.blocked = (updatedRecord?.tasks || []).filter(task => task.sceneContinuationBlocked && !dispatch.accepted.has(task.key))
        .map(task=>({design_id:task.key,child_id:task.childId,reason:task.sceneContinuationError}));
      if (sceneRecord.tasks.some(task => canStart(task) || task.state === 'starting')) {
        const receipt = await start({parentId, batchKey, planPath, tasks}, signal, dispatch.accepted,
          dispatch.approvedRevision ? dispatch.planPath : undefined);
        waiting ||= receipt.tasks.some(task => canStart(task) || task.state === 'starting');
      }
    } else if (dispatch) {
      const request = await buildSceneAssignments(root, parentId, dispatch, signal);
      if (request.tasks.length) {
        const result = await start(request, signal, dispatch.accepted);
        if (result.tasks.length) automatic = {batchKey: dispatch.batchKey, tasks: result.tasks.length};
        waiting ||= !automatic || result.tasks.some(task => canStart(task) || task.state === 'starting');
      }
    }
    if (collectionProduction) {
      const result = await deficits({parentId, planPath:collectionProduction.plan, run:collectionProduction.run,
        automatic:true}, signal, records);
      if (result?.tasks?.length) preparationPending ||= result.tasks.some(task => canStart(task) || task.state === 'starting');
    }
    for (const record of records) {
      const {batchKey, planPath, tasks} = record.identity;
      const ready = record.tasks.filter(task => !task.ownerBatchKey && (settledChildren.has(task.childId) ||
        task.collection_template_id && task.state==='accepted' &&
        get('agents')?.get(task.childId)?.status!=='running' && !alreadyDelivered(task.childId, batchKey)));
      for (let offset = 0; offset < ready.length; offset += 4) {
        const selectedChildren = new Set(ready.slice(offset, offset + 4).map(child => child.childId));
        const result = await read({parentId, batchKey, selectedChildren}, signal);
        for (const exported of result.tasks) {
          if (!selectedChildren.has(exported.childId) || !exported.handoff?.files?.length) continue;
          handoffs.push({
            batchKey, planPath, childId: exported.childId, directory:exported.handoff.directory || exported.outputDirectory,
            revision:exported.handoff.revision, partial:exported.handoff.partial === true,
            ...(exported.handoff.collection_shard ? {collection:exported.handoff.collection_shard} : {}),
          });
        }
      }
      if (batchKey.startsWith('s2-scenes:')) continue;
      if (record.tasks.some(task => canStart(task) || task.state === 'starting')) {
        const receipt = await start({parentId, batchKey, planPath, tasks}, signal);
        preparationPending ||= receipt.tasks.some(task => canStart(task) || task.state === 'starting');
      }
    }
    waiting ||= preparationPending;
    if (automatic) {
      automatic.accepted = dispatch.designs.filter(design => dispatch.accepted.has(design.id)).length;
      automatic.complete = automatic.accepted === dispatch.designs.length;
      automatic.receipts = dispatch.receipts || [];
    }
    return {pending: waiting, preparationPending, handoffs, automatic};
  }
  async function appendInputs({parentId, batchKey, childId, inputFiles}, signal) {
    const {root, dir, parent, access} = await scope(parentId, true, signal);
    if (!Array.isArray(inputFiles) || !inputFiles.length || inputFiles.length > 32)
      throw new SynthesisError('Select one to 32 explicit workspace inputs');
    batchKey = nonempty(batchKey, 'batch_key');
    const record = await json(fileOf(dir, batchKey));
    const task = record?.schema === SCHEMA && record.parentId === parentId &&
      record.batchKey === batchKey && record.workspacePath === root &&
      record.tasks.find(task => task.childId === childId);
    if (task?.state !== 'accepted') throw new SynthesisError('The child is not assigned to this active batch', 404);
    const sources = await Promise.all([...new Set(inputFiles)].map(async file => {
      const resolved = await fs.realpath(path.resolve(root, nonempty(file, 'input file')));
      if (resolved === root || !inside(root, resolved) || record.planPath && inside(resolved, record.planPath))
        throw new SynthesisError('Append a workspace dependency. Plan revisions require production approval.', 403);
      return resolved;
    }));
    const snapshots = [];
    for (const source of sources)
      snapshots.push({source, path: await access.snapshotInput(childId, parentId, source, {append: true, signal})});
    await get('subagents').sendMessage(parent, childId, [{type:'text', text:
      'The parent supplied explicit successor snapshots. Keep prior drafts and use the revised inputs where relevant.\n' +
      JSON.stringify(snapshots)}], {signal});
    return {childId, snapshots};
  }
  async function control({parentId,batchKey,childId,action},signal) {
    const {dir}=await scope(parentId,true,signal);
    if (!['pause','resume'].includes(action)) throw new SynthesisError('Unknown scene continuation control');
    return serialized(lockOf(dir,parentId),async()=>{
      const release=await lock(lockOf(dir,parentId));
      if (!release) throw new SynthesisError('Scene registration is in progress; retry this control',409);
      try {
        let record=await json(fileOf(dir,batchKey));
        let task=record?.parentId===parentId && record.tasks.find(row=>row.childId===childId);
        if (!task) throw new SynthesisError('The child is not assigned to this parent batch',404);
        if (task.ownerBatchKey) {
          record=await json(fileOf(dir,task.ownerBatchKey));
          task=record?.parentId===parentId && record.tasks.find(row=>row.childId===childId);
        }
        if (!task?.sceneDesignId && !record?.batchKey.startsWith('s2-scenes:'))
          throw new SynthesisError('Continuation control requires an assigned scene');
        task.scenePaused=action==='pause';
        task.sceneContinuationPending=action==='resume';
        if (action==='resume') {
          if (task.state==='failed') {task.state='pending';task.startAttempts=0;}
          task.sceneNoProgressResumes=0;
          delete task.sceneContinuationBlocked;
          delete task.sceneContinuationError;
        }
        await write(fileOf(dir,record.batchKey),record);
        return {parentId,batchKey:record.batchKey,childId,action,scene_paused:task.scenePaused};
      } finally {await release();}
    });
  }
  async function deficits({parentId,planPath,run,batchKey,inputFiles,automatic=false},signal,records=[]) {
    const {root,parent,dir}=await scope(parentId,true,signal);
    const dispatch=await readCollectionDispatch(root,parent,{planPath,run,automatic},signal);
    if (!dispatch) return null;
    const sourceIdentity=JSON.stringify([dispatch.sourceIdentity,inputFiles || []]);
    const summary={run:dispatch.runPath,collection_reports:dispatch.reports.map(row=>row.path),
      deficits:dispatch.deficits.map(({template_id,missing,accepted,issues,coverage,candidate_work,shards})=>({
        template_id,missing,accepted,failed_records:issues.length,coverage,candidate_work,
        selection_gaps:Object.assign({},...shards.map(shard=>shard.selection_gaps || {})),
      }))};
    if (!batchKey && !automatic) {
      for (const name of await fs.readdir(dir)) {
        if (!name.startsWith('batch-') || !name.endsWith('.json')) continue;
        const saved=await json(path.join(dir,name));
        if (saved?.parentId===parentId && saved.collectionSourceIdentity===sourceIdentity) {
          const {parentId,batchKey,planPath,tasks}=saved.identity;
          return {...await start({parentId,batchKey,planPath,tasks},signal),...summary};
        }
      }
    }
    const tasks = records.filter(record=>sameWorkspacePath(root,record.planPath,dispatch.planPath)).flatMap(record=>record.tasks)
      .filter(task=>sameWorkspacePath(root,task.collection_run,dispatch.runPath));
    async function needsWorker(row) {
      if (!row.candidate_work.some(work => work.target_new_candidates > 0)) return false;
      for (const task of tasks) {
        if (task.collection_template_id !== row.template_id || task.ownerBatchKey) continue;
        if (['pending','starting'].includes(task.state)) return false;
        const agent = get('agents')?.get(task.childId);
        if (task.state === 'accepted' && (agent?.status === 'running' ||
            agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length)) return false;
        if (await sameCollectionWork(root, task, row.identity)) return false;
      }
      return true;
    }
    const requested = [];
    for (const row of dispatch.deficits) {
      if (!automatic || await needsWorker(row)) requested.push(row);
    }
    // A template that just released its previous owner may need another batch
    // against the same report. Give that subset its own durable batch identity.
    if (automatic && requested.length) batchKey = 's3-deficits:' + parentId + ':' + randomUUID();
    const request=await buildCollectionAssignments(root,parentId,{...dispatch,deficits:requested},{batchKey,inputFiles},signal);
    if (!request.tasks.length)
      return {...summary,parentId,batchKey:request.batchKey,state:'completed',tasks:[],acceptedCount:0,failedCount:0};
    const result=await start(request, signal, undefined, undefined, automatic);
    await serialized(lockOf(dir,parentId),async()=>{
      const release=await lock(lockOf(dir,parentId));
      if (!release) return;
      try {
        const file=fileOf(dir,request.batchKey),saved=await json(file);
        if (saved?.parentId===parentId) {saved.collectionSourceIdentity=sourceIdentity;await write(file,saved);}
      } finally {await release();}
    });
    return {...result,...summary};
  }
  // An S5 queue can refill an existing, frozen review even when the production
  // runner is waiting for that review. Reuse the exact durable assignment.
  async function resumePending({parentId, batchKey}, signal) {
    const {dir}=await scope(parentId, true, signal);
    const record=await json(fileOf(dir,batchKey));
    if (record?.schema!==SCHEMA || record.parentId!==parentId || record.batchKey!==batchKey)
      throw new SynthesisError('The original parent review batch is unavailable',404);
    const {planPath,tasks}=record.identity;
    return start({parentId,batchKey,planPath,tasks},signal);
  }
  return {start, read, refill, appendInputs, control, deficits, resumePending};
}
