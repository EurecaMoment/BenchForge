import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';
import test from 'node:test';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {Context} from '@deepseek-ai/cordis';
import Tools, {defineTool} from '@deepseek-ai/dsh-tools';
import {retainMenu, stageFocus} from './stage_tools.mjs';
import {catalogReader} from './catalog_reuse.mjs';
import {BenchForgeExecutor} from './executor.mjs';
import * as Invocation from './executor.mjs';
import {compactToolSchema, fullToolSchema, jobCorrection, schemaToolName, toolProjection} from './tool_schemas.mjs';
import {reviewDenial} from '../../production/review_policy.mjs';

// Resolve the services from the installed SDK's own dependency graph so these
// tests exercise the same scoped registry and pipeline as the deployment.
const sdk = createRequire(import.meta.resolve('@deepseek-ai/dsh-tools'));
const {default: SystemPrompt} = await import(pathToFileURL(sdk.resolve('@deepseek-ai/dsh-system-prompt')));
const {createScope} = await import(pathToFileURL(sdk.resolve('@deepseek-ai/dsh-scope')));

/** Create real tool registrations, prompt, and executor contexts, providing traceable test sessions and unified release. */
async function runtime(t) {
  const ctx = new Context();
  const prompt = ctx.plugin(SystemPrompt, {}); await prompt;
  const registry = ctx.plugin(Tools); await registry;
  const plugin = ctx.plugin(Invocation); await plugin;
  t.after(async () => {await plugin.dispose(); await registry.dispose(); await prompt.dispose();});
  const executor = new BenchForgeExecutor(ctx);
  const events = [], invocations = [];
  /** Register test production tools with workspace parameters; collect names and parameters finally passed by the executor. */
  const register = (name, options = {}) => ctx.tools.register(defineTool({name,
    description: 'Test production operation',
    parameters: {workspace: {type: 'string', required: true}, section: {type: 'string', enum: ['tasks'], required: true}},
    output: {schema: {type: 'object', additionalProperties: true}, /** Convert test tool results into native text blocks for settlement by the execution pipeline. */ render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]},
    /** Record actual execution parameters and tool names, and return a fixed success receipt. */
    execute: async (args, exec) => {invocations.push({args, name: exec.name}); return {ok: true};},
  }), options);
  const agent = {id: 'test', session: {header: {cwd: '/home/operator/repo/.deployment/node/workspace'},
    /** Append native execution events with sequential indices to the test session. */
    append(type, data, options) {const event = {seq: events.length, type, data, ...options}; events.push(event); return event;}}};
  /** Execute a tool call according to the native batch structure, allowing test overrides for agents, signals, and tool sets. */
  const call = (name, args = {section: 'tasks'}, extra = {}) => ctx.tools.execute({
    calls: [{type: 'tool-call', id: 'call-1', name, arguments: typeof args === 'string' ? args : JSON.stringify(args)}],
    signal: new AbortController().signal, agent, log: {turn: 1, step: 1}, ...extra,
  });
  return {ctx, executor, events, invocations, register, agent, call};
}

test('real native pipeline handles the reported typo once and logs both identities', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: real native pipeline handles the reported typo once and logs both identities. */ async t => {
  const {executor, ctx, register, call, invocations, events} = await runtime(t);
  register('benchforge_pipeline_catalog');
  const schema = executor.describe(ctx.tools.definitions()).schemas.find(tool => tool.name === 'benchforge_pipeline_catalog');
  assert.equal(schema.name, 'benchforge_pipeline_catalog');
  assert.equal(schema.parameters.properties.workspace, undefined);
  const {results, additionalContexts} = await call('benchmarkforge_pipeline_catalog');
  assert.equal(results[0].result.isError, false);
  assert.equal(invocations.length, 1);
  assert.equal(invocations[0].name, 'benchforge_pipeline_catalog');
  assert.equal(events[0].data.name, 'benchmarkforge_pipeline_catalog');
  assert.equal(events[1].data.meta.benchforgeInvocation.resolved.name, 'benchforge_pipeline_catalog');
  assert.equal(additionalContexts.length, 1);
});

