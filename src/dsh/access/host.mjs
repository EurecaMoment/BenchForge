import fs from 'node:fs/promises';
import {retainMenu, retainedMenu} from '../tools/invocation/stage_tools.mjs';
import {registerSegmentTool} from '../context/segments.mjs';
import {registerHistoryTool} from '../context/history_results.mjs';
import {projectRoleTools} from '../presets/subagent_policy.mjs';
import {refreshResidentInvocation} from '../tools/invocation/executor.mjs';
import {jobCorrection} from '../tools/invocation/tool_schemas.mjs';
import {handoffCorrection} from '../tools/invocation/handoff.mjs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {randomUUID} from 'node:crypto';
import Schema from '@deepseek-ai/schemastery';
import {defineDomain, domainTable} from '@deepseek-ai/dsh-storage-domain';
import {z} from 'zod';
import {AccessError, WorkspaceBindings, within} from './workspaces.mjs';
import {runWithAccessScope} from './context.mjs';
import {systemReadRoots} from './runtime.mjs';
import {publishResources} from './resources.mjs';
import {lookupWorkspaceRoots, retireSessionRegistrations} from './workspace_registry.mjs';

export const name = 'benchforge-access';
export const inject = ['storageDomain', 'workspaceRegistry', 'sandboxPolicy', 'tools'];
export const Config = Schema.object({
  revision: Schema.string().default('live-production-v1'),
  workspaceRoot: Schema.string().required(), resourceRoot: Schema.string().required(),
  ownerId: Schema.string().default('host-owner'), readOnlyRoots: Schema.array(Schema.string()).default([]),
  skillsSource: Schema.string(), supportSource: Schema.string(),
});
const bindings = defineDomain({name: 'benchforge_access', version: 1, tables: {
  identity: domainTable(z.object({hostId: z.string(), sessionRegistrationsRetired: z.boolean().optional()})),
  workspaces: domainTable(z.object({hostId: z.string(), ownerId: z.string(), sessionId: z.string(),
    workspaceId: z.string(), rootPath: z.string(), registeredProject: z.literal(true).optional(),
    parentSessionId: z.string().optional(), artifactRootId: z.string().optional(),
    sceneAssignment: z.object({parent_session_id:z.string(),plan_path:z.string(),design_id:z.string(),
      workspace_id:z.string().optional(),plan_family:z.string().optional(),revision:z.number().int().positive().optional(),
      prior_plan_paths:z.array(z.string()).optional()}).optional(),
    state: z.enum(['reserved', 'active']), policyEpoch: z.number().int().positive(),
    rootGeneration: z.number().int().positive(), grantEpoch: z.number().int().nonnegative().optional(), createdAt: z.number(),
    migrationFrom: z.object({sessionId: z.string(), revision: z.string(), copiedAt: z.number()}).optional(),
    handoffs: z.record(z.string(), z.object({signature:z.string(),directory:z.string(),revision:z.number().int().positive(),
      files:z.array(z.string()),versions:z.record(z.string(),z.object({size:z.number(),mtimeMs:z.number(),ctimeMs:z.number(),ino:z.number()}))})).optional(),
    grants: z.array(z.object({path: z.string(), source: z.string(), kind: z.literal('input'), parentSessionId: z.string(), revision: z.number().int().positive().optional()})),
  })),
}});

