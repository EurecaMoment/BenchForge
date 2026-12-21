import fs from 'node:fs/promises';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {readChildCatalog} from '../../host/session_family.mjs';
import {buildSceneAssignments, readSceneDispatch} from './scene_dispatch.mjs';

const queues = new Map();
const nativeIdleProbes = new WeakMap();
const NATIVE_ACTIVITY_PROBE_MS = 50;
const TERMINAL_AGENT_STATUSES = new Set(['inactive', 'completed', 'terminated']);
const MAX_START_ATTEMPTS = 2;
const MAX_SCENE_NO_PROGRESS = 3;
const nativeCapacityMessage = /^subagent limit reached \(active child limit: \d+\)/;
const canStart = task => !task.ownerBatchKey && !task.scenePaused && (task.state === 'pending' ||
  task.state === 'failed' && ((task.startAttempts || 0) < MAX_START_ATTEMPTS || nativeCapacityMessage.test(task.error)));
const SCHEMA = 'benchforge.synthesis-sessions/v1';
const SCENE_PERSONA = '你独立负责一个正式场景。使用与父流程相同的规范完成构造、出图自查、资产发布、正式采集、修订和验收入库。'
  + '检查正式服务回执，保留已生成的资产和作业。读取原计划快照，scene_plan.path 填写宿主授权中的 plan_path。';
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
  const pattern = new RegExp('(?<![\\w./-])(?:\\./)?(' + names.join('|') + ')(?![\\w.-])', 'g');
  return task.prompt.replace(pattern, (_, name) => paths.get(name));
}

class SynthesisError extends Error {
  /** 创建带响应状态的准备子任务错误。 */
  constructor(message, status = 400) { super(message); this.status = status; }
}
/** 判断准备文件与记录目录是否位于受管工作区之内。 */
const inside = (root, value) => {
  const relative = path.relative(root, value);
  return relative === '' || relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
/** 校验必需字段为非空文本，并在错误中标明字段名。 */
const nonempty = (value, field) => {
  if (typeof value !== 'string' || !value.trim()) throw new SynthesisError(`${field} must be non-empty text`);
  return value;
};
/** 验证请求为对象且没有未支持字段，避免接受含糊的委派参数。 */
function fields(value, allowed, name) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new SynthesisError(`${name} must be an object`);
  const extra = Object.keys(value).filter(key => !allowed.includes(key));
  if (extra.length) throw new SynthesisError(`Unsupported ${name} fields: ${extra.join(', ')}`);
}
/** 读取批次 JSON 记录，尚未创建时返回空值。 */
async function json(file) {
  try { return JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
}
/** 通过唯一临时文件原子替换批次记录，并清理遗留临时文件。 */
async function write(file, value) {
  const temporary = file + '.' + randomUUID() + '.tmp';
  try { await fs.writeFile(temporary, JSON.stringify(value, null, 2)); await fs.rename(temporary, file); }
  finally { await fs.unlink(temporary).catch(error => { if (error.code !== 'ENOENT') throw error; }); }
}
/** 解析真实目录并校验其存在且类型正确。 */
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
/** 解析真实普通文件，缺失或类型不符时提供字段相关错误。 */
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
/** 逐级创建准备任务记录目录，并确保每一级仍位于受管工作区内。 */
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

/** 将批次任务状态汇总为接受、失败和等待数量，并生成去重的可读错误回执。 */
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
    acceptedCount, failedCount, ...(reason ? {reason} : {}),
    ...(record.reasoningSelection ? {reasoningSelection: record.reasoningSelection} : {}),
    ...(record.reasoningSelections ? {reasoningSelections: record.reasoningSelections} : {}),
    ...(record.parallelism ? {parallelism: record.parallelism, parallelismLimit: record.parallelismLimit} : {}),
    tasks: record.tasks.map(({prompt, ...task}) => task)};
}
/** 按记录键串行执行批次变更，前次失败不阻断后续请求。 */
async function serialized(key, operation) {
  const previous = queues.get(key) || Promise.resolve();
  const current = previous.catch(() => {}).then(operation);
  queues.set(key, current);
  try { return await current; }
  finally { if (queues.get(key) === current) queues.delete(key); }
}
/** 以排他文件锁持有批次操作权，并提供关闭和删除锁文件的清理函数。 */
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