test('configured gRPC tools share correction without duplicate registrations', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: configured gRPC tools share correction without duplicate registrations. */ async t => {
  const {register, call, invocations, agent} = await runtime(t);
  register('benchforge_isaac_sim');
  const result = await call('benchmarkforge_isaac_sim', {section: 'tasks', workspace: '/typo/root'});
  assert.equal(result.results[0].result.isError, false);
  assert.deepEqual(invocations, [{name: 'benchforge_isaac_sim', args: {section: 'tasks', workspace: agent.session.header.cwd}}]);
});

test('normal calls bind workspace without a repetitive correction notice', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: normal calls bind workspace without a repetitive correction notice. */ async t => {
  const {register, call, invocations} = await runtime(t);
  register('benchforge_pipeline_catalog');
  const result = await call('benchforge_pipeline_catalog');
  assert.equal(result.results[0].result.isError, false);
  assert.equal(result.additionalContexts.length, 0);
  assert.equal(invocations.length, 1);
});

test('corrected calls retain native validation and never execute invalid arguments', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: corrected calls retain native validation and never execute invalid arguments. */ async t => {
  const {register, call, invocations} = await runtime(t);
  register('benchforge_pipeline_catalog');
  for (const args of [{section: 'wrong'}, {section: 'tasks', workspace: 42}, '{invalid']) {
    const result = await call('benchmarkforge_pipeline_catalog', args);
    assert.equal(result.results[0].result.isError, true);
  }
  assert.equal(invocations.length, 0);
});

test('canonical guards cannot be bypassed using the misspelled prefix', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: canonical guards cannot be bypassed using the misspelled prefix. */ async t => {
  const {ctx, register, call, invocations} = await runtime(t);
  register('benchforge_pipeline_run');
  ctx.tools.guard(exec => exec.name === 'benchforge_pipeline_run' ? 'Parent only' : undefined);
  const result = await call('benchmarkforge_pipeline_run');
  assert.equal(result.results[0].result.isError, true);
  assert.match(result.results[0].result.content[0].text, /Parent only/);
  assert.equal(invocations.length, 0);
});

test('a plan and a dependent call in the same native batch cannot bypass the review', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: a plan and a dependent call in the same native batch cannot bypass the review. */ async t => {
  const {ctx, agent, register, invocations} = await runtime(t);
  let review = null;
  ctx.tools.register(defineTool({name: 'benchforge_pipeline_plan', description: 'Open a review', parameters: {},
    output: {schema: {type: 'object', additionalProperties: true}, /** Convert test tool results into native text blocks for settlement by the execution pipeline. */ render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]},
    /** Execute the test tool behavior configured for this use case, returning controllable results to verify native execution boundaries. */
    execute: async () => {review = {stage: 'S1', state: 'waiting_user'}; return {saved: true};}}));
  register('benchforge_pipeline_run');
  ctx.tools.guard(exec => reviewDenial(exec, review, '/workspace'));
  const result = await ctx.tools.execute({calls: [
    {type: 'tool-call', id: 'plan', name: 'benchforge_pipeline_plan', arguments: '{}'},
    {type: 'tool-call', id: 'run', name: 'benchmarkforge_pipeline_run', arguments: '{"section":"tasks"}'},
  ], agent, signal: new AbortController().signal, log: {turn: 1, step: 1}});
  assert.equal(result.results[0].result.isError, false);
  assert.equal(result.results[1].result.isError, true);
  assert.equal(invocations.length, 0);
});

