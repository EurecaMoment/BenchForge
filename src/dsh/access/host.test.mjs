import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {apply} from './host.mjs';
import {currentAccessScope} from './context.mjs';

/** Establish an access host fixture with temporary directories, in-memory storage, and event hooks to facilitate verification of authorized creation and release. */
async function host(t) {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'bf-access-host-'));
  t.after(() => fs.rm(folder, {recursive: true, force: true}));
  const skill = path.join(folder, 'source-skills', 'test-skill');
  await fs.mkdir(skill, {recursive: true});
  await fs.writeFile(path.join(skill, 'SKILL.md'), '---\nname: test-skill\ndescription: test\n---\nUsage');
  const tables = new Map(), hooks = new Map(), policies = new WeakMap(), active = [];
  const ctx = {
    storageDomain: {/** Provide a table-isolated in-memory storage domain for host plugin tests to persist access bindings. */ open: async () => ({/** Reuse in-memory record sets by table name to simulate independent tables within the storage domain. */ table(name) {
      if (!tables.has(name)) {
        const rows = new Map();
        tables.set(name, {entries: () => rows.entries(), /** Read in-memory records or mock services by test key. */ get: key => rows.get(key), /** Save copies of test records to simulate persistent writes and prevent reference sharing. */ put: async (key, value) => rows.set(key, structuredClone(value))});
      }
      return tables.get(name);
    }, /** Simulate resource closure, and record release counts if the test case configures a counter. */ close: async () => {}})},
    workspaceRegistry: {list: () => []},
    sandboxPolicy: {
      /** Return current session's test permission mode and registered read-only policies. */
      resolve: ({session}) => ({mode: 'workspace-write', readAccess: policies.get(session)}),
      /** Register the test read-only policy and return a release function that invalidates previous authorizations. */
      registerReadAccess(session, policy) { policies.set(session, policy); return () => policies.set(session, {...policy, epoch: policy.epoch + 1, roots: []}); },
    },
    /** Resolve test context by service name; the active Agent list is provided separately by fixtures. */
    get: name => name === 'agents' ? {/** Return the set of active Agents currently held by the fixture. */ list: () => active, get: id => active.find(agent => agent.id === id), turnBoundaryOf: session => session.boundary} : ctx[name],
    /** Write back plugin-provided services to the test context for subsequent assertion calls. */
    provide: (name, value) => {ctx[name] = value;},
    /** Provide resource lifecycle interfaces for minimal host fixtures. */
    effect: () => {}, /** Store plugin listeners by event name to allow tests to explicitly trigger lifecycle events. */ on: (name, listener) => hooks.set(name, listener), /** Provide a test log interface to avoid dependency on the real logging service. */ logger: () => ({/** Accept fixture log warning calls to maintain minimal host interface integrity. */ warn() {}}),
  };
  await apply(ctx, {workspaceRoot: path.join(folder, 'workspaces'), resourceRoot: path.join(folder, 'resources'),
    ownerId: 'owner', readOnlyRoots: [], skillsSource: path.dirname(skill)});
  /** Create test sessions or workspace adapters; when session paths are overridden, execute along native creation and activation hooks. */
  const create = async (id, parentSession, cwd = folder) => {
    const options = {sessionId: id, meta: {agentPreset: 'benchforge', cwd, ...(parentSession ? {parentSession} : {})}};
    const request = {options};
    const prepared = await hooks.get('agent/create')(request, async () => request.options);
    const disposers = [], agent = {id, session: {header: {id, ...prepared.meta}}, ctx: {/** Execute and save the Agent resource releaser to allow tests to verify that authorization is released with the session. */ effect: factory => disposers.push(factory())}};
    await hooks.get('agent/created')({agent});
    active.push(agent);
    return {agent, prepared, disposers};
  };
  return {ctx, hooks, create, policies, folder, active};
}