/** 提取原生 Agent 活动检查异常的名称、消息和可选错误码。 */
function activityError(error) {
  return {name: error?.name || 'Error', message: error?.message || String(error),
    ...(error?.code !== undefined ? {code: error.code} : {})};
}

/** 对 Agent 的原生空闲等待建立有界读取探针，超时后读取请求不继续无限阻塞。 */
function nativeIdleProbe(agent) {
  const cached = nativeIdleProbes.get(agent);
  if (cached?.state === 'pending') return cached;
  const probe = {state: 'pending'};
  let finishRead;
  let timer;
  // Reads await this bounded promise, never the Agent's unbounded promise.
  // Once timed out, subsequent reads of a pending probe return immediately.
  probe.readReady = new Promise(resolve => {
    finishRead = /** 清除空闲探针的读取超时并释放当前有界等待。 */ () => { clearTimeout(timer); resolve(); };
    timer = setTimeout(resolve, NATIVE_ACTIVITY_PROBE_MS);
  });
  nativeIdleProbes.set(agent, probe);
  try {
    probe.idlePromise = agent.whenIdle();
    if (!probe.idlePromise || typeof probe.idlePromise.then !== 'function') {
      probe.state = 'unknown';
      probe.reason = 'Agent.whenIdle() did not return a promise';
      finishRead();
    } else {
      // Exactly one completion listener for an unfinished Agent probe. Readers
      // reuse readReady instead of racing or reattaching to idlePromise.
      Promise.resolve(probe.idlePromise).then(() => {
        probe.state = 'settled'; finishRead();
      }, error => {
        probe.state = 'error'; probe.error = activityError(error); finishRead();
      });
    }
  } catch (error) {
    probe.state = 'error'; probe.error = activityError(error); finishRead();
  }
  return probe;
}

/**
 * A trusted server adapter for native continuable spawn. The caller owns route
 * authentication and registered-workspace admission. The Host reserves each
 * child's independent workspace and hands off explicit input snapshots.
 */