test('restrictions and conditional step admission remain authoritative', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: restrictions and conditional step admission remain authoritative. */ async t => {
  const {ctx, register, call, invocations, agent} = await runtime(t);
  register('benchforge_pipeline_catalog');
  let scope;
  const owner = ctx.plugin(Object.assign(inner => {
    scope = createScope(inner, agent);
  }, {inject: ['tools', 'systemPrompt']}));
  await owner;
  t.after(async () => {await scope.dispose(); await owner.dispose();});
  scope.ctx.tools.restrict({deny: ['benchforge_pipeline_catalog']});
  assert.equal(ctx.tools.get('benchforge_pipeline_catalog', agent), undefined);
  const restricted = await call('benchmarkforge_pipeline_catalog');
  assert.equal(restricted.results[0].result.error.info.code, 'UNKNOWN_TOOL');
  register('benchforge_pipeline_status', {/** Declare that test tools are invisible under current conditions; verify that the executor respects native visibility. */ when: () => false});
  const conditional = await call('benchmarkforge_pipeline_status');
  assert.equal(conditional.results[0].result.error.info.code, 'UNKNOWN_TOOL');
  assert.equal(invocations.length, 0);
});

test('unrelated unknown names keep the native error and cancellation runs no body', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: unrelated unknown names keep the native error and cancellation runs no body. */ async t => {
  const {register, call, invocations} = await runtime(t);
  register('benchforge_pipeline_catalog');
  const unknown = await call('benchmarkforge_invented');
  assert.equal(unknown.results[0].result.error.info.code, 'UNKNOWN_TOOL');
  const controller = new AbortController(); controller.abort();
  const aborted = await call('benchmarkforge_pipeline_catalog', {section: 'tasks'}, {signal: controller.signal});
  assert.equal(aborted.results[0].result.isError, true);
  assert.equal(invocations.length, 0);
});

test('image ancestor repair runs through native policy and preserves original call logs', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: image ancestor repair runs through native policy and preserves original call logs. */ async t => {
  const {ctx, call, agent, events} = await runtime(t);
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-executor-'));
  t.after(() => fs.rm(directory, {recursive: true, force: true}));
  const cwd = path.join(directory, 'real', '.deployment', 'node', 'workspace');
  const relative = path.join('tasks', 'sample', 'depth.png');
  const file = path.join(cwd, relative);
  await fs.mkdir(path.dirname(file), {recursive: true}); await fs.writeFile(file, 'native-image-fixture');
  agent.session.header.cwd = cwd;
  const typo = path.join(directory, 'typo', '.deployment', 'node', 'workspace', relative);
  let seen;
  ctx.tools.register(defineTool({name: 'read_image', description: 'Read a real image',
    parameters: {file_path: {type: 'string', required: true}},
    output: {schema: {type: 'string'}, /** Convert test tool results into native text blocks for settlement by the execution pipeline. */ render: (_args, value) => [{type: 'text', text: value}]},
    /** Execute the test tool behavior configured for this use case, returning controllable results to verify native execution boundaries. */
    execute: args => fs.readFile(args.file_path, 'utf8'),
  }));
  ctx.tools.guard(exec => {seen = exec.arguments.file_path;});
  const result = await call('read_image', {file_path: typo});
  assert.equal(result.results[0].result.isError, false);
  assert.equal(result.results[0].result.content[0].text, 'native-image-fixture');
  assert.equal(seen, file);
  assert.equal(JSON.parse(events[0].data.arguments).file_path, typo);
  assert.equal(events[1].data.meta.benchforgeInvocation.resolved.arguments.file_path, file);
});

test('native scheduling keeps batch result order and executes each corrected call once', /** Verify the specific boundaries of native tool name resolution, parameter binding, and call settlement in this use case; complete preparation, invocation, and result assertions. Use case: native scheduling keeps batch result order and executes each corrected call once. */ async t => {
  const {ctx, register, agent, invocations} = await runtime(t);
  register('benchforge_pipeline_catalog');
  const names = ['benchmarkforge_pipeline_catalog', 'benchforge_pipeline_catalog', 'pipeline_catalog'];
  const result = await ctx.tools.execute({signal: new AbortController().signal, agent,
    calls: names.map((name, i) => ({type: 'tool-call', id: 'batch-' + i, name, arguments: '{"section":"tasks"}'})),
    maxParallelToolCalls: 3});
  assert.deepEqual(result.results.map(row => row.callId), ['batch-0', 'batch-1', 'batch-2']);
  assert.ok(result.results.every(row => !row.result.isError));
  assert.equal(invocations.length, 3);
});


