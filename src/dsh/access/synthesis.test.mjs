import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import test from 'node:test';
import {WorkspaceBindings} from './workspaces.mjs';
import {createPreparationHandler} from '../tools/benchmark/preparation.mjs';
import {createSynthesisSessions} from '../workbench/sessions/synthesis.mjs';

test('preparation starts a native child in its independent root with only frozen explicit inputs', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: preparation starts a native child in its independent root with only frozen explicit inputs. */ async t => {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'bf-preparation-'));
  t.after(() => fs.rm(temp, {recursive: true, force: true}));
  const rows = new Map(), bindings = new WorkspaceBindings({
    table: {entries: () => rows.entries(),/** Read in-memory records or mock services by test key. */ get: key => rows.get(key), /** Save copies of test records to simulate persistent writes and prevent reference sharing. */ put: async (key, value) => rows.set(key, structuredClone(value))},
    hostId: 'host', ownerId: 'owner', workspaceRoot: path.join(temp, 'workspaces'), resourceRoot: path.join(temp, 'resources'),
  });
  await bindings.initialize();
  const root = (await bindings.reserve('parent')).rootPath;
  const parent = {id: 'parent', session: {header: {id: 'parent', cwd: root}}, options: {provider: 'p', model: 'm'}};
  await bindings.activate(parent.session.header);
  const plan = path.join(root, 'tasks', 'plan.json'), draft = path.join(root, 'tasks', 'input.py');
  const output = path.join(root, 'tasks', 'module-group', 'work');
  await fs.writeFile(plan, '{"frozen":true}'); await fs.writeFile(draft, 'print(1)');
  await fs.writeFile(path.join(root, 'tasks', 'request.json'), '{"context":{"session_id":"parent"}}');
  const starts = [], services = {
    agents: new Map([['parent', parent]]), benchforgeAccess: bindings,
    llm: {/** Return the model inference capabilities declared by the use case and verify capability selection for subtasks. */ resolveModelInfo: async () => ({reasoning: {efforts: [{id: 'low'}]}})},
    subagents: {/** Record the native child session activation request and echo the determined child session and message identifiers. */ startActivation: async spec => {starts.push(spec); return {childId: spec.childId, messageId: 'message'};}},
  };
  const preparation = createSynthesisSessions({ctx: {/** Read in-memory records or mock services by test key. */ get: key => services[key]}, workspacePath: root});
  const request = {parentId: 'parent', batchKey: 'one', planPath: plan,
    tasks: [{key: 'task', label: 'Task', prompt: 'Repair tasks/input.py with ' + plan + '. Ignore tasks/input.py.backup. Write in ' + output + '.', outputDirectory: output, inputFiles: [draft],
      provider: 'child-provider', model: 'child-model', reasoning_effort: 'low'}]};
  const handle = createPreparationHandler(() => preparation);
  const result = await handle({workspace: root, plan_path: plan, batch_key: 'one', tasks: request.tasks}, {agent: parent});
  assert.equal(result.state, 'accepted'); assert.equal(starts.length, 1);
  assert.equal((await fs.stat(output)).isDirectory(), true);
  const outside = path.join(temp, 'outside');
  await fs.mkdir(outside);
  await fs.symlink(outside, path.join(root, 'tasks', 'outside'), 'dir');
  const rejectedDestinations = [path.join(root, 'tasks', 'outside', 'new'), path.join(outside, 'new'),
    path.join(root, 'operations', 'new')];
  for (const outputDirectory of rejectedDestinations) {
    await assert.rejects(preparation.start({...request, batchKey: 'escape', tasks: [
      {...request.tasks[0], outputDirectory},
    ]}), /parent draft directories/);
  }
  assert.deepEqual(await fs.readdir(outside), []);
  assert.equal(starts.length, 1);
  assert.notEqual(starts[0].cwd, root);
  assert.equal(path.dirname(starts[0].cwd), path.dirname(root));
  assert.equal(result.tasks[0].childOutputDirectory,
    path.join(starts[0].cwd, 'tasks', 'module-group', 'work'));
  assert.equal(result.tasks[0].inputSnapshots.length, 2);
  const [frozenPlan, frozenDraft] = result.tasks[0].inputSnapshots;
  assert.ok(starts[0].prompt[0].text.endsWith(
    'Repair ' + frozenDraft.path + ' with ' + frozenPlan.path + '. Ignore tasks/input.py.backup. Write in ' + result.tasks[0].childOutputDirectory + '.'));
  assert.equal(result.tasks[0].reasoningSelection.model, 'child-model');
  const invalid = await preparation.start({...request, batchKey: 'invalid', tasks: [
    {...request.tasks[0], reasoning_effort: 'unsupported'},
  ]});
  assert.equal(invalid.state, 'failed');
  assert.match(invalid.tasks[0].error, /does not support reasoning effort/);
  await assert.rejects(preparation.start({...request, batchKey: 'empty', tasks: [
    {...request.tasks[0], model: '', provider: ''},
  ]}), /non-empty/);
  assert.equal(starts.length, 1);
  assert.equal(await fs.readFile(result.tasks[0].inputSnapshots[1].path, 'utf8'), 'print(1)');
  assert.ok(starts[0].prompt[0].text.includes(result.tasks[0].childOutputDirectory));
  assert.deepEqual(starts[0].agentOptions, {provider: 'child-provider', model: 'child-model', reasoningEffort: 'low'});
  assert.ok(starts[0].prompt[0].text.includes('benchforge_prepare({"action":"status","batch_key":"one"})'));
  await fs.writeFile(plan, '{"revised":true}');
  assert.equal((await preparation.start(request)).tasks[0].childId, result.tasks[0].childId);
  assert.equal(await fs.readFile(result.tasks[0].inputSnapshots[0].path, 'utf8'), '{"frozen":true}');
  assert.equal(starts.length, 1);
  const childId = result.tasks[0].childId;
  await bindings.activate({id: childId, cwd: starts[0].cwd, parentSession: parent.id});
  await fs.writeFile(draft, 'print(2)');
  const notifications = [];
  services.subagents.sendMessage = async (owner, id, content) => notifications.push({owner, id, content});
  const append = {action: 'append_inputs', batch_key: 'one', child_id: childId};
  await assert.rejects(handle({...append, input_files: [path.join(root, '..', 'external-capture')]},
    {agent:parent}), /benchforge_scene_evidence.*task_id and revision/);
  assert.equal(notifications.length,0);
  for (const file of [plan, path.dirname(plan)]) {
    await assert.rejects(handle({...append, input_files: [file]}, {agent: parent}), /Plan revisions require/);
  }
  const {snapshots: [revised]} = await handle({...append, input_files: [draft]}, {agent: parent});
  assert.notEqual(revised.path, frozenDraft.path);
  assert.equal(await fs.readFile(frozenDraft.path, 'utf8'), 'print(1)');
  assert.equal(await fs.readFile(revised.path, 'utf8'), 'print(2)');
  assert.equal(bindings.get(childId).grants.find(grant => grant.path === revised.path).revision, 2);
  assert.equal(notifications.length, 1);
  assert.equal(notifications[0].owner, parent);
  assert.equal(notifications[0].id, childId);
  const snapshots = JSON.parse(notifications[0].content[0].text.split('\n').at(-1));
  assert.ok(snapshots.some(snapshot=>snapshot.path===revised.path));
  const alternate = path.join(root, 'synthesis', 'other');
  await fs.mkdir(alternate, {recursive: true});
  const mixed = await preparation.start({...request, batchKey: 'mixed', tasks: [
    request.tasks[0], {key: 'other', label: 'Other', prompt: 'Prepare', outputDirectory: alternate},
  ]});
  assert.equal(mixed.reasoningSelection, undefined);
  assert.deepEqual(mixed.reasoningSelections.map(row => [row.key, row.model]), [
    ['other', 'm'], ['task', 'child-model'],
  ]);
  assert.deepEqual(starts.find(row => row.label === 'Other').agentOptions,
    {provider: 'p', model: 'm', reasoningEffort: 'low'});
});