test('native creation assigns isolated roots and all tools receive trusted scope', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: native creation assigns isolated roots and all tools receive trusted scope. */ async t => {
  const {ctx, hooks, create, policies, folder} = await host(t);
  const a = await create('a'), b = await create('b', 'a');
  assert.notEqual(a.prepared.meta.cwd, folder);
  assert.notEqual(a.prepared.meta.cwd, b.prepared.meta.cwd);
  assert.deepEqual(ctx.benchforgeAccess.rootsFor(['a']).map(row => row.path), [a.prepared.meta.cwd]);
  assert.deepEqual(ctx.benchforgeAccess.rootsFor(['b']).map(row => row.path), [b.prepared.meta.cwd]);
  const observed = await hooks.get('tools/execute')({agent: b.agent, arguments: {session_id: 'a'}}, async () => currentAccessScope());
  assert.equal(observed.session_id, 'b');
  assert.equal(observed.parent_session_id, 'a');
  assert.equal(currentAccessScope(), undefined);
  assert.ok(policies.get(a.agent.session).roots.includes(ctx.benchforgeAccess.skillsRoot));
  assert.ok(!policies.get(a.agent.session).roots.includes(folder));
  await assert.rejects(hooks.get('tools/execute')({agent: {session: {header: {id: 'legacy', agentPreset: 'benchforge', cwd: folder}}}}, async () => {}),
    {code: 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED'});
});

test('execution generations can advance without changing durable database policy', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: execution generations can advance without changing durable database policy. */ async t => {
  const {ctx, hooks, create, policies} = await host(t), {agent, disposers} = await create('a');
  disposers[0]();
  const revoked = policies.get(agent.session).epoch;
  await hooks.get('agent/created')({agent});
  assert.ok(policies.get(agent.session).epoch > revoked);
  assert.equal(ctx.benchforgeAccess.scope(agent.session).policy_epoch, 1);
});

test('a registered project is shared by top-level sessions and not inherited by children', async t => {
  const {ctx, create, policies, folder} = await host(t);
  const directory = path.join(folder, 'project');
  await fs.mkdir(directory);
  const project = {id: 'registered-project', path: await fs.realpath(directory), title: 'My project'};
  ctx.workspaceRegistry.list = () => [project];
  const [first, second] = await Promise.all([create('one', undefined, project.path), create('two', undefined, project.path)]);
  for (const entry of [first, second]) {
    assert.equal(entry.agent.session.header.cwd, project.path);
    const scope = ctx.benchforgeAccess.scope(entry.agent.session);
    assert.equal(scope.root_path, project.path);
    assert.equal(scope.workspace_id, project.id);
    assert.ok(policies.get(entry.agent.session).roots.includes(project.path));
  }
  assert.deepEqual(ctx.benchforgeAccess.rootsFor(['one', 'two']).map(entry => entry.path), [project.path]);
  const child = await create('child', 'one', project.path);
  assert.notEqual(child.prepared.meta.cwd, project.path);
  assert.ok(!policies.get(child.agent.session).roots.includes(project.path));
  const unselected = await create('another', undefined, folder);
  assert.notEqual(unselected.prepared.meta.cwd, folder);
  ctx.workspaceRegistry.list = () => [{...project, id: 'rejoined-sidebar-group'}];
  const again = await create('three', undefined, project.path);
  assert.equal(ctx.benchforgeAccess.scope(again.agent.session).workspace_id, project.id);
});


test('switching a blank project member to BenchForge binds the first workbench read and tool', async t => {
  const {ctx, hooks, active, folder, policies} = await host(t);
  const cwd = path.join(folder, 'selected');
  await fs.mkdir(cwd);
  const project = {id:'project', path:cwd, sessionIds:['member','started']};
  ctx.workspaceRegistry.list = () => [project];
  function switched(id, lastTurn = 0) {
    const session = {header:{id, cwd, agentPreset:'standard'}, boundary:{lastTurn, openTurnStartSeq:null}};
    const agent = {id, session, ctx:{get:() => ({composedPreset:() => 'benchforge'}), effect() {}}};
    active.push(agent);
    return agent;
  }
  const member = switched('member');
  const scope = await ctx.benchforgeAccess.scopeForHeader(member.session.header);
  assert.equal(scope.workspace_id, project.id);
  assert.deepEqual(await hooks.get('tools/execute')({agent:member}, () => currentAccessScope()), scope);
  assert.ok(policies.get(member.session).roots.includes(cwd));
  for (const agent of [switched('outsider'), switched('started', 1)]) {
    await assert.rejects(ctx.benchforgeAccess.scopeForHeader(agent.session.header),
      {code:'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED'});
  }
});

test('a native child can acquire a preset after its working directory was activated', async t => {
  const {ctx, hooks, create} = await host(t);
  await create('parent');
  const request = {options:{sessionId:'late', meta:{parentSession:'parent', origin:'subagent'}}};
  const {meta} = await hooks.get('agent/create')(request, async () => request.options);
  let visible = [], restrictions;
  const tools = {
    definitions: () => visible,
    restrict: ({deny}) => {restrictions = deny; return () => {restrictions = null;};},
  };
  ctx.agentPresets = {definitions:new Map([['benchforge',{config:{plugins:[
    {id:'benchforge-subagent-policy',config:{parentTools:['benchforge_pipeline_run']}},
  ]}}]])};
  const agent = {id:'late',session:{header:{id:'late',...meta}},
    ctx:{get: name => name === 'tools' ? tools : undefined, effect() {}}};
  await hooks.get('working-directory/access')({agent, path:meta.cwd}, async () => {});
  visible = ['benchforge_pipeline_run','benchforge_task_code','benchforge_review_item'].map(name => ({name}));
  await hooks.get('agent/created')({agent});
  assert.deepEqual(restrictions, ['benchforge_pipeline_run','benchforge_review_item']);
});

test('native delegation names the missing parent snapshots before starting any worker', async t => {
  const {hooks, create, folder} = await host(t);
  const {agent} = await create('parent');
  const root = agent.session.header.cwd;
  const inputs = ['tasks/input/a.jsonl','tasks/input/example.json','tasks/input/notes with spaces.txt'];
  await fs.mkdir(path.join(root,'tasks/input'),{recursive:true});
  for (const file of inputs) await fs.writeFile(path.join(root,file),'input');
  const prompt = 'Read ' + inputs.map(file => '`' + file + '`').join(', ') + '. Write tasks/new.jsonl';
  const call = (name, args) => hooks.get('tools/pre-execute')({agent,name,arguments:args},
    () => ({kind:'allow'}));
  for (const name of ['subagent','subagent_fork']) {
    const decision = await call(name, {prompt});
    assert.equal(decision.kind, 'deny');
    assert.match(decision.reason,/benchforge_prepare/);
    for (const file of inputs) assert.ok(decision.reason.includes(file));
    assert.ok(!decision.reason.includes('tasks/new.jsonl'));
    assert.equal((await call(name,{prompt:'Write tasks/new.jsonl from these inline data.'})).kind,'allow');
    assert.equal((await call(name,{prompt:'Read ' + path.join(root,inputs[0])})).kind,'deny');
    assert.equal((await call(name,{prompt:'Example: "' + path.join(folder,'other.txt') + '"'})).kind,'allow');
  }
  const start = inputFiles => call('benchforge_prepare',{action:'start',tasks:[{key:'group',prompt,inputFiles}]});
  assert.equal((await start([inputs[0]])).kind,'deny');
  assert.equal((await start(['tasks/input'])).kind,'allow');
  assert.equal((await start(inputs)).kind,'allow');
  assert.equal((await call('benchforge_prepare',{action:'status'})).kind,'allow');
});