test('large tools keep their native names and admission while full arguments are available on demand', async t => {
  const {ctx, agent, call, invocations} = await runtime(t);
  const name = 'benchforge_capture';
  const definition = defineTool({
    name, description: 'Capture a registered scene.',
    parameters: {
      workspace: {type: 'string', required: true},
      scene: {type: 'string', required: true},
      options: {type: 'object', additionalProperties: false, properties: {
        mode: {type: 'string', enum: ['native', 'threejs'], required: true, description: 'Detailed native capture options. '.repeat(70)},
      }},
    },
    output: {schema: {type: 'string'}, render: (_args, value) => [{type: 'text', text: value}]},
    execute: args => {invocations.push(args); return 'captured';},
  });
  ctx.tools.register(definition);
  ctx.tools.register({...definition, name: 'a_native_tool'});
  const toolSet = await ctx.tools.resolve({agent, signal: new AbortController().signal});
  t.after(() => toolSet.dispose());
  const {tools} = await ctx.systemPrompt.assemble({scope: agent, toolSet});
  const compact = tools.find(tool => tool.name === name);
  assert.deepEqual(compact.parameters.required, ['scene']);
  assert.deepEqual(compact.parameters.properties.options, {
    type:'object', additionalProperties:false, required:['mode'],
    properties:{mode:{type:'string',enum:['native','threejs']}},
  });
  assert.match(compact.description, new RegExp(schemaToolName));
  assert.deepEqual(tools.find(tool => tool.name === 'a_native_tool').parameters, definition.parameters);
  assert.ok(tools.some(tool => tool.name === schemaToolName));

  const args = {scene: 'registered', options: {mode: 'native'}};
  const direct = await call(name, args, {toolSet});
  assert.equal(direct.results[0].result.isError, false);
  assert.deepEqual(invocations, [{...args, workspace: agent.session.header.cwd}]);
  const invalid = await call(name, {...args, options: {mode: 'invalid'}}, {toolSet});
  assert.equal(invalid.results[0].result.isError, true);
  assert.equal(invocations.length, 1);

  const first = toolProjection(definition);
  const lookup = await call(schemaToolName, {name}, {toolSet});
  assert.equal(toolProjection(definition), first);
  const result = JSON.parse(lookup.results[0].result.content[0].text);
  assert.deepEqual(result, fullToolSchema(definition));
  assert.equal(result.parameters.properties.workspace, undefined);
  const updated = {...definition, parameters:structuredClone(definition.parameters)};
  const cached = toolProjection(updated);
  assert.notEqual(cached, first);
  updated.parameters.properties.scene.maxLength = 60;
  const projected = toolProjection(updated);
  assert.notEqual(projected, cached);
  assert.equal(projected.compact.parameters.properties.scene.maxLength, 60);
  assert.equal(projected.full.parameters.properties.scene.maxLength, 60);
  assert.equal(first.full.parameters.properties.scene.maxLength, undefined);

  let scope;
  const owner = ctx.plugin(Object.assign(inner => {scope = createScope(inner, agent);}, {inject: ['tools', 'systemPrompt']}));
  await owner;
  t.after(async () => {await scope.dispose(); await owner.dispose();});
  scope.ctx.tools.restrict({deny: [name]});
  const denied = await call(schemaToolName, {name}, {toolSet});
  assert.match(JSON.parse(denied.results[0].result.content[0].text).error, /Unknown BenchForge tool/);
});