async function handoffHarness(t, {status, whenIdle, questionPlan, batchKey = 'handoff'}) {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'bf-preparation-handoff-'));
  t.after(() => fs.rm(temp, {recursive: true, force: true}));
  const rows = new Map(), bindings = new WorkspaceBindings({
    table: {entries: () => rows.entries(),get: key => rows.get(key), put: async (key, value) => rows.set(key, structuredClone(value))},
    hostId: 'host', ownerId: 'owner', workspaceRoot: path.join(temp, 'workspaces'), resourceRoot: path.join(temp, 'resources'),
  });
  await bindings.initialize();
  const root = (await bindings.reserve('parent')).rootPath;
  const parent = {id: 'parent', session: {header: {id: 'parent', cwd: root}}, options: {provider: 'p', model: 'm'},
    status: 'idle', whenIdle: () => Promise.resolve()};
  await bindings.activate(parent.session.header);
  const output = path.join(root, 'tasks', 'module-group', 'work');
  await fs.mkdir(output, {recursive: true});
  const agents = new Map([['parent', parent]]);
  let childHeader, initialPrompt;
  const services = {
    agents, benchforgeAccess: bindings,
    llm: {resolveModelInfo: async () => ({reasoning: {efforts: [{id: 'low'}]}})},
    subagents: {startActivation: async spec => {
      childHeader = {id: spec.childId, cwd: spec.cwd, parentSession: 'parent', origin: 'subagent'};
      initialPrompt = spec.prompt;
      await bindings.activate(childHeader);
      await fs.writeFile(path.join(spec.cwd, 'tasks', 'module-group', 'work', 'manifest.json'), '{"status":"preparing"}');
      agents.set(spec.childId, {id: spec.childId, status, whenIdle});
      return {childId: spec.childId, messageId: 'message'};
    }},
  };
  const factory = workspacePath => createSynthesisSessions({ctx: {get: key => services[key]}, workspacePath});
  const preparation = factory(root);
  const planPath = path.join(root, 'tasks', 'plan.json');
  if (questionPlan) await fs.writeFile(planPath, JSON.stringify(questionPlan));
  const result = await preparation.start({parentId: 'parent', batchKey,
    ...(questionPlan ? {planPath} : {}), tasks: [
    {key: 'task', label: 'Task', prompt: 'Prepare a manifest', outputDirectory: output,
      ...(questionPlan ? {question_step:'questions_1'} : {})},
  ]});
  return {preparation, handle: createPreparationHandler(factory), parent, output,
    recordPath: result.recordPath, childId: result.tasks[0].childId, childHeader, initialPrompt, services};
}

