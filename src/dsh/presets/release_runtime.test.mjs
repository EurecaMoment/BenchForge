import test from 'node:test';
import assert from 'node:assert/strict';
import {createReleaseBoundary, releaseOptions} from './release_runtime.mjs';
import {residentInvocations} from '../tools/invocation/resident.mjs';

test('a release drains current tools and queues successor tools until adoption completes', async () => {
  let execute;
  const cleanups = [];
  const boundary = createReleaseBoundary({
    get: () => ({list: () => []}),
    on: (_name, middleware) => { execute = middleware; },
    effect: callback => cleanups.push(callback()),
  }, {backendActive: async () => false});
  const firstDone = Promise.withResolvers();
  const first = execute({name: 'benchforge_pipeline_run'}, () => firstDone.promise);
  await Promise.resolve();
  let adopting = false, secondStarted = false;
  const adopted = Promise.withResolvers();
  const release = boundary(async () => { adopting = true; await adopted.promise; });
  const second = execute({name: 'benchforge_scene_evidence'}, () => { secondStarted = true; });
  firstDone.resolve();
  await first;
  assert.equal(secondStarted, false);
  while (!adopting) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(secondStarted, false);
  adopted.resolve();
  await release;
  await second;
  assert.equal(secondStarted, true);
  cleanups.forEach(cleanup => cleanup());
});

test('failed adoption releases queued tools and retains the original error', async () => {
  let execute;
  const boundary = createReleaseBoundary({get: () => ({list: () => []}), on: (_name, middleware) => { execute = middleware; }, effect() {}},
    {backendActive: async () => false});
  await assert.rejects(boundary(async () => { throw new Error('adoption failed'); }), /adoption failed/);
  let ran = false;
  await execute({name: 'benchforge_scene_evidence'}, () => { ran = true; });
  assert.equal(ran, true);
});

test('Host replacement closes retired domains and ignores Loader mutations of prior declarations', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const profile = {overlays: [{insert: [{id: 'benchforge-access', name: 'access-old'},
    {id: 'preset-benchforge', config: {plugins: [{id: 'benchforge-tools', name: 'tools-old'}]}}]}]};
  const order = [];
  const overlays = [{insert: [{id: 'benchforge-access', name: 'access-new'},
    {id: 'preset-benchforge', config: {plugins: [{id: 'benchforge-tools', name: 'tools-new'}]}}]}];
  await publishHostGeneration({
    ctx: {loader: {entries: () => []}, get: () => ({get: () => ({close: async () => order.push('close')})})},
    root: {}, profile, overlays,
    domainOwners: [{id: 'benchforge-access', storage_domain: 'benchforge_access'}],
    requiredIds: ['benchforge-access', 'preset-benchforge'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async (_root, patches, _name, required) => {
      if (!required.length) {
        order.push('retire');
        assert.equal(patches[0].insert.some(row => row.id === 'benchforge-access'), false);
        assert.equal(patches[0].insert[0].config.plugins[0].name, 'tools-old');
        profile.overlays[0].insert.forEach(row => { row.disabled = true; });
      } else {
        order.push('adopt');
        assert.equal(patches[0].insert.length, 2);
        assert.equal(patches[0].insert[1].config.plugins[0].name, 'tools-new');
        assert.equal(patches[0].insert.some(row => row.disabled), false);
      }
    },
  });
  assert.deepEqual(order, ['retire', 'close', 'adopt']);
  assert.equal(overlays[0].insert.some(row => row.disabled), false);
});

test('settled required entries recover disposal tombstones without changing an explicit disabled target', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const entry = {options: {id: 'query'}, disabled: true, fiber: {state: 4},
    async update(options) { assert.equal(options.disabled, false); this.disabled = false; this.fiber.state = 2; }};
  const profile = {overlays: []};
  await publishHostGeneration({
    ctx: {loader: {entries: () => [entry], await: async () => {}}, get() {}},
    root: {}, profile, overlays: [{insert: [{id: 'query', name: 'query-new'}]}],
    domainOwners: [], requiredIds: ['query'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async () => { throw new Error('required dependent pending'); },
  });
  assert.equal(entry.fiber.state, 2);
});