test('a retained preset inherits current invocation hints without adding tools or changing execution scope', async t => {
  const ctx = new Context();
  t.after(() => ctx.fiber.dispose());
  await ctx.plugin(SystemPrompt, {});
  await ctx.plugin(Tools);
  const presetKey = {};
  let preset;
  await ctx.plugin(Object.assign(inner => {preset = createScope(inner,presetKey);}, {inject:['tools','systemPrompt']}));
  const legacy = new BenchForgeExecutor(preset.ctx);
  legacy.describe = definitions => ({schemas:definitions.map(fullToolSchema)});
  preset.ctx.tools.setExecutor(legacy);
  const admitted = [];
  for (const name of [schemaToolName, 'benchforge_pipeline_catalog', 'benchforge_pipeline_run']) {
    preset.ctx.tools.register(defineTool({
      name, description:'Old preset', parameters:{section:{type:'string',enum:['templates','protocol']}},
      output:{schema:{type:'string'},render:()=>[]},
      execute: (_, exec) => {admitted.push(exec.agent.id); return 'ok';},
    }));
  }
  const agent = {id:'resident',session:{header:{id:'resident',agentPreset:'benchforge'}}};
  agent.ctx = createScope(ctx,agent,{parent:presetKey}).ctx;
  agent.ctx.get('tools').restrict({deny:['benchforge_pipeline_run']});
  const project = async () => {
    const toolSet = await ctx.tools.resolve({agent,signal:new AbortController().signal});
    try { return (await ctx.systemPrompt.assemble({scope:agent,toolSet})).tools; }
    finally {toolSet.dispose();}
  };
  const before = await project();
  Invocation.refreshResidentInvocation(agent,ctx);
  Invocation.refreshResidentInvocation(agent,ctx);
  const after = await project();
  assert.deepEqual(after.map(x=>x.name),before.map(x=>x.name));
  assert.equal(after.some(tool=>tool.name==='benchforge_pipeline_run'),false);
  const description = tools => tools.find(x=>x.name==='benchforge_pipeline_catalog').description;
  assert.equal(description(before),'Old preset');
  assert.match(description(after),/Allowed section: templates, protocol/);
  const invoke = section => ctx.tools.execute({agent,signal:new AbortController().signal,calls:[
    {type:'tool-call',name:'benchforge_pipeline_catalog',id:'call-' + section,arguments:JSON.stringify({section})},
  ]});
  const invalid = await invoke('missing');
  assert.equal(invalid.results[0].result.isError,true);
  assert.match(invalid.additionalContexts[0].content[0].text,/templates, protocol/);
  await invoke('templates');
  assert.deepEqual(admitted,['resident']);
});

test('invalid object arguments give an actionable correction without copying the payload or retrying', async t => {
  const {ctx, call, invocations} = await runtime(t);
  const name = 'benchforge_pipeline_run';
  ctx.tools.register(defineTool({name, description:'Submit active work',
    parameters:{bindings:{type:'object',additionalProperties:true}},
    output:{schema:{type:'string'}, render:()=>[]},
    execute:args=>{invocations.push(args);return 'ok';}}));
  for (const input of ['{"private":"body"', '{"private":"body"}']) {
    const reply = await call(name, {bindings:input});
    assert.equal(reply.results[0].result.isError,true);
    const hint = reply.additionalContexts[0].content[0].text;
    assert.match(hint,/bindings.*JSON object.*workspace JSON file/);
    assert.doesNotMatch(hint,/private|body/);
  }
  assert.equal(invocations.length,0);
  await call(name, {bindings:{recovery:{task_id:'a'}}});
  assert.equal(invocations.length,1);
});

test('job operations require the native handle while trajectory resume retains the request handle', () => {
  const schema = {name:'benchforge_isaac_sim',parameters:{properties:{job_id:{type:'string'},request:{type:'object'}}}};
  const compact = compactToolSchema(schema).parameters.properties;
  assert.match(compact.job_id.description,/status.*wait.*job_id/);
  assert.match(compact.request.description,/dispatch_batch/);
  for (const action of ['wait','cancel','status','download']) {
    assert.match(jobCorrection({action,request_id:'route'}),/job_id/);
    assert.equal(jobCorrection({action,job_id:'native'}),undefined);
  }
  assert.equal(jobCorrection({action:'collect_trajectories', request_id:'route'}),undefined);
  assert.equal(schema.parameters.properties.job_id.description,undefined);
});