/** A Host service, deliberately not a Remote or a model tool. */
/** Assemble managed workspaces, read-only resources, and session authorization services, binding access policy registration and release to the host and session lifecycle. */
export async function apply(ctx, config) {
  if (typeof ctx.sandboxPolicy.registerReadAccess !== 'function')
    throw new AccessError('BenchForge requires the native read-access policy extension', 'BENCHFORGE_ACCESS_UNAVAILABLE');
  const domain = await ctx.storageDomain.open(bindings);
  ctx.effect(() => () => domain.close(), name);
  const table = domain.table('identity');
  let host = table.get('host');
  if (!host) { host = {hostId: randomUUID()}; await table.put('host', host); }
  const store = new WorkspaceBindings({table: domain.table('workspaces'), ...host,
    ownerId: config.ownerId, workspaceRoot: config.workspaceRoot, resourceRoot: config.resourceRoot});
  await store.initialize();
  if (!host.sessionRegistrationsRetired) {
    await retireSessionRegistrations(store, ctx.workspaceRegistry);
    await table.put('host', {...host, sessionRegistrationsRetired: true});
  }
  const packageDirectory = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
  const skillsRoot = await publishResources(config.skillsSource || path.join(packageDirectory, 'skills'),
    store.resourceRoot, 'skills', /\.md$/i);
  const supportSource = config.supportSource || path.join(packageDirectory, 'dist', 'task_support');
  const publishedRoots = [skillsRoot];
  try { publishedRoots.push(await publishResources(supportSource, store.resourceRoot, 'task-support', /\.(?:md|py|json)$/i)); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  const roots = [...await systemReadRoots(), ...await Promise.all(config.readOnlyRoots.map(/** Parse explicit read-only roots, rejecting drive roots, overlapping managed directories, and paths not matching source markers. */ async value => {
    if (!path.isAbsolute(value)) throw new AccessError('Read-only resource roots must be absolute');
    const actual = await fs.realpath(value);
    if (actual === path.parse(actual).root || within(actual, store.workspaceRoot) || within(actual, store.resourceRoot))
      throw new AccessError('Read-only resource grant must not expose other managed workspaces');
    if (/(?:^|[\\/])(?:third_party|\.deployment|\.ssh|\.aws|\.git|config)(?:[\\/]|$)/i.test(actual))
      throw new AccessError('Read-only resources must be published outside source, deployment and credential directories');
    for (const marker of ['.git', 'conda-meta']) {
      if (await fs.access(path.join(actual, marker)).then(() => true, error => {
        if (['ENOENT', 'ENOTDIR'].includes(error.code)) return false;
        throw error;
      })) throw new AccessError('Repository and whole Conda environment grants are not permitted');
    }
    return actual;
  }))];
  const active = new WeakMap();
  const resident = new Set();
  for (const agent of ctx.get('agents')?.list() || []) {
    if (agent.session?.header?.agentPreset !== 'benchforge') continue;
    retainMenu(agent);
    resident.add(agent.id);
  }
  /** Determine if the session is managed by the BenchForge workspace based on preset identity or existing bindings. */
  const managed = session => session?.header.agentPreset === 'benchforge' ||
    Boolean(session?.header.id && domain.table('workspaces').get(session.header.id));
  /** Inspect both bound sessions and presets under composition to identify agents requiring managed authorization. */
  const managedAgent = agent => managed(agent?.session) ||
    agent?.ctx?.get?.('agentPresets')?.composedPreset(agent.ctx) === 'benchforge';
  // A preset change on a blank DSH session skips agent/create. Its original
  // cwd is immutable. Adopt only the project that already lists this session.
  function blankMemberProject(session, preset) {
    const {header} = session;
    if (header.parentSession || preset !== 'benchforge') return;
    const project = ctx.workspaceRegistry.list().find(entry =>
      entry.path === header.cwd && entry.sessionIds?.includes(header.id));
    if (!project) return;
    const boundary = ctx.get('agents').turnBoundaryOf(session);
    if (boundary.lastTurn !== 0 || boundary.openTurnStartSeq !== null) return;
    return project;
  }
  async function bindBlankProject(agent) {
    if (domain.table('workspaces').get(agent.id) || !managedAgent(agent)) return;
    const project = blankMemberProject(agent.session, 'benchforge');
    if (project) await store.reserve(agent.id, undefined, project);
  }
  const tools = ctx.get('tools');
  const ownsSession = agent => agent?.session?.header?.agentPreset === 'benchforge' && active.has(agent.session);
  const historyAvailable = tools && registerHistoryTool(tools, ownsSession);
  const segmentAvailable = tools && registerSegmentTool(tools, agent => ownsSession(agent) && !retainedMenu(agent));
  const roleMasks = new WeakMap();
  function refreshRole(agent) {
    if (!active.has(agent.session) || agent.session.header.agentPreset !== 'benchforge') return;
    if (resident.has(agent.session.header.parentSession)) retainMenu(agent);
    refreshResidentInvocation(agent, ctx);
    const preset = ctx.get('agentPresets')?.definitions?.get('benchforge');
    const policy = preset?.config?.plugins?.find(row => row.id === 'benchforge-subagent-policy');
    roleMasks.get(agent)?.();
    const release = projectRoleTools(agent, store, policy?.config?.parentTools || []);
    if (release) roleMasks.set(agent, release);
    else roleMasks.delete(agent);
  }
  function refreshActiveRoles() {
    for (const agent of ctx.get('agents')?.list() || []) refreshRole(agent);
  }
  ctx.on('ready', refreshActiveRoles);
  ctx.effect(() => () => {
    for (const agent of ctx.get('agents')?.list() || []) roleMasks.get(agent)?.();
  }, 'benchforge-role-tools');
  const service = {
    projectsRoleTools: true,
    refreshActiveRoles,
    historyAvailable, segmentAvailable,
    revision: config.revision || 'live-production-v1',
    /** Bind workbench and collection file root directories to the trusted session for querying. */
    rootsFor: (sessionIds, configuredPaths) => lookupWorkspaceRoots(store, ctx.workspaceRegistry, sessionIds, configuredPaths),
    /** Reads managed workspace bindings by session identifier. */
    inheritSceneSelection: (...args) => store.inheritSceneSelection(...args),
    get: id => store.get(id), /** Construct a trusted access scope from the active session workspace. */ scope: session => store.scope(session),
    /** Use DSH native session headers to verify reservation bindings for workbench queries before the first send. */
    scopeForHeader: async header => {
      const agent = ctx.get('agents')?.get?.(header.id);
      if (agent && managedAgent(agent) && !active.has(agent.session)) await activate(agent);
      if (!agent && !domain.table('workspaces').get(header.id)) {
        // A workbench tab can read a persisted session before its agent is resumed.
        const query = ctx.get('sessionQuery'), presets = ctx.get('agentPresets');
        if (query && presets) {
          const project = await query.inspectSession(header.id, session =>
            blankMemberProject(session, presets.presetForSession(session)));
          if (project) await store.reserve(header.id, undefined, project);
        }
      }
      await store.activate(header);
      return store.scope({header});
    },
    /** Reserve workspace for session and record optional parent session attribution. */
    storedHeader(id) {
      const row = store.get(id);
      return {id: row.sessionId, cwd: row.rootPath, parentSession: row.parentSessionId};
    },
    reserve: (id, parentId) => store.reserve(id, parentId),
    assignScene: (id, parentId, plan, design) => store.assignScene(id, parentId, plan, design),
    sceneOwner: (parentId, family, design) => store.sceneOwner(parentId, family, design),
    /** Establish managed project bindings for template sessions imported by the host and already registered. */
    bindImportedProject: async header => {
      if (header.parentSession || header.agentPreset !== 'benchforge') throw new AccessError('Imported project requires a root BenchForge session');
      const root = await fs.realpath(header.cwd);
      const project = ctx.workspaceRegistry.list().find(entry =>
        entry.path === root && entry.sessionIds?.includes(header.id));
      if (!project) return;
      await store.reserve(header.id, undefined, project);
      await store.activate(header);
    },
    /** Create immutable snapshots of authorized inputs from the parent workspace for sub-session reading. */
    snapshotInput: async (id, parentId, source, options) => {
      const snapshot = await store.snapshotInput(id, parentId, source, options);
      const agent = options?.append && ctx.get('agents')?.get(id);
      if (agent) await activate(agent);
      return snapshot;
    },
    /** Export files prepared by the child session to the draft directory specified by the parent session. */
    exportPreparation: (id, parentId, destination, assignedDirectory, signal) =>
      store.exportPreparation(id, parentId, destination, assignedDirectory, signal), skillsRoot,
    // Host administration only: callers must obtain the file manifest from
    // authorized database records or an explicit owner review, never tool args.
    /** Verify stopped source sessions and their versions, then prepare new session migrations for explicitly selected files. */
    prepareMigration: async ({sourceSessionId, newSessionId, sourceRevision, files}, signal) => {
      if (ctx.get('agents')?.get(sourceSessionId)?.status === 'running')
        throw new AccessError('Stop the source conversation before migrating its files');
      const query = ctx.get('sessionQuery');
      if (!query) throw new AccessError('Official session query service is unavailable');
      const observed = await query.observeSession(sourceSessionId, {signal, projectionMode: 'none'});
      try {
        const revision = observed.revision ?? {cursor: observed.cursor};
        if (observed.header.id !== sourceSessionId || !observed.header.cwd ||
            sourceRevision === undefined || JSON.stringify(revision) !== JSON.stringify(sourceRevision))
          throw new AccessError('Source conversation identity or revision changed');
        if (sourceSessionId === newSessionId) throw new AccessError('Migration must create a new conversation');
        await store.reserve(newSessionId);
        /** Re-verify source session directories, versions, and runtime status before migration submission; reject changes occurring after preview. */
        const verifySource = async () => {
          const current = await query.observeSession(sourceSessionId, {signal, projectionMode: 'none'});
          try {
            if (ctx.get('agents')?.get(sourceSessionId)?.status === 'running' ||
                current.header.cwd !== observed.header.cwd ||
                JSON.stringify(current.revision ?? {cursor: current.cursor}) !== JSON.stringify(sourceRevision))
              throw new AccessError('Source conversation changed during migration; refresh its preview');
          } finally { current[Symbol.dispose](); }
        };
        return await store.migrateFiles(newSessionId, observed.header, sourceRevision, files, signal, verifySource);
      } finally { observed[Symbol.dispose](); }
    },
  };
  ctx.provide('benchforgeAccess', service);
  ctx.on('agent/create', /** Reserve an isolated workspace before creating a managed session, and verify bindings between the parent session and incoming directories. */ async (request, next) => {
    const options = request.options;
    const parentId = options.meta?.parentSession;
    const parentBound = parentId && domain.table('workspaces').get(parentId);
    if (options.meta?.agentPreset !== 'benchforge' && !parentBound) return next();
    // The native controller resolves the selected workspace to a real directory; reuse only top-level projects matching the registry.
    const project = !parentId && ctx.workspaceRegistry.list().find(entry => entry.path === options.meta?.cwd);
    const row = await store.reserve(options.sessionId, parentId, project || undefined);
    request.options = {...options, meta: {...options.meta, agentPreset: options.meta?.agentPreset || 'benchforge', cwd: row.rootPath}};
    return next();
  });
  /** Validate session workspace bindings and install next-generation read-only access policies; release authorization with the Agent. */
  async function activate(agent) {
    if (!managedAgent(agent)) return;
    await bindBlankProject(agent);
    const row = await store.activate(agent.session.header);
    const current = ctx.sandboxPolicy.resolve({session: agent.session}).readAccess;
    if (active.get(agent.session) === (row.grantEpoch || 0) && current?.roots.includes(row.rootPath)) return;
    const executionGeneration = Math.max(row.policyEpoch, current ? current.epoch + 1 : 1);
    const dispose = ctx.sandboxPolicy.registerReadAccess(agent.session, {
      roots: [row.rootPath, ...roots, ...publishedRoots, ...row.grants.map(grant => grant.path)],
      // A quarantined live session retains its policy identity across reauthorization.
      policyId: current?.policyId === 'migration-required:' + agent.id ? current.policyId : row.workspaceId,
      epoch: executionGeneration,
    });
    active.set(agent.session, row.grantEpoch || 0);
    refreshRole(agent);
    agent.ctx.effect(() => () => { active.delete(agent.session); dispose(); }, name);
  }
  ctx.on('agent/created', async ({agent}) => {
    // Native spawn sets cwd before it joins the parent's preset. A previously
    // activated workspace can now see additional inherited tools.
    const early = active.has(agent.session);
    await activate(agent);
    if (early) refreshRole(agent);
  });
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (!['subagent', 'subagent_fork', 'benchforge_prepare', 'benchforge_isaac_sim'].includes(exec.name) ||
        !exec.agent || !managedAgent(exec.agent) || !active.has(exec.agent.session)) return next();
    if (exec.name === 'benchforge_isaac_sim') {
      const reason = jobCorrection(exec.arguments);
      return reason ? {kind:'deny', reason, info:{name:'BenchForgeInputError', code:'JOB_ID_REQUIRED'}} : next();
    }
    const reason = await handoffCorrection(exec);
    if (!reason) return next();
    return {kind: 'deny', reason, info: {name: 'BenchForgeInputError', code: 'INPUT_SNAPSHOT_REQUIRED'}};
  });
  ctx.on('agent-preset/selected', async (id, preset) => {
    if (preset !== 'benchforge') return;
    const agent = ctx.get('agents')?.get(id);
    if (agent) await bindBlankProject(agent);
  });
  for (const agent of ctx.get('agents')?.list() || []) {
    // Existing unbound conversations remain readable in the UI; tools reject
    // their scope until an explicit migration has established a trusted root.
    try { await activate(agent); }
    catch (error) {
      if (error.code !== 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED') throw error;
      const previous = ctx.sandboxPolicy.resolve({session: agent.session}).readAccess;
      ctx.sandboxPolicy.registerReadAccess(agent.session, {roots: [],
        policyId: previous?.policyId || 'migration-required:' + agent.id, epoch: (previous?.epoch || 0) + 1});
      ctx.logger(name).warn('Conversation %s requires workspace migration', agent.id);
    }
  }
  ctx.on('tools/execute', /** Verify the authorization generation before tool execution, and invoke the official execution chain within a trusted async scope. */ async (exec, next) => {
    const session = exec.agent?.session;
    if (managedAgent(exec.agent)) {
      if (!active.has(session)) await activate(exec.agent);
      const row = store.get(session.header.id);
      if (active.get(session) !== (row.grantEpoch || 0)) await activate(exec.agent);
      if (active.get(session) !== (row.grantEpoch || 0)) throw new AccessError('Conversation access policy is not active');
      return runWithAccessScope(store.scope(session), next);
    }
    return next();
  }, {prepend: true});
  ctx.on('working-directory/access', /** Restrict managed sessions to accessing only their bound working directory, except for sessions with full access permissions. */ async (request, next) => {
    if (!managedAgent(request.agent)) return next();
    if (!active.has(request.agent.session)) await activate(request.agent);
    const row = store.get(request.agent.id);
    if (ctx.sandboxPolicy.resolve({session: request.agent.session}).mode === 'danger-full-access') return next();
    const current = ctx.get('workingDirectory')?.get(request.agent.session) || row.rootPath;
    const requested = request.path === null ? current : path.resolve(current, request.path);
    if (!within(row.rootPath, await fs.realpath(requested)))
      throw new AccessError('Working directory must remain inside this conversation workspace');
    return next();
  });
}