test('a new preset publishes the complete tool roster in one reconciliation', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const profile = {overlays: []}, published = [];
  const overlays = [{insert: [{id: 'preset-benchforge', config: {
    plugins: [{id: 'benchforge-tools', name: 'tools-new'}, {id: 'other', name: 'other-old'}],
  }}]}];
  await publishHostGeneration({
    ctx: {}, root: {}, profile, overlays, domainOwners: [],
    requiredIds: ['preset-benchforge', 'benchforge-tools'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async (_root, patches) => published.push(patches),
  });
  assert.deepEqual(published, [overlays]);
});

function liveStep(options = {}) {
  const handlers = {};
  const session = {header: {origin: 'subagent'}};
  const agent = {session, ctx: {get: () => ({composedPreset: () => 'benchforge'})}};
  const state = {openTurnStartSeq: 1, lastStepBoundary: {kind: 'start', seq: 2}};
  const boundary = createReleaseBoundary({
    get: () => ({list: () => [agent], turnBoundaryOf: () => state}),
    on: (name, handler) => { handlers[name] = handler; },
    effect() {},
  }, {backendActive: async () => false, ...options});
  const preStep = next => handlers['agent/pre-step']({agent, signal: new AbortController().signal}, next);
  const call = next => handlers['tools/execute']({name: 'benchforge_pipeline_run', agent}, next);
  const step = kind => {
    state.lastStepBoundary = {kind, seq: state.lastStepBoundary.seq + 1};
    handlers['session/event'](session, {type: 'step/' + kind});
  };
  const post = (tool, next) => handlers['tools/post-execute']({agent, ...tool}, {}, next);
  return {boundary, preStep, call, step, session, agent, state, post};
}

test('a model already generating when observer mounts executes its original tool before retirement',
  {timeout: 2000}, async () => {
    const {boundary, call, step, preStep} = liveStep();
    const order = [];
    const adopted = Promise.withResolvers();
    const started = Promise.withResolvers();
    const release = boundary(async () => {
      order.push('retire');
      started.resolve();
      await adopted.promise;
      order.push('publish');
    });
    await call(() => order.push('tool'));
    await call(() => order.push('parallel tool'));
    assert.deepEqual(order, ['tool', 'parallel tool']);
    step('end');
    await started.promise;
    const following = preStep(() => { order.push('new step'); return {kind: 'enter'}; });
    await Promise.resolve();
    assert.equal(order.at(-1), 'retire');
    adopted.resolve();
    await Promise.all([release, following]);
    assert.deepEqual(order, ['tool', 'parallel tool', 'retire', 'publish', 'new step']);
  });

test('defer an open step without blocking its calls or leaving the next release locked', async () => {
  const {boundary, step, call} = liveStep({timeoutMs: 0});
  await assert.rejects(boundary(assert.fail), /deferred/);
  assert.equal(await call(() => 'retained'), 'retained');
  step('end');
  assert.equal(await boundary(() => 'adopted'), 'adopted');
});

test('admission spans prompt assembly, rejection and failure leave no open step', async () => {
  const {boundary, step, preStep} = liveStep({timeoutMs: 0});
  step('end');
  await preStep(() => ({kind: 'reject'}));
  await assert.rejects(preStep(() => { throw new Error('failed'); }), /failed/);
  await boundary(() => {});
  await preStep(() => ({kind: 'enter'}));
  await assert.rejects(boundary(assert.fail), /deferred/);
  step('start');
  await assert.rejects(boundary(assert.fail), /deferred/);
  step('end');
  await boundary(() => {});
});