test('timeline reports all oversized fields without echoing evidence', async t => {
  const {ctx, call} = await runtime(t);
  ctx.tools.register(defineTool({name:'timeline_tasks', description:'Update tasks',
    parameters:{tasks:{type:'array',items:{type:'object',additionalProperties:true}}},
    output:{schema:{type:'string'},render:()=>[]},
    execute:()=>{throw new Error('Invalid Timeline argument. Too big');}}));
  const reply=await call('timeline_tasks',{tasks:[{description:'a'.repeat(322),note:'b'.repeat(421)}]});
  assert.equal(reply.results[0].result.isError,true);
  assert.match(reply.additionalContexts[0].content[0].text,/322\/320.*421\/400.*details/);
});

test('timeline identifies a missing creation title without echoing rejected row contents', async t => {
  const {ctx, call} = await runtime(t);
  ctx.tools.register(defineTool({name:'timeline_tasks',description:'Patch tasks',
    parameters:{tasks:{type:'array',items:{type:'object',additionalProperties:true}}},
    output:{schema:{type:'string'},render:()=>[]},
    execute:()=>{throw new Error(JSON.stringify([{code:'invalid_type', path:['title']}]))}}));
  const reply = await call('timeline_tasks',{tasks:[{id:'unseen',note:'private-note'}]});
  assert.equal(reply.results[0].result.isError,true);
  const text = reply.additionalContexts[0].content[0].text;
  assert.match(text,/timeline_read.*title/);
  assert.doesNotMatch(text,/private-note/);
});

test('a disposed host cannot turn an admitted tool result into a lost batch', async t => {
  const {ctx, register, agent, events, invocations} = await runtime(t);
  const name = 'benchforge_pipeline_catalog';
  register(name);
  let executor;
  const generation = ctx.plugin(Object.assign(host => {
    executor = new BenchForgeExecutor(host);
  }, {inject:['tools']}));
  await generation;
  ctx.on('tools/post-execute', async (_exec, _result, next) => {
    const decision = await next();
    await generation.dispose();
    return decision;
  });
  const batch = await executor.execute({
    calls:[{type:'tool-call', id:'before-adoption', name, arguments:JSON.stringify({section:'tasks'})}],
    signal:new AbortController().signal, agent, log:{turn:1, step:1},
  });
  assert.equal(invocations.length, 1);
  assert.equal(batch.results[0].result.isError, false);
  assert.deepEqual(events.filter(e => e.type === 'tool/result').map(e => e.data.message.toolCallId), ['before-adoption']);
});

test('authorized cross-stage tools are discoverable, callable and pinned until stage changes', async t => {
  const {ctx, agent, register, call, invocations} = await runtime(t);
  agent.session.header.agentPreset = 'benchforge';
  agent.ctx = createScope(ctx,agent).ctx;
  register('benchforge_capture');
  register('benchforge_pipeline_status');
  register('benchforge_diffusion');
  agent.ctx.get('tools').restrict({deny:['benchforge_diffusion']});
  Invocation.refreshResidentInvocation(agent,ctx);
  const menu = async () => {
    const toolSet = await ctx.tools.resolve({agent,signal:new AbortController().signal});
    try { return (await ctx.systemPrompt.assemble({scope:agent, toolSet})).tools; }
    finally { toolSet.dispose(); }
  };
  const focus = (stage, state_rev) => stageFocus(agent,{active:true,stage,decision:{state_rev}});
  focus('S4',1);
  const tools = await menu();
  assert.ok(tools.some(t=>t.name==='benchforge_pipeline_status'));
  assert.ok(!tools.some(t=>t.name==='benchforge_capture'));
  const discover = tools.find(t=>t.name===schemaToolName).description;
  assert.match(discover,/benchforge_capture/);
  assert.doesNotMatch(discover,/benchforge_diffusion/);
  assert.equal((await call(schemaToolName,{name:'benchforge_capture'})).results[0].result.isError,false);
  retainMenu(agent);
  focus('S4',2);
  assert.ok((await menu()).some(t=>t.name==='benchforge_capture'));
  focus('S5',3);
  assert.ok(!(await menu()).some(t=>t.name==='benchforge_capture'));
  assert.equal((await call('benchforge_capture')).results[0].result.isError,false);
  assert.equal(invocations.length,1);
  assert.ok((await menu()).some(t=>t.name==='benchforge_capture'));
  assert.equal((await call('benchforge_diffusion')).results[0].result.isError,true);
  focus('S2',4);
  assert.ok((await menu()).some(t=>t.name==='benchforge_capture'));
});