/** 创建受父会话计划约束的准备子任务批次接口，限制并发并持久化原生子会话归属。 */
export function createSynthesisSessions({ctx, workspacePath, batchSize = 3, maxConcurrent = Math.max(8, batchSize), sceneBatchActive = () => false,
  resumeSceneWorker, sceneWorkerWaiting = () => false, sceneWorkerProgress = () => null, acceptedSceneProgress}) {
  if (!Number.isSafeInteger(batchSize) || batchSize < 1) throw new SynthesisError('batchSize must be a positive integer');
  if (!Number.isSafeInteger(maxConcurrent) || maxConcurrent < batchSize)
    throw new SynthesisError('maxConcurrent must be an integer at least batchSize');
  /** 从当前宿主上下文获取可用原生服务。 */
  const get = name => ctx.get(name);

  /** 读取原生子 Agent 的活动与空闲确认状态，用有界探针避免状态查询挂起。 */
  async function nativeActivity(agentId) {
    let agent;
    try {
      agent = get('agents')?.get(agentId);
      if (!agent) return {available: false, agentStatus: null, idleConfirmed: false, activityPending: null};
      const probe = typeof agent.whenIdle === 'function' ? nativeIdleProbe(agent) : undefined;
      if (probe) await probe.readReady;
      const agentStatus = typeof agent.status === 'string' ? agent.status : null;
      if (!probe || probe.state === 'unknown') return {available: true, agentStatus,
        idleConfirmed: false, activityPending: agentStatus === 'running' ? true : null,
        reason: probe?.reason || 'Agent.whenIdle() is unavailable; agentStatus alone cannot confirm idle'};
      if (probe.state === 'error') return {available: true, agentStatus, idleConfirmed: false,
        activityPending: agentStatus === 'running' ? true : null, error: probe.error};
      const idleConfirmed = probe.state === 'settled' &&
        (agentStatus === 'idle' || TERMINAL_AGENT_STATUSES.has(agentStatus));
      return {available: true, agentStatus, idleConfirmed,
        activityPending: probe.state === 'pending' || agentStatus === 'running' ? true : idleConfirmed ? false : null};
    } catch (error) {
      return {available: Boolean(agent), agentStatus: null, idleConfirmed: false,
        activityPending: null, error: activityError(error)};
    }
  }

  /** Check one accepted child through the native session log without starting an Agent. */
  async function savedChildActivity(task, parentId, parentWorkspace, access, readCatalog, signal) {
    const unknown = {available: false, agentStatus: null, idleConfirmed: false, activityPending: null};
    const query = get('sessionQuery');
    if (!get('agents') || !query?.observeSession) return {...unknown, reason: 'Native session activity is unavailable'};
    try {
      const binding = access.get(task.childId);
      const outputRelative = path.relative(parentWorkspace, task.outputDirectory);
      const expectedOutput = path.resolve(binding.rootPath, outputRelative);
      const legacyOutput = path.join(binding.rootPath, 'tasks', 'preparation');
      if (binding.state !== 'active' || binding.parentSessionId !== parentId ||
          task.childWorkspace !== binding.rootPath || !inside(parentWorkspace, task.outputDirectory) ||
          !/^(tasks|synthesis)[\\/]/.test(outputRelative) ||
          ![expectedOutput, legacyOutput].includes(task.childOutputDirectory) ||
          !inside(binding.rootPath, expectedOutput)) {
        return {...unknown, reason: 'The saved preparation does not match the managed child workspace'};
      }
      const catalog = await readCatalog();
      if (!catalog.some(child => child.id === task.childId && child.mode === 'continuable')) {
        return {...unknown, reason: 'The native parent did not register this preparation child'};
      }
      const observed = await query.observeSession(task.childId, {signal, projectionMode: 'none'});
      try {
        signal?.throwIfAborted();
        const {header} = observed;
        if (header.id !== task.childId || header.parentSession !== parentId ||
            header.origin !== 'subagent' || header.cwd !== binding.rootPath) {
          return {...unknown, reason: 'The saved native child identity differs from the preparation'};
        }
        const {events} = observed;
        const assignment = events.find(event => event.type === 'user/message' &&
          event.data.source?.kind === 'user' && (!task.messageId || event.data.id === task.messageId));
        // Startup recovery can lack a returned message ID. Verify the original
        // native prompt names the reserved preparation directory in that case.
        const acceptedInput = task.messageId || (task.recovered && assignment?.data.content?.some(block =>
          block.type === 'text' && (block.text.startsWith(PERSONA + '\n\n') ||
            block.text.startsWith(SCENE_PERSONA + '\n')) &&
          block.text.includes(`\nAssigned output directory: ${task.childOutputDirectory}\n`)));
        if (!assignment || !acceptedInput) return {...unknown, reason: 'The accepted preparation input is absent from the native log'};
        const boundary = events.findLast(event => event.type === 'turn/start' || event.type === 'turn/end');
        const step = events.findLast(event => event.type === 'step/start');
        const pending = boundary?.type === 'turn/start' || events.some(event => event.seq > (boundary?.seq ?? -1) &&
          event.type === 'agent/inbox/spliced' && (event.data.inserted?.length || event.data.outcome === 'canceled'));
        const stop = boundary?.data?.reason?.kind;
        const idleConfirmed = boundary?.type === 'turn/end' &&
          ['completed','error','max-tokens','timeout','aborted'].includes(stop) &&
          assignment.seq < boundary.seq && step?.data.turn === boundary.data.turn && !pending;
        return {available: true, agentStatus: idleConfirmed ? stop : null, idleConfirmed,
          activityPending: pending, source: 'session_log', partial: idleConfirmed && stop !== 'completed',
          ...(idleConfirmed ? {} : {reason: 'The native child has no settled final turn'})};
      } finally { observed[Symbol.dispose](); }
    } catch (error) {
      signal?.throwIfAborted();
      return {...unknown, error: activityError(error)};
    }
  }

  /** 从父会话当前模型注册表确认可用于准备子任务的推理强度。 */
  async function preparationReasoning(parent, task, signal) {
    const llm = parent.ctx?.get('llm') || get('llm');
    if (typeof llm?.resolveModelInfo !== 'function')
      throw new SynthesisError('The child model capability registry is unavailable', 503);
    const route = parent.session.requestHeader?.()?.config || parent.options;
    const provider = nonempty(task.provider ?? route?.provider, 'child provider');
    const model = nonempty(task.model ?? route?.model, 'child model');
    const info = await llm.resolveModelInfo(provider, model, signal);
    const supportedEfforts = info.reasoning?.efforts?.map(effort => effort.id) || [];
    const requestedEffort = task.reasoning_effort;
    if (requestedEffort !== undefined && !supportedEfforts.includes(requestedEffort))
      throw new SynthesisError(`The selected child model ${provider}/${model} does not support reasoning effort ${requestedEffort}`);
    const selection = {provider, model, supportedEfforts};
    if (info.reasoning?.defaultEffort) selection.providerDefaultEffort = info.reasoning.defaultEffort;
    if (requestedEffort) return {...selection, selectionMode: 'explicit_requested',
      requestedEffort, selectedEffort: requestedEffort, reason: 'Explicit task effort.'};
    if (task.model !== undefined) {
      // DSH inherits the parent effort only if the resolved route is identical.
      const inherits = provider === route?.provider && model === route?.model && route?.reasoningEffort;
      if (inherits) return {...selection, selectionMode: 'inherited_effort', selectedEffort: route.reasoningEffort,
        reason: 'The requested route matches the parent and inherits its effort.'};
      return {...selection, selectionMode: 'explicit_model_provider_default',
        reason: 'Use the requested model with its provider default.'};
    }
    const preferredEffort = 'low';
    const selectedEffort = [preferredEffort, 'minimal', 'none', 'off', 'medium', 'high', 'xhigh']
      .find(effort => supportedEfforts.includes(effort)) || supportedEfforts[0];
    if (selectedEffort) return {...selection, preferredEffort, selectedEffort,
      selectionMode: 'inherited_model_preparation_default', reason: 'Use a supported preparation effort.'};
    return {...selection, selectionMode: info.reasoning ? 'provider_default' : 'not_applicable',
      reason: 'No selectable effort was advertised.'};
  }

  /** 校验父会话、工作区和所需原生服务，建立批次操作的可信作用域。 */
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
  /** 将非空批次键编码为工作区记录目录下的安全文件名。 */
  const fileOf = (dir, batchKey) => path.join(dir, 'batch-' + Buffer.from(nonempty(batchKey, 'batchKey'), 'utf8').toString('base64url') + '.json');

  /** 优先读取驻留子会话头，否则通过官方观察接口确认身份并释放快照。 */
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
  /** 使用原生子 Agent 目录和会话头协调启动不确定或失败的任务，避免重复创建子会话。 */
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
      }
    }
    return changed;
  }
  /** 统计工作区全部批次中仍在运行或启动中的原生子任务。 */
  async function workspaceQueue(dir) {
    const active = new Set(), records = [], sceneBatches = [];
    for (const name of (await fs.readdir(dir)).filter(name => name.startsWith('batch-') && name.endsWith('.json'))) {
      const record = await json(path.join(dir, name));
      if (record?.schema !== SCHEMA) continue;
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

  /** 验证父计划与任务清单，在互斥和并发预算内幂等创建原生准备子会话。 */
  async function start(request, signal, acceptedScenes, activeScenePlan) {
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
    const tasks = await Promise.all(request.tasks.map(/** 校验每个子任务字段、输出目录和输入文件，建立明确且独立的委派身份。 */ async task => {
      fields(task, ['key', 'label', 'prompt', 'outputDirectory', 'inputFiles', 'provider', 'model', 'reasoning_effort', 'question_step', 'scene_design_id'], 'synthesis task');
      const outputDirectory = await directory(path.resolve(root, nonempty(task.outputDirectory, 'outputDirectory')), 'outputDirectory');
      if (outputDirectory === root || !inside(root, outputDirectory)) throw new SynthesisError('Worker output must be a dedicated directory inside the workspace', 403);
      if (!/^(tasks|synthesis)[\\/]/.test(path.relative(root, outputDirectory)))
        throw new SynthesisError('Preparation handoffs must stay in parent draft directories', 403);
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
      return {key:nonempty(task.key,'key'),label:nonempty(task.label,'label'),prompt:nonempty(task.prompt,'prompt'),outputDirectory,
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
    return serialized(dir, /** 在批次文件锁内核验幂等身份和并发预算，持久化启动状态后创建原生子任务。 */ async () => {
      const release = await lock(path.join(dir, '.startup.lock'));
      if (!release) {
        const saved = await json(recordPath);
        if (saved) {
          if (saved.schema !== SCHEMA || JSON.stringify(saved.identity) !== JSON.stringify(identity)) {
            throw new SynthesisError('This batchKey already binds different preparation work; use a new batchKey for changes', 409);
          }
          return receipt(saved, recordPath, 'Another workspace preparation batch is being registered');
        }
        return {parentId: parent.id, batchKey, recordPath, state: 'waiting', acceptedCount: 0, failedCount: 0,
          tasks: [], reason: 'Another workspace preparation batch is being registered'};
      }
      try {
        let record = await json(recordPath);
        if (record && (record.schema !== SCHEMA || JSON.stringify(record.identity) !== JSON.stringify(identity))) {
          throw new SynthesisError('This batchKey already binds different preparation work; use a new batchKey for changes', 409);
        }
        if (!record) {
          record = {schema: SCHEMA, identity, parentId: parent.id, batchKey, workspacePath: root,
            ...(planPath ? {planPath,planFamily} : {}),
            createdAt: Date.now(), tasks: tasks.map(task => ({...task, childId: randomUUID(), state: 'pending',
              ...((task.scene_design_id || sceneDesigns.some(design=>design.id===task.key)) ?
                {sceneDesignId:task.scene_design_id || task.key} : {}),
              ...(task.question_step ? {questionShard:shards.get(task.question_step)} : {})}))};
          await write(recordPath, record);
        }
        await reconcile(record, signal);
        const queue = await workspaceQueue(dir);
        const familyOf = async batch => batch.planFamily ||
          (batch.planPath && (await json(batch.planPath))?.stage_review_key) || batch.planPath;
        for (const task of record.tasks) {
          const designId = task.sceneDesignId || task.scene_design_id ||
            (sceneDesigns.some(design=>design.id===task.key) ? task.key : undefined);
          if (designId) task.sceneDesignId=designId;
          if (!canStart(task) || !designId) continue;
          if (acceptedScenes?.has(designId)) {task.state='skipped';continue;}
          for (const other of queue.records.sort((a,b)=>a.createdAt-b.createdAt)) {
            if (other.batchKey===batchKey || other.parentId!==parent.id || await familyOf(other)!==planFamily) continue;
            const owner = other.tasks.find(candidate=>!candidate.ownerBatchKey &&
              (candidate.sceneDesignId || candidate.scene_design_id || candidate.key)===designId &&
              ['accepted','starting','pending','failed'].includes(candidate.state));
            if (!owner) continue;
            task.ownerBatchKey=other.batchKey;
            task.ownerTaskKey=owner.key;
            break;
          }
        }
        await refreshOwners(record,dir);
        await write(recordPath, record);
        // One preparation task represents one independent scene or shard. Scale this
        // batch to its actual demand while preserving one host-wide preparation cap.
        const requestedParallelism = Math.min(maxConcurrent, Math.max(1, record.tasks.length));
        const {active, sceneBatches} = await workspaceQueue(dir);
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
              ? active + ' preparation tasks occupy the shared preparation limit (' + maxConcurrent + '); this batch will fill automatically'
              : reservedForScenes >= available && reservedForScenes > 0
                ? 'Available preparation slots are reserved for queued S2 scene construction'
                : acceptedScenes && slots === 0
                  ? 'Other waiting scene batches are using their turn in the shared queue'
                  : 'A reserved child exists but initial inbox acceptance is not yet confirmed'
            : undefined;
          return receipt(record, recordPath, reason);
        }
        if (sceneBatch) record.lastScheduledAt = Date.now();
        for (const task of ready) {
          task.state = 'starting';
          task.startAttempts = (task.startAttempts || 0) + 1;
          delete task.error;
        }
        await write(recordPath, record); // Reserve durable identities before native creation.
        let saves = Promise.resolve();
        /** 将当前批次快照串行写入记录文件，保持任务启动状态的顺序。 */
        const save = () => { saves = saves.then(() => write(recordPath, record)); return saves; };
        const handoffRequest = JSON.stringify({action: 'status', batch_key: batchKey});
        await Promise.all(ready.map(/** 为待启动子任务预留独立工作区、制作输入快照并调用原生激活接口。 */ async task => {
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
            const frozenPlan = task.inputSnapshots.find(input => input.source === assignedPlan)?.path;
            if (task.questionShard && JSON.stringify(shardAssignment(await json(frozenPlan), task.question_step)) !==
                JSON.stringify(task.questionShard))
              throw new SynthesisError('The frozen question step changed; use the revised plan in a new batch');
            const formalScene = Boolean(task.sceneDesignId);
            if (formalScene) await access.assignScene(task.childId, parent.id, assignedPlan, task.sceneDesignId);
            const instructions = formalScene
              ? task.prompt.split('\n').filter(line => !line.includes('父会话继续负责发布') && !line.startsWith('回交 scene.js')).join('\n')
              : task.prompt;
            const deliveryInstructions = formalScene
              ? '在自己的工作区保存工程、SceneProgram 和正式回执。用 workspace_id=scene-preview 执行 benchforge_task_code，用自己的 benchforge_scene_acceptance 核实正式入库身份，在 manifest.json 登记任务及修订。S1 由宿主放行及绑定，场景验收由你完成。'
              : 'Save deliverable paths in manifest.json. The parent collects them with benchforge_prepare(' + handoffRequest + ').';
            const inputInstructions = formalScene
              ? '阅读输入快照。benchforge_layout 省略 plan_path 和 scene_design_id，由宿主自动绑定。SceneProgram 的 scene_plan 来源填写宿主授权的原计划路径和场景 ID。'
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
          ? 'Remaining preparation work is waiting for the workspace batch budget' : undefined);
      } finally { await release(); }
    });
  }
  /** 读取并协调指定父会话的批次记录，补充原生活动状态后返回当前回执。 */
  async function read({parentId, batchKey, onlyChild}, signal) {
    const {root, dir, access} = await scope(parentId, false, signal);
    let identity;

    const recordPath = fileOf(dir, batchKey);
    let value = await serialized(dir, /** 串行读取并协调批次记录，验证父会话归属后补充原生活动状态。 */ async () => {
      const record = await json(recordPath);
      if (!record) return {parentId, batchKey, recordPath, state: 'not_started', acceptedCount: 0, tasks: []};
      if (record.parentId !== parentId) throw new SynthesisError('This batch belongs to another parent', 403);
      if (record.schema !== SCHEMA || record.batchKey !== batchKey || record.workspacePath !== root)
        throw new SynthesisError('This preparation batch does not match its managed workspace', 403);
      identity = structuredClone(record.identity);
      const release = await lock(path.join(dir, '.startup.lock'));
      if (!release) return receipt(record, recordPath, 'Workspace preparation registration is in progress');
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
    if (!onlyChild && !batchKey.startsWith('s2-scenes:') && identity && value.tasks.some(canStart) &&
        get('agents')?.get(parentId)) {
      value = await start({
        parentId, batchKey, tasks: identity.tasks,
        ...(identity.planPath ? {planPath: identity.planPath} : {}),
      }, signal);
    }
    let catalog;
    const readCatalog = () => catalog ??= readChildCatalog(get('sessionQuery'), parentId, signal);
    const [parentNativeActivity, ...taskActivities] = await Promise.all([
      nativeActivity(parentId),
      ...value.tasks.map(async task => {
        if (onlyChild && onlyChild !== task.childId) return {};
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
      if (!batchKey.startsWith('s2-scenes:') && task.state === 'accepted' && task.childOutputDirectory && activity.idleConfirmed) {
        try {
          task.handoff = await access.exportPreparation(task.childId, parentId, task.outputDirectory, task.childOutputDirectory, signal);
          if (activity.partial || ['terminated','inactive'].includes(activity.agentStatus)) task.handoff.partial = true;
          if (task.questionShard) task.handoff.question_shard = {...task.questionShard,
            plan: value.planPath, owner: task.childId, output_directory: task.handoff.directory || task.outputDirectory};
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
    return serialized(dir, async () => {
      const release = await lock(path.join(dir, '.startup.lock'));
      if (!release) return true;
      try {
        const record = await json(recordPath);
        if (!record || record.batchKey !== dispatch.batchKey) return false;
        const before = JSON.stringify(record.tasks);
        await refreshOwners(record,dir);
        const {active,sceneBatches} = await workspaceQueue(dir);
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
              task.sceneContinuationError = progress.reason || '正式采集无法继续；保留原服务回执。';
              task.sceneContinuationBlocked = true;
              continue;
            }
            if (!resumeSceneWorker || !slots || !task.sceneContinuationPending ||
                sceneWorkerWaiting(task.childId, agent)) continue;
            if (agent?.status === 'running' || agent?.inbox?.nextTurn?.length || agent?.inbox?.nextStep?.length) continue;
            if ((task.sceneNoProgressResumes || 0) >= MAX_SCENE_NO_PROGRESS) {
              task.sceneContinuationPending = false;
              task.sceneContinuationBlocked = true;
              task.sceneContinuationError = '子会话已连续三次结束，正式作业或验收进度没有变化；请查看保存的场景回执。';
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
  async function refill(parentId, signal, settledChildren = new Set(), sceneProduction) {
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
    for (const record of records) {
      const {batchKey, planPath, tasks} = record.identity;
      if (batchKey.startsWith('s2-scenes:')) continue;
      for (const child of record.tasks.filter(task => settledChildren.has(task.childId))) {
        const result = await read({parentId, batchKey, onlyChild: child.childId}, signal);
        const exported = result.tasks.find(task=>task.childId===child.childId);
        if (exported?.handoff?.files?.length) handoffs.push({
          batchKey, planPath, childId:child.childId, directory:exported.handoff.directory || exported.outputDirectory,
          revision:exported.handoff.revision, partial:exported.handoff.partial === true,
        });
      }
      if (record.tasks.some(task => canStart(task) || task.state === 'starting')) {
        const receipt = await start({parentId, batchKey, planPath, tasks}, signal);
        preparationPending ||= receipt.tasks.some(task => canStart(task) || task.state === 'starting');
      }
    }
    waiting ||= preparationPending;
    if (automatic) {
      automatic.complete = dispatch.designs.every(design => dispatch.accepted.has(design.id));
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
    return serialized(dir,async()=>{
      const release=await lock(path.join(dir,'.startup.lock'));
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
  return {start, read, refill, appendInputs, control};
}