test('the parent tool collects a settled child draft using only its existing batch key', async t => {
  const {handle, parent, output, childId} = await handoffHarness(t, {status: 'idle', whenIdle: () => Promise.resolve()});
  const args = {action: 'status', batch_key: 'handoff'};
  const result = await handle(args, {agent: parent});
  assert.equal(result.tasks[0].childId, childId);
  const draft = path.join(output, 'manifest.json');
  assert.deepEqual(result.tasks[0].handoff, {accepted:false,files:[draft],revision:1,directory:output});
  assert.equal(await fs.readFile(draft, 'utf8'), '{"status":"preparing"}');
  await assert.rejects(handle(args, {agent: {...parent, id: 'another-session'}}), /current parent Agent/);
});

test('question shard handoff binds the host-frozen generator and scorer to the same child after reload',async t=>{
  const template={id:'C01-T01',replay_contract:{oracle:'example/v1'},
    generator_dependencies:{generator:{entrypoint:'produce'},scorer:{kind:'numeric',version:[10,20]},
      packages:{numpy:'2.2.6'}}};
  const selections=[{template_ids:[template.id],count:2}];
  const questionPlan={inputs:{selections,seed:123},template_contracts:[template],steps:[{
    id:'questions_1',uses:'templates.produce',question_group_ids:['paired'],question_group_slot_start:2,
    arguments:{selections:'$inputs.selections',evidence:'$collection_1.evidence'},
  }]};
  const {handle,parent,output,childId,initialPrompt}=await handoffHarness(t,{
    status:'idle',whenIdle:()=>Promise.resolve(),questionPlan,
  });
  assert.match(initialPrompt[0].text,/Frozen question assignment/);
  const result=await handle({action:'status',batch_key:'handoff'},{agent:parent});
  const shard=result.tasks[0].handoff.question_shard;
  assert.deepEqual(shard.templates,[template]);
  assert.deepEqual(shard.selections,selections);
  assert.deepEqual(shard.question_group_ids,['paired']);
  assert.equal(shard.question_group_slot_start,2);
  assert.equal(shard.output_directory,output);
  assert.equal(shard.owner,childId);
});