test('reuse only intact read receipts with the same session, authorization and revision', async t => {
  const root = await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'bf-read-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const directory = path.join(root,'operations','test');
  await fs.mkdir(directory,{recursive:true});
  const artifact = path.join(directory,'result.json');
  await fs.writeFile(artifact,'{}');
  let revision = [];
  const read = catalogReader(async () => revision);
  const exec = {agent:{session:{id:'one'}}, signal:new AbortController().signal};
  const access = {session_id:'one',root_path:root,policy_epoch:1};
  const focus = rev => stageFocus(exec.agent,{active:true,stage:'S1',decision:{state_rev:rev}});
  let calls = 0;
  const request = (tool='pipeline_catalog',section='protocol') => read(tool,{section},exec,access,async () =>
    ({operation_id:'test',artifact_dir:directory,calls:++calls,items:[{id:1}]}));
  focus(1);
  (await request()).items[0].id = 12;
  const hit = await request();
  assert.equal(hit.items[0].id,1);
  assert.equal(hit.reused_operation_id,'test');
  let runs = 0;
  const lookup = args => read('pipeline_catalog',args,exec,access,async () =>
    ({operation_id:'test',artifact_dir:directory,runs:++runs}));
  const paired = await Promise.all([lookup({section:'tasks',offset:0,limit:12}),lookup({section:'tasks'})]);
  assert.equal(paired[0].runs, paired[1].runs);
  assert.equal(paired.filter(row => row.reused_operation_id).length,1);
  assert.equal((await lookup({section:'tasks',offset:1})).reused_operation_id,undefined);
  const priorRuns = runs;
  const prefix = 'x'.repeat(170);
  await lookup({section:'tasks',query:prefix+'a'});
  assert.equal((await lookup({query:prefix+'a',section:'tasks'})).reused_operation_id,'test');
  assert.equal((await lookup({query:prefix+'b',section:'tasks'})).runs,priorRuns+2);
  assert.equal(calls,1);
  access.policy_epoch++;
  assert.equal((await request()).calls,2);
  focus(2);
  assert.equal((await request()).calls,3);
  await fs.writeFile(artifact,'{"changed":true}');
  assert.equal((await request()).calls,4);
  for (const tool of ['pipeline_run','pipeline_status','wait','task_code','isaac_sim','scene_evidence']) {
    const first = await request(tool);
    assert.equal((await request(tool)).calls,first.calls+1);
  }
  const inventory = {section:'template_inventory',template_ids:['one','two'],executable_only:true};
  const fetched = await lookup(inventory);
  assert.equal((await lookup({...inventory})).runs, fetched.runs);
  assert.equal((await lookup({...inventory,template_ids:['two','one']})).reused_operation_id,undefined);
  assert.equal((await lookup({...inventory,executable_only:false})).reused_operation_id,undefined);
  await request('pipeline_catalog','template_inventory');
  assert.equal((await request('pipeline_catalog','template_inventory')).reused_operation_id,'test');
  const plan = await request('pipeline_catalog','plan_template');
  focus(3);
  assert.equal((await lookup(inventory)).reused_operation_id,undefined);
  assert.equal((await request('pipeline_catalog','plan_template')).calls, plan.calls);
  for (const section of ['templates','template_inventory']) {
    const args = {section,item_id:'example'};
    const fresh = await lookup(args);
    assert.equal((await lookup(args)).runs, fresh.runs);
    revision = [[section, 'owner-published']];
    assert.equal((await lookup(args)).reused_operation_id,undefined);
    assert.equal((await lookup(args)).reused_operation_id,'test');
    revision = undefined;
    assert.equal((await lookup(args)).reused_operation_id,undefined);
    revision = [];
  }
  await fs.unlink(artifact);
  assert.equal((await request()).reused_operation_id,undefined);
});