test('native DSH retains in-use registrations across preset publication', async () => {
  const {Context} = await import('@deepseek-ai/cordis');
  const {AgentPresetRegistry} = await import('@deepseek-ai/dsh-agent-preset-registry');
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const ctx = new Context();
  const registry = new AgentPresetRegistry(ctx, {default: 'benchforge'});
  // Substitute only the Loader mount and its audit. The registry owns the actual
  // registration, retirement, lease acquisition, user count and collection.
  registry.activate = async record => {
    const key = new Map(record.config.plugins.map(row => [row.id, row.name]));
    record.generation = {key, users: 0, retired: false, scope: {dispose: () => key.clear()}};
  };
  registry.diagnostic = async () => undefined;
  const config = name => ({id: 'benchforge', plugins: [{id: 'benchforge-tools', name}]});
  let unregister = await registry.register(config('old'));
  const old = await registry.acquireScope('benchforge');
  const overlays = [{insert: [{id: 'preset-benchforge', config: config('new')}]}];
  await publishHostGeneration({
    ctx, root: ctx, profile: {overlays: []}, overlays, domainOwners: [], requiredIds: ['preset-benchforge'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async (_root, patches) => {
      await unregister();
      unregister = await registry.register(patches[0].insert[0].config);
    },
  });
  const next = await registry.acquireScope('benchforge');
  assert.equal(old.key.get('benchforge-tools'), 'old');
  assert.equal(next.key.get('benchforge-tools'), 'new');
  await old[Symbol.asyncDispose]();
  assert.equal(old.key.size, 0);
  assert.equal(next.key.size, 1);
  await next[Symbol.asyncDispose]();
  await unregister();
  await ctx.fiber.dispose();
});

test('a UI-only update waits for tools while the inference roster remains leased', async () => {
  const {boundary, call} = liveStep();
  const running = Promise.withResolvers();
  const first = call(() => running.promise);
  const events = [];
  const publishing = boundary(() => events.push('ui'), {changesToolRoster: false});
  const following = call(() => events.push('next'));
  assert.deepEqual(events, []);
  running.resolve();
  await Promise.all([first, publishing, following]);
  assert.deepEqual(events, ['ui', 'next']);
});


test('a continuous turn resolves its next tool set after the last old result and publication', async () => {
  const {boundary, session, call, step, preStep, post} = liveStep({timeoutMs: 1000});
  const order = [];
  const content = ['first', 'last'].map(id => ({type: 'tool-call', name: 'benchforge_pipeline_run', id}));
  session.seq = 6;
  session.eventAt = seq => seq === 3 ? {type: 'assistant/message', data: {message: {content}}} : undefined;
  let registration = {};
  const released = boundary(() => {registration = {}; order.push('publish');}, {sessionOnly: true});
  for (const block of content) {
    await call(() => order.push('body ' + block.id));
    const result = await post({callId: block.id, name: block.name}, () => {
      order.push('result ' + block.id);
      return {kind: 'accept'};
    });
    assert.equal(result.kind, 'accept');
  }
  step('end');
  // Native DSH resolves registrations BEFORE invoking agent/pre-step.
  const resolved = registration;
  await preStep(() => ({kind:'enter'}));
  await released;
  assert.equal(registration, resolved);
  assert.deepEqual(order, ['body first', 'result first', 'body last', 'result last', 'publish']);
});

test('rollback releases the last completed tool without losing the result', async () => {
  const {boundary, session, post} = liveStep({timeoutMs: 1000});
  const block = {type: 'tool-call', id: 'op', name: 'bash'};
  session.seq = 5;
  session.eventAt = seq => seq === 3 ? {type: 'assistant/message', data: {message: {content: [block]}}} : undefined;
  const released = assert.rejects(boundary(() => {throw Error('rollback');}), /rollback/);
  const decision = {kind: 'accept'};
  assert.equal(await post({callId: 'op', name: 'bash'}, () => decision),decision);
  await released;
});

test('only session operations may switch during an isolated native inbox wait', async () => {
  const {boundary, session} = liveStep({timeoutMs:0});
  const content = [{type:'tool-call',name:'wait_agent',id:'w'}];
  const events = [
    {type:'assistant/message',data:{message:{content}}},
    {type:'tool/call',data:{name:'wait_agent',callId:'w'}},
  ];
  session.seq = 5;
  session.eventAt = i => events[i - 3];
  await assert.rejects(boundary(assert.fail), /deferred/);
  assert.equal(await boundary(() => 'ok', {sessionOnly:true}), 'ok');
  content.push({type:'tool-call',name:'benchforge_pipeline_run',id:'run'});
  await assert.rejects(boundary(assert.fail, {sessionOnly:true}), /deferred/);
  content.pop();
  events[1].data.callId = 'mismatch';
  await assert.rejects(boundary(assert.fail, {sessionOnly:true}), /deferred/);
});

test('an idle interrupted turn cannot indefinitely defer new work', async () => {
  const {boundary, agent} = liveStep({timeoutMs: 0});
  agent.status = 'idle';
  agent.runMaintenance = task => task();
  assert.equal(await boundary(() => 'adopt', {sessionOnly: true}), 'adopt');
  agent.status = 'running';
  await assert.rejects(boundary(assert.fail, {sessionOnly: true}), /deferred/);
});

test('a turn that already resolved its tool set completes the step before publication', async () => {
  const {boundary, state, preStep, step} = liveStep({timeoutMs: 1000});
  const order = [];
  const release = boundary(() => order.push('publish'), {sessionOnly: true});
  state.openTurnStartSeq = 3;
  await preStep(() => ({kind: 'enter'}));
  order.push('start');
  step('start');
  step('end');
  await release;
  assert.deepEqual(order, ['start', 'publish']);
});

test('a single registered harness shell job survives a session operations release', async () => {
  const {boundary, session} = liveStep({timeoutMs: 0});
  const content = [{type: 'tool-call', name: 'bash', id: 'b'}];
  const job = {kind: 'bash', toolCall: {callId: 'b', rootCallId: 'b'}};
  const events = [
    {type: 'assistant/message', data: {message: {content}}},
    {type: 'tool/call', data: {name: 'bash', callId: 'b'}},
    {type: 'job/registered', data: job},
    {type: 'agent/inbox/spliced'},
  ];
  session.seq = 7;
  session.eventAt = index => events[index - 3];
  const release = () => boundary(() => 'ok', {sessionOnly: true});
  assert.equal(await release(), 'ok');
  await assert.rejects(boundary(assert.fail), /deferred/);
  job.toolCall.callId = 'wrong';
  await assert.rejects(release(), /deferred/);
  job.toolCall.callId = 'b';
  content.push({type: 'tool-call', name: 'benchforge_pipeline_run', id: 'other'});
  await assert.rejects(release(), /deferred/);
});

test('observer publication drains pre-step hooks without waiting for an unrelated model stream', async () => {
  const {boundary, preStep} = liveStep({timeoutMs: 1000});
  const running = Promise.withResolvers();
  const events = [];
  const first = preStep(() => running.promise);
  const publishing = boundary(() => events.push('publish'), {changesToolRoster: false});
  const following = preStep(() => {
    events.push('next');
    return {kind: 'enter'};
  });
  assert.deepEqual(events, []);
  running.resolve({kind: 'enter'});
  await Promise.all([first, publishing, following]);
  assert.deepEqual(events, ['publish', 'next']);
});

test('rolling updates wait for the original dispatches even if later collectors overlap or reuse a PID', async () => {
  const snapshots = [
    ['101:12','202:8'], ['202:8','305:40'], ['101:95','305:40'], ['305:40'], ['305:40','987:60'], ['987:60'],
  ];
  const boundary = createReleaseBoundary({
    get: () => ({list: () => []}), on() {}, effect() {},
  }, {backendSnapshot: async () => new Set(snapshots.shift())});
  await boundary(() => assert.equal(snapshots.length,3));
  await boundary(() => assert.equal(snapshots.length,0));
});

test('host dependencies never expose a partial tool set to a newly woken driver', async () => {
  for (const changes of [['benchforge-session-operations'], ['benchforge-capture'],
    ['benchforge-session-operations', 'benchforge-capture']]) {
    const {boundary, agent} = liveStep({timeoutMs: 1000});
    const entered = Promise.withResolvers();
    const restore = Promise.withResolvers();
    let held, registration = 'old';
    agent.status = 'idle';
    agent.runMaintenance = task => (held = task());
    const update = boundary(async () => {
      registration = undefined;
      entered.resolve();
      await restore.promise;
      registration = 'new';
    }, releaseOptions(changes));
    await entered.promise;
    assert.ok(held);
    const admitted = held.then(() => registration);
    restore.resolve();
    await update;
    assert.equal(await admitted, 'new');
  }
  assert.equal(releaseOptions(['benchforge-workbench-ui']).changesToolRoster, false);
});

test('a running driver between steps still owns admission, and rollback releases idle inboxes', async () => {
  const {boundary, agent, step} = liveStep({timeoutMs: 0});
  agent.status = 'running';
  step('end');
  await assert.rejects(boundary(assert.fail), /deferred/);
  agent.status = 'idle';
  let released = false;
  agent.runMaintenance = async task => { await task(); released = true; };
  await assert.rejects(boundary(() => { throw Error('reconcile'); }), /reconcile/);
  assert.equal(released, true);
});

test('access adoption waits for journal commit and never restores the retired resident executor', async () => {
  const {boundary, agent, session, post} = liveStep({timeoutMs: 2000});
  const order = [];
  agent.status = 'running';
  const block = {type:'tool-call', id:'op', name:'bash'};
  session.seq = 5;
  session.eventAt = seq => seq === 3 ? {type:'assistant/message', data:{message:{content:[block]}}} : undefined;
  const previous = {
    describe: tools => tools,
    async execute() {
      await post({callId:block.id, name:block.name}, () => ({kind:'accept'}));
      order.push('commit');
      return 'original-result';
    },
  };
  const lease = {executor:previous};
  residentInvocations.set(agent, lease);
  const replacement = {execute:() => 'next-result'};
  const publishing = boundary(() => {
    order.push('publish');
    lease.executor = replacement;
  }, releaseOptions(['benchforge-access']));
  assert.deepEqual(lease.executor.describe(['bash']), ['bash']);
  assert.equal(await lease.executor.execute(), 'original-result');
  order.push('next step');
  await publishing;
  assert.deepEqual(order, ['commit', 'publish', 'next step']);
  assert.equal(lease.executor, replacement);
});

test('an already started resident batch drains normally and a timed-out release removes its barrier', async () => {
  const {boundary, agent, post} = liveStep({timeoutMs: 0});
  agent.status = 'running';
  const original = {execute: async () => post({callId:'active', name:'bash'}, () => 'recorded')};
  const lease = {executor:original};
  residentInvocations.set(agent, lease);
  const active = original.execute();
  await assert.rejects(boundary(assert.fail, releaseOptions(['benchforge-access'])), /deferred/);
  assert.equal(await active, 'recorded');
  assert.equal(lease.executor, original);
  assert.equal(await lease.executor.execute(), 'recorded');
});

test('session-only update leaves a native approval pending and preserves its read-only siblings', async () => {
  const {boundary, session} = liveStep({timeoutMs: 0});
  const content = [{type: 'tool-call', name: 'bash', id: 'b'}, {type: 'tool-call', name: 'glob', id: 'g'}];
  const asked = {id: 'a', callId: 'b', toolName: 'bash'};
  const events = [
    {type: 'assistant/message', data: {message: {content}}},
    {type: 'tool/call', data: {name: 'bash', callId: 'b'}},
    {type: 'approval/asked', data: asked},
  ];
  session.seq = 6;
  session.eventAt = index => events[index - 3];
  const release = () => boundary(() => 'ok', {sessionOnly: true});
  assert.equal(await release(), 'ok');
  await assert.rejects(boundary(assert.fail), /deferred/);
  const updates = ['benchforge-session-operations','benchforge-tools','spatial-learning-tools','benchforge-invocation'];
  assert.equal(await boundary(() => 'ok',releaseOptions(updates)), 'ok');
  await assert.rejects(boundary(assert.fail, releaseOptions([...updates,'benchforge-access'])), /deferred/);
  await assert.rejects(boundary(assert.fail, releaseOptions([...updates,'unknown'])), /deferred/);
  asked.callId = 'other';
  await assert.rejects(release(), /deferred/);
  asked.callId = 'b';
  for (const name of ['benchforge_pipeline_run', 'write', 'bash']) {
    content[1].name = name;
    await assert.rejects(release(), /deferred/);
  }
  content[1].name = 'read';
  assert.equal(await release(), 'ok');
  events.push({type: 'approval/decided', data: {id: 'a', outcome: 'rejected'}});
  session.seq++;
  await assert.rejects(release(), /deferred/);
});