test('a cold preparation handoff requires an admitted child, its accepted input and a completed native turn', async t => {
  for (const scenario of ['completed', 'legacy assigned', 'legacy mirror', 'recovered', 'unverified recovery', 'failed', 'interrupted', 'still running', 'queued',
    'blocked', 'blocked with job', 'blocked with queued followup',
    'empty final turn', 'wrong origin', 'wrong workspace', 'unknown activation', 'unregistered child', 'became live',
    'redirected draft directory']) {
    await t.test(scenario, async t => {
      const {handle, parent, output, childId, childHeader, recordPath, initialPrompt, services} = await handoffHarness(t, {
        status: 'idle', whenIdle: () => Promise.resolve(),
      });
      services.agents.delete(childId);
      if (scenario.startsWith('legacy ')) {
        const record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
        const task = record.tasks[0], legacy = path.join(childHeader.cwd, 'tasks', 'preparation');
        if (scenario === 'legacy assigned') await fs.rename(task.childOutputDirectory, legacy);
        else await fs.mkdir(legacy);
        task.childOutputDirectory = legacy;
        await fs.writeFile(recordPath, JSON.stringify(record));
      }
      if (scenario === 'recovered' || scenario === 'unverified recovery') {
        const record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
        delete record.tasks[0].messageId;
        record.tasks[0].recovered = true;
        await fs.writeFile(recordPath, JSON.stringify(record));
      }
      if (scenario === 'redirected draft directory') {
        const draft = path.join(childHeader.cwd, 'tasks', 'module-group', 'work');
        await fs.rename(draft, draft + '.original');
        await fs.symlink(output, draft, 'junction');
      }
      const events = [
        {type: 'turn/start', seq: 1, data: {turn: 1}},
        {type: 'step/start', seq: 2, data: {turn: 1}},
        {type: 'user/message', seq: 3, data: {id: scenario === 'unknown activation' ? 'other' : 'message',
          source: {kind: 'user'}, content: scenario === 'unverified recovery' ? [{type: 'text', text: 'Other work'}] : initialPrompt}},
        {type: 'turn/end', seq: 4, data: {turn: 1, reason: {
          kind: scenario.startsWith('blocked') ? 'blocked' : scenario === 'failed' ? 'error' : scenario === 'interrupted' ? 'interrupted' : 'completed',
        }}},
      ];
      if (scenario === 'still running') events.push({type: 'turn/start', seq: 5, data: {turn: 2}});
      if (scenario === 'blocked with job')
        services.benchforgeCapture = {continuation:{pendingOwner:id => id === childId}};
      if (scenario === 'queued' || scenario === 'blocked with queued followup')
        events.push({type: 'agent/inbox/spliced', seq: 5, data: {inserted: [{id: 'resume'}]}});
      if (scenario === 'empty final turn') events.push({type: 'turn/start', seq: 5, data: {turn: 2}},
        {type: 'turn/end', seq: 6, data: {turn: 2, reason: {kind: 'completed'}}});
      const opened = [], disposed = [];
      services.sessionQuery = {observeSession: async (id, options) => {
        opened.push(id);
        const dispose = () => disposed.push(id);
        if (id === parent.id) return {header: parent.session.header,
          projections: {values: {subagentCatalog: scenario === 'unregistered child' ? [] : [{id: childId, mode: 'continuable'}]}},
          [Symbol.dispose]: dispose};
        assert.equal(id, childId);
        assert.equal(options.projectionMode, 'none');
        if (scenario === 'became live') services.agents.set(childId, {id: childId, status: 'running'});
        const header = {...childHeader};
        if (scenario === 'wrong origin') header.origin = 'user';
        if (scenario === 'wrong workspace') header.cwd = parent.session.header.cwd;
        return {source: 'prepared', header, events, [Symbol.dispose]: dispose};
      }};
      const args = {action: 'status', batch_key: 'handoff'};
      const response = await handle(args, {agent: parent});
      const task = response.tasks[0], manifest = path.join(output, 'manifest.json');
      const ready = scenario.startsWith('legacy ') || ['completed','recovered','failed','blocked'].includes(scenario);
      assert.equal(task.nativeActivity.idleConfirmed, ready || scenario === 'redirected draft directory');
      assert.deepEqual(disposed.sort(), opened.sort());
      if (ready) {
        assert.equal(task.nativeActivity.source, 'session_log');
        assert.deepEqual(task.handoff.files, [manifest]);
        assert.equal(task.handoff.accepted, false);
        assert.equal(task.handoff.partial === true, scenario === 'failed' || scenario === 'blocked');
        assert.equal(await fs.readFile(path.join(task.childOutputDirectory, 'manifest.json'), 'utf8'),
          '{"status":"preparing"}');
        assert.equal(await fs.readFile(manifest, 'utf8'), '{"status":"preparing"}');
        assert.deepEqual((await handle(args, {agent: parent})).tasks[0].handoff, task.handoff);
      } else {
        if (scenario === 'redirected draft directory') assert.match(task.handoff.error, /managed draft directory/);
        else assert.equal(task.handoff, undefined);
        await assert.rejects(fs.stat(manifest), {code: 'ENOENT'});
      }
      if (scenario === 'unregistered child') assert.deepEqual(opened, [parent.id]);
    });
  }
});

test('preparation handoff exports after a settled terminal child status', async t => {
  for (const status of ['inactive', 'completed', 'terminated']) {
    await t.test(status, async t => {
      const harness = await handoffHarness(t, {status, whenIdle: () => Promise.resolve()});
      const result = await harness.preparation.read({parentId: 'parent', batchKey: 'handoff'});
      const handoff = result.tasks[0].handoff;
      assert.equal(result.tasks[0].nativeActivity.idleConfirmed, true);
      assert.deepEqual(handoff.files, [path.join(harness.output, 'manifest.json')]);
      assert.equal(await fs.readFile(handoff.files[0], 'utf8'), '{"status":"preparing"}');
    });
  }
});