test('rolling adoption preserves legacy agents and pins new S1 catalogs only to one request', async t => {
  const {agent,ctx,register} = await runtime(t);
  const {receiptKey} = await import('./stage_tools.mjs');
  const focus = (owner, start) => stageFocus(owner,{active:true,stage:'S1',productionStartedAt:start});
  register('benchforge_capture');
  retainMenu(agent);
  focus(agent,1);
  assert.equal(receiptKey(agent),undefined);
  const fresh = {session:{}};
  focus(fresh,1);
  const key = receiptKey(fresh);
  assert.ok(key);
  retainMenu(fresh);
  focus(fresh,2);
  assert.notEqual(receiptKey(fresh),key);
  assert.ok(ctx.tools.executable('benchforge_capture'));
});

test('timeline translates only the admitted running alias without echoing task payloads', async t => {
  const {ctx, call} = await runtime(t);
  let received;
  ctx.tools.register(defineTool({name:'timeline_tasks', description:'Update tasks',
    parameters:{tasks:{type:'array',items:{type:'object',additionalProperties:false,properties:{
      status:{type:'string',enum:['pending','active','done']}, note:{type:'string'}}}}},
    output:{schema:{type:'string'},render:()=>[]},
    execute:args=>{received=args.tasks; return 'ok';}}));
  const reply = await call('timeline_tasks',{tasks:[{status:'in_progress',note:'private note'},{status:'done'}]});
  assert.equal(reply.results[0].result.isError,false);
  assert.deepEqual(received.map(task=>task.status), ['active','done']);
  assert.match(reply.additionalContexts[0].content[0].text,/active/);
  assert.doesNotMatch(JSON.stringify(reply.additionalContexts),/private note/);
  const rejected = await call('timeline_tasks',{tasks:[{status:'invented'}]});
  assert.equal(rejected.results[0].result.isError,true);
});

test('compact menus preserve the required keys and types of nested list rows', () => {
  const row = {type:'object', required:['ids','quantity'],additionalProperties:false,properties:{
    ids:{type:'array',items:{type:'string'},description:'Details '.repeat(300)},
    quantity:{type:'integer',minimum:1}, optional:{type:'string'},
  }};
  const schema = {name:'benchforge_batch',description:'Batch',parameters:{type:'object',
    properties:{records:{type:'array',items:row}}}};
  const shown = compactToolSchema(schema).parameters.properties.records.items;
  assert.deepEqual(shown.required,row.required);
  assert.deepEqual(shown.properties.ids,{type:'array',items:{type:'string'}});
  assert.deepEqual(shown.properties.quantity,{type:'integer',minimum:1});
  assert.equal(shown.properties.optional.type,'string');
  assert.equal(shown.additionalProperties,false);
  assert.ok(row.properties.ids.description);
});

test('a timeline batch derives parent status and keeps native leaf status', async t => {
  const {ctx,call} = await runtime(t);
  let received;
  ctx.tools.register(defineTool({name:'timeline_tasks', description:'Update tasks',
    parameters:{tasks:{type:'array',items:{type:'object',additionalProperties:false,properties:{
      id:{type:'string'},parent:{type:'string'},status:{type:'string',enum:['pending','active','done','retired']}}}}},
    output:{schema:{type:'string'},render:()=>[]},
    execute:args=>{received=args.tasks; return 'ok';}}));
  const result = await call('timeline_tasks',{tasks:[
    {id:'group',status:'active'},{id:'leaf',parent:'group',status:'in_progress'}]});
  assert.equal(result.results[0].result.isError,false);
  assert.equal(received[0].status,undefined);
  assert.equal(received[1].status,'active');
  await call('timeline_tasks',{tasks:[{id:'group',status:'retired'},{id:'leaf',parent:'group',status:'done'}]});
  assert.equal(received[0].status,'retired');
});