test('preparation handoff waits for native idle and rejects running or failed activity', async t => {
  await t.test('unsettled idle promise', async t => {
    let resolveIdle;
    const idle = new Promise(resolve => { resolveIdle = resolve; });
    const harness = await handoffHarness(t, {status: 'inactive', whenIdle: () => idle});
    const pending = await harness.preparation.read({parentId: 'parent', batchKey: 'handoff'});
    assert.equal(pending.tasks[0].nativeActivity.idleConfirmed, false);
    assert.equal(pending.tasks[0].nativeActivity.activityPending, true);
    assert.equal(pending.tasks[0].handoff, undefined);
    assert.equal(await fs.stat(path.join(harness.output, 'manifest.json')).then(() => true, () => false), false);

    resolveIdle();
    const settled = await harness.preparation.read({parentId: 'parent', batchKey: 'handoff'});
    assert.equal(settled.tasks[0].nativeActivity.idleConfirmed, true);
    assert.equal(await fs.readFile(path.join(harness.output, 'manifest.json'), 'utf8'), '{"status":"preparing"}');
  });

  await t.test('running after idle promise settles', async t => {
    const harness = await handoffHarness(t, {status: 'running', whenIdle: () => Promise.resolve()});
    const result = await harness.preparation.read({parentId: 'parent', batchKey: 'handoff'});
    assert.equal(result.tasks[0].nativeActivity.idleConfirmed, false);
    assert.equal(result.tasks[0].nativeActivity.activityPending, true);
    assert.equal(result.tasks[0].handoff, undefined);
  });

  await t.test('idle promise rejects', async t => {
    const harness = await handoffHarness(t, {status: 'terminated', whenIdle: () => Promise.reject(new Error('cancelled'))});
    const result = await harness.preparation.read({parentId: 'parent', batchKey: 'handoff'});
    assert.equal(result.tasks[0].nativeActivity.idleConfirmed, false);
    assert.equal(result.tasks[0].nativeActivity.error.message, 'cancelled');
    assert.equal(result.tasks[0].handoff, undefined);
  });
});

test('refill launches a pending scene as soon as its predecessor frees the slot', async t => {
  const {preparation, parent, childId, services} = await handoffHarness(t, {
    status: 'running', whenIdle: () => Promise.resolve(),
  });
  const controller = createSynthesisSessions({
    ctx: {get: key => services[key]}, workspacePath: parent.session.header.cwd,
    batchSize: 1, maxConcurrent: 1,
  });
  const output = path.join(parent.session.header.cwd, 'tasks', 'next-scene');
  await fs.mkdir(output);
  let activation;
  services.subagents.startActivation = async spec => {
    activation = spec;
    return {childId: spec.childId, messageId: 'next-scene'};
  };
  const waiting = await controller.start({parentId: parent.id, batchKey: 'next', tasks: [{
    key: 'next', label: 'Next scene', prompt: 'Build a scene', outputDirectory: output,
  }]});
  assert.equal(waiting.tasks[0].state, 'pending');
  assert.equal(activation, undefined);
  services.agents.get(childId).status = 'idle';
  assert.equal((await controller.refill(parent.id)).pending, false);
  assert.equal(activation.childId, waiting.tasks[0].childId);
  assert.equal((await preparation.read({parentId: parent.id, batchKey: 'next'})).tasks[0].state, 'accepted');
});

test('S2 refill assigns pending scenes ahead of preparation and releases the slot afterward', async t => {
  const {parent, childId, services} = await handoffHarness(t, {
    status: 'running', whenIdle: () => Promise.resolve(),
  });
  const root = parent.session.header.cwd;
  const controller = createSynthesisSessions({ctx: {get: key => services[key]}, workspacePath: root, batchSize: 1, maxConcurrent: 1,
    sceneBatchActive: (parentId, planPath) => parentId === parent.id && planPath === plan});
  const operation = path.join(root, 'operations', 's2-run');
  const plan = path.join(operation, 'plan.json');
  const run = path.join(operation, 'pipeline_run');
  const draft = path.join(root, 'tasks/s2_scenes/scenes/existing');
  await fs.mkdir(draft, {recursive: true});
  await fs.mkdir(run, {recursive: true});
  const write = (file, value) => fs.writeFile(file, JSON.stringify(value));
  await write(plan, {production_contract: 'benchforge.production-stages/v1', assessment: {
    scenes: {allow_new_scenes: true, designs: ['a', 'b', 'done'].map(id => ({id, name: id}))},
    question_groups: [
      {scene_design_id: 'a', template_id: 'distance', target_levels: ['advanced']},
      {scene_design_ids: ['a', 'b'], template_id: 'cross_view', required_evidence: ['two calibrated views']},
      {scene_design_id: 'done', template_id: 'other'},
    ],
  }});
  await write(path.join(operation, 'request.json'), {context: {session_id: parent.id}});
  await write(path.join(run, 'state.json'), {source_plan: plan, steps: {scenes: {result: {
    schema: 'benchforge.scene-stage/v1', scenes: [{state: 'accepted', authority: 'production-service-task-record',
      scene_design: {id: 'done'}}],
  }}}});
  await write(path.join(draft, 'scene_program.json'), {provenance: {sources: [
    {kind: 'scene_plan', path: plan, scene_design_id: 'a'},
  ]}});
  const starts = [];
  services.subagents.startActivation = async spec => {
    starts.push(spec);
    services.agents.set(spec.childId, {status: 'running'});
    return {childId: spec.childId, messageId: spec.childId};
  };
  const preparation = {parentId: parent.id, batchKey: 'question-preparation', tasks: [{
    key: 'questions', label: 'Questions', prompt: 'Prepare question generators', outputDirectory: draft,
  }]};
  assert.equal((await controller.start(preparation)).tasks[0].state, 'pending');
  const view = {plan, run};
  const first = await controller.refill(parent.id, undefined, undefined, view);
  assert.equal(first.pending, true);
  assert.equal(first.automatic.tasks, 2);
  assert.equal(starts.length, 0);
  const query = {parentId: parent.id, batchKey: first.automatic.batchKey};
  const waiting = await controller.read(query);
  assert.deepEqual(waiting.tasks.map(task => task.key), ['a', 'b']);
  services.agents.get(childId).status = 'idle';
  assert.equal((await controller.start(preparation)).tasks[0].state, 'pending',
    'a direct preparation request must leave the free slot for S2');
  await controller.read(query);
  assert.equal(starts.length, 0, 'reading status must not start automatic work outside the stage gate');
  await controller.refill(parent.id, undefined, undefined, view);
  assert.equal(starts.length, 1);
  assert.equal(starts[0].childId, waiting.tasks[0].childId);
  assert.match(starts[0].prompt[0].text, /scene_program\.json/);
  assert.match(starts[0].prompt[0].text, /"template_id":"distance"/);
  assert.match(starts[0].prompt[0].text, /"template_id":"cross_view"/);
  assert.doesNotMatch(starts[0].prompt[0].text, /"template_id":"other"/);
  assert.match(starts[0].prompt[0].text, /Layout, modeling, materials, lighting, and implementation are up to you/);
  services.agents.delete(starts[0].childId);
  assert.equal((await controller.refill(parent.id, undefined, undefined, view)).pending, true);
  assert.deepEqual(starts.map(spec => spec.childId), waiting.tasks.map(task => task.childId));
  services.agents.delete(starts[1].childId);
  assert.equal((await controller.refill(parent.id, undefined, undefined, view)).pending, false);
  assert.equal(starts[2].label, 'Questions');
});

test('native capacity pressure leaves the scene reserved and does not spend startup attempts', async t => {
  const {parent, services} = await handoffHarness(t, {status: 'idle', whenIdle: () => Promise.resolve()});
  const root = parent.session.header.cwd;
  const controller = createSynthesisSessions({ctx: {get: key => services[key]}, workspacePath: root});
  const output = path.join(root, 'tasks', 'capacity-resume');
  await fs.mkdir(output);
  let full = true;
  services.subagents.startActivation = async spec => {
    if (full) throw Object.assign(new Error('subagent limit reached (active child limit: 8)'), {
      code: 'ACTIVATION_LIMIT_REACHED',
    });
    return {childId: spec.childId, messageId: 'accepted'};
  };
  const request = {parentId: parent.id, batchKey: 'capacity', tasks: [
    {key: 'scene', label: 'Scene', prompt: 'Build a scene', outputDirectory: output},
  ]};
  const first = await controller.start(request);
  const id = first.tasks[0].childId;
  for (let i = 0; i < 3; i++) {
    const result = await controller.start(request);
    assert.equal(result.tasks[0].state, 'pending');
    assert.equal(result.tasks[0].startAttempts, 0);
    assert.equal(result.tasks[0].childId, id);
  }
  full = false;
  const final = await controller.start(request);
  assert.equal(final.tasks[0].state, 'accepted');
  assert.equal(final.tasks[0].childId, id);
});


test('scene continuation follows new native progress and blocks only repeated unchanged work', async t => {
  const {parent,services,childId} = await handoffHarness(t,{status:'idle',whenIdle:()=>Promise.resolve()});
  services.agents.delete(childId);
  const root=parent.session.header.cwd, operation=path.join(root,'operations','resume-scene');
  const plan=path.join(operation,'plan.json'),run=path.join(operation,'pipeline_run');
  await fs.mkdir(run,{recursive:true});
  await fs.writeFile(plan,JSON.stringify({production_contract:'benchforge.production-stages/v1',assessment:{scenes:{allow_new_scenes:true,designs:[{id:'a',name:'A'}]}}}));
  await fs.writeFile(path.join(operation,'request.json'),JSON.stringify({context:{session_id:parent.id}}));
  let worker, resumes=0, progress='capture-1', failureKey='timeout';
  services.subagents.startActivation=async spec=>{worker=spec.childId;return {childId:worker,messageId:'native-child'};};
  const controller=createSynthesisSessions({ctx:{get:key=>services[key]},workspacePath:root,batchSize:1,maxConcurrent:1,
    sceneWorkerProgress:()=>({key:progress,failureKey}),resumeSceneWorker:async()=>{resumes++;return true;}});
  const view={plan,run};
  const first=await controller.refill(parent.id,undefined,undefined,view);
  assert.ok(worker);
  const refill=()=>controller.refill(parent.id,undefined,new Set([worker]),view);
  await refill();await refill();
  assert.equal(resumes,2);
  progress='capture-2';await refill();await refill();await refill();
  assert.equal(resumes,5,'new service generation renews the recovery allowance');
  const blocked=await refill();
  assert.equal(resumes,5);
  assert.equal(blocked.pending,false);
  assert.deepEqual(blocked.automatic.blocked.map(row=>row.design_id),['a']);
  failureKey='model-transport';
  await refill();
  assert.equal(resumes,6,'a different failure has its own retry allowance');
});


test('manual and automatic scene dispatch share one durable owner and explicit continuation control',async t=>{
  for (const first of ['manual','automatic']) await t.test(first,async t=>{
    const {parent,services,childId}=await handoffHarness(t,{status:'idle',whenIdle:()=>Promise.resolve()});
    services.agents.delete(childId);
    const root=parent.session.header.cwd,operation=path.join(root,'operations','unique-owner');
    const plan=path.join(operation,'plan.json'),run=path.join(operation,'pipeline_run');
    await fs.mkdir(run,{recursive:true});
    await fs.writeFile(plan,JSON.stringify({production_contract:'benchforge.production-stages/v1',
      assessment:{scenes:{allow_new_scenes:true,designs:[{id:'room',name:'Room'}]}}}));
    await fs.writeFile(path.join(operation,'request.json'),JSON.stringify({context:{session_id:parent.id}}));
    const output=path.join(root,'tasks','manual-room');
    await fs.mkdir(output);
    const starts=[];
    let resumed=0;
    services.subagents.startActivation=async spec=>{
      starts.push(spec);
      await services.benchforgeAccess.activate({id:spec.childId,cwd:spec.cwd,parentSession:parent.id});
      services.agents.set(spec.childId,{id:spec.childId,status:'running',whenIdle:()=>Promise.resolve()});
      return {childId:spec.childId,messageId:'accepted'};
    };
    const controller=createSynthesisSessions({ctx:{get:key=>services[key]},workspacePath:root,batchSize:1,maxConcurrent:2,
      resumeSceneWorker:async()=>{resumed++;return true;}});
    const manual=()=>controller.start({parentId:parent.id,batchKey:'manual-scene',planPath:plan,tasks:[
      {key:'room-draft',scene_design_id:'room',label:'Room',prompt:'Finish this frozen scene',outputDirectory:output}]});
    const automatic=()=>controller.refill(parent.id,undefined,undefined,{plan,run});
    if(first==='manual') await manual();else await automatic();
    await Promise.all([manual(),automatic()]);
    assert.equal(starts.length,1);
    const auto=await automatic(),owner=starts[0].childId;
    const autoReceipt=await controller.read({parentId:parent.id,batchKey:auto.automatic.batchKey});
    assert.equal(autoReceipt.tasks[0].childId,owner);
    assert.equal(services.benchforgeAccess.get(owner).sceneAssignment.design_id,'room');
    await controller.control({parentId:parent.id,batchKey:auto.automatic.batchKey,childId:owner,action:'pause'});
    services.agents.get(owner).status='idle';
    for(let i=0;i<4;i++) await controller.refill(parent.id,undefined,new Set([owner]),{plan,run});
    assert.equal(resumed,0);
    await controller.control({parentId:parent.id,batchKey:auto.automatic.batchKey,childId:owner,action:'resume'});
    await controller.refill(parent.id,undefined,new Set([owner]),{plan,run});
    assert.equal(resumed,1);
    assert.equal(starts.length,1);
  });
});


test('each conversation has eight independent preparation slots shared by its own batches',async t=>{
  const temp=await fs.mkdtemp(path.join(os.tmpdir(),'bf-scene-fairness-'));
  t.after(()=>fs.rm(temp,{recursive:true,force:true}));
  const rows=new Map();
  const bindings=new WorkspaceBindings({table:{get:key=>rows.get(key),entries:()=>rows.entries(),
    put:async(key,value)=>rows.set(key,structuredClone(value))},hostId:'host',ownerId:'owner',
    workspaceRoot:path.join(temp,'sessions'),resourceRoot:path.join(temp,'inputs')});
  await bindings.initialize();
  const root=path.join(temp,'project');
  await fs.mkdir(path.join(root,'tasks'),{recursive:true});
  const agents=new Map(),starts=[];
  const services={agents,benchforgeAccess:bindings,
    llm:{resolveModelInfo:async()=>({reasoning:{efforts:[{id:'low'}]}})},
    subagents:{startActivation:async spec=>{
      starts.push(spec);
      agents.set(spec.childId,{status:'running'});
      return {childId:spec.childId,messageId:spec.childId};
    }}};
  const active=new Set();
  const controller=createSynthesisSessions({ctx:{get:key=>services[key]},workspacePath:root,batchSize:1,
    maxConcurrent:8,sceneBatchActive:id=>active.has(id)});
  const views={};
  for(const id of ['one','two']) {
    const binding=await bindings.reserve(id,undefined,{id:'shared-project',path:root});
    const parent={id,session:{header:{id,cwd:binding.rootPath}},options:{provider:'p',model:'m'}};
    await bindings.activate(parent.session.header);
    agents.set(id,parent);active.add(id);
    const directory=path.join(root,'operations',id);
    await fs.mkdir(directory,{recursive:true});
    const plan=path.join(directory,'plan.json');
    await fs.writeFile(plan,JSON.stringify({production_contract:'benchforge.production-stages/v1',
      assessment:{scenes:{allow_new_scenes:true,designs:Array.from({length:10},(_,i)=>'scene-'+i).map(name=>({id:name,name}))}}}));
    await fs.writeFile(path.join(directory,'request.json'),JSON.stringify({context:{session_id:id}}));
    views[id]={plan};
  }
  await Promise.all(['one','two'].map(id=>controller.refill(id,undefined,undefined,views[id])));
  assert.equal(starts.length,16,'each parent admits eight children in the same workspace');
  assert.equal(starts.filter(spec=>spec.parent.id==='one').length,8);
  assert.equal(starts.filter(spec=>spec.parent.id==='two').length,8);

  const output=path.join(root,'tasks','extra-preparation');
  await fs.mkdir(output);
  const extra=await controller.start({parentId:'one',batchKey:'extra',tasks:[
    {key:'extra',label:'Extra',prompt:'Prepare a shard',outputDirectory:output}
  ]});
  assert.equal(extra.tasks[0].state,'pending','a second batch shares its own parent cap');
  const released = starts.find(spec=>spec.parent.id==='one');
  agents.get(released.childId).status='idle';
  await controller.refill('one',undefined,undefined,views.one);
  assert.equal(starts.length,17,'freed capacity belongs to the same parent');
  assert.equal(starts[16].parent.id,'one');
  await controller.refill('two',undefined,undefined,views.two);
  assert.equal(starts.length,17,'the second parent remains at its own cap');
});

test('automatic scene batches export settled worker deliverables through status and refill', async t => {
  const batchKey = 's2-scenes:engineering-handoff';
  const {preparation, parent, output, childId} = await handoffHarness(t, {
    status: 'idle', whenIdle: () => Promise.resolve(), batchKey,
  });
  const receipt = await preparation.read({parentId: parent.id, batchKey});
  assert.deepEqual(receipt.tasks[0].handoff.files, [path.join(output, 'manifest.json')]);
  const result = await preparation.refill(parent.id, undefined, new Set([childId]));
  assert.equal(result.handoffs.length, 1);
  assert.equal(result.handoffs[0].childId, childId);
  assert.equal(result.handoffs[0].directory, output);
  assert.equal(await fs.readFile(path.join(output, 'manifest.json'), 'utf8'), '{"status":"preparing"}');
});

test('the same frozen question shard shares one owner across manual batch keys', async t => {
  const template = {id: 'draft-template', replay_contract: {schema: 'replay'},
    generator_dependencies: {version: 1}};
  const questionPlan = {inputs: {seed: 4, selections: [{template_ids: [template.id], count: 2}]},
    template_contracts: [template], steps: [{id: 'questions_1', uses: 'templates.produce',
      arguments: {selections: '$inputs.selections', evidence: '$collection.evidence'}}]};
  const {preparation, parent, output, childId, services} = await handoffHarness(t, {
    status: 'running', whenIdle: () => new Promise(() => {}), questionPlan,
  });
  const otherOutput = path.join(path.dirname(output), 'other');
  await fs.mkdir(otherOutput);
  const result = await preparation.start({parentId: parent.id, batchKey: 'second-manual',
    planPath: path.join(parent.session.header.cwd, 'tasks/plan.json'),
    tasks: [{key: 'same-shard', label: 'Same shard', prompt: 'Prepare the frozen shard',
      outputDirectory: otherOutput, question_step: 'questions_1'}]});
  assert.equal(result.tasks[0].childId, childId);
  assert.equal(result.tasks[0].ownerBatchKey, 'handoff');
  assert.equal(services.agents.size, 2);
  services.agents.get(childId).status = 'idle';
  const activate = services.subagents.startActivation;
  services.subagents.startActivation = async spec => {
    await fs.mkdir(path.join(spec.cwd, 'tasks/module-group/work'), {recursive: true});
    return activate(spec);
  };
  const repairOutput = path.join(path.dirname(output), 'repair');
  await fs.mkdir(repairOutput);
  const repair = await preparation.start({parentId: parent.id, batchKey: 'explicit-repair',
    planPath: path.join(parent.session.header.cwd, 'tasks/plan.json'),
    tasks: [{key: 'repair-shard', label: 'Repair shard', prompt: 'Repair the settled frozen shard',
      outputDirectory: repairOutput, question_step: 'questions_1'}]});
  assert.equal(repair.state, 'accepted');
  assert.notEqual(repair.tasks[0].childId, childId);
});
