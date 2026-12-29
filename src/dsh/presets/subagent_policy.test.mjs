import test from 'node:test';
import assert from 'node:assert/strict';
import {apply, projectRoleTools} from './subagent_policy.mjs';

test('annotation workers use scoped task code while parent controls the production run', () => {
  let guard;
  const ctx = {
    systemPrompt: {section() {}},
    tools: {guard(fn) {guard = fn;}},
    get() {return undefined;},
    on() {},
  };
  apply(ctx, {persona: 'worker', parentTools: ['benchforge_task_code', 'benchforge_pipeline_run', 'benchforge_stage_review']});
  const agent = {id: 'child', session: {header: {origin: 'subagent', parentSession: 'parent', cwd: '/child'}}};
  for (const name of ['benchforge_task_code', 'task_code'])
    for (const action of ['run', 'submit', 'status', 'artifacts', 'screen', 'project'])
      assert.equal(guard({agent, name, arguments: {action}}), undefined);
  for (const name of ['benchforge_pipeline_run', 'benchforge_stage_review'])
    assert.match(guard({agent, name}), /parent agent owns/);
});

test('native send_message resends an unaccepted message only when its own tree frees capacity', async t => {
  const {Context} = await import('@deepseek-ai/cordis');
  const {default: Tools} = await import('@deepseek-ai/dsh-tools');
  const {default: SystemPrompt} = await import('@deepseek-ai/dsh-system-prompt');
  const control = await import('@deepseek-ai/dsh-tool-subagent-control');
  const invocation = await import('../tools/invocation/executor.mjs');
  const {createScope, scopeTarget} = await import('@deepseek-ai/dsh-scope');
  const {SubagentError} = await import('@deepseek-ai/dsh-subagent');
  const ctx = new Context();
  t.after(() => ctx.fiber.dispose());
  await ctx.plugin(SystemPrompt, {});
  await ctx.plugin(Tools);
  await ctx.plugin(invocation);
  const root = {id: 'root'}, sameTree = createScope(ctx, root);
  root.ctx = sameTree.ctx;
  const sender = {id: 'sender', session: {header: {origin: 'subagent', parentSession: root.id}}};
  const senderScope = createScope(ctx, sender);
  sender.ctx = senderScope.ctx;
  const armed = Promise.withResolvers();
  const accepted = [];
  let attempts = 0, occupied = true;
  const runtime = {
    rootOf(agent) {assert.equal(agent, sender); return root;},
    async resolveName(agent, name) {
      assert.equal(agent, sender);
      return name;
    },
    async sendMessage(agent, target, content) {
      assert.equal(agent, sender);
      attempts++;
      if (target !== 'target') throw new SubagentError('target is outside the tree', 'UNAUTHORIZED');
      if (occupied) {
        if (attempts === 2) armed.resolve();
        throw new SubagentError('capacity exhausted', 'ACTIVATION_LIMIT_REACHED');
      }
      accepted.push(content);
      return 'message-receipt';
    },
  };
  ctx.provide('subagents', runtime);
  ctx.provide('agents', {});
  await ctx.plugin(control);
  await sender.ctx.plugin({apply, inject: ['systemPrompt', 'tools', 'subagents']},
    {persona: 'worker', parentTools: []});
  const run = async (target, signal = new AbortController().signal) =>
    (await ctx.tools.execute({agent: sender, signal, calls: [{
      type: 'tool-call', id: 'send-' + target, name: 'send_message',
      arguments: JSON.stringify({agent: target, message: 'continue work'}),
    }]})).results[0].result;
  const pending = run('target');
  await Promise.race([armed.promise, pending.then(result => assert.fail(JSON.stringify({result, attempts})))]);
  ctx.emit(scopeTarget(runtime, {}), 'subagent/end', {});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(attempts, 2);
  occupied = false;
  ctx.emit(scopeTarget(runtime, root), 'subagent/end', {});
  const result = await pending;
  assert.equal(result.isError, false);
  assert.equal(result.value.messageId, 'message-receipt');
  assert.equal(result.content[0].text, 'message delivered to agent target');
  assert.deepEqual(accepted, [[{type: 'text', text: 'continue work'}]]);
  assert.equal(attempts, 3);
  const denied = await run('unauthorized');
  assert.equal(denied.error.info.code, 'UNAUTHORIZED');
  assert.equal(attempts, 4);
});

test('full send_message calls release their listener on timeout or caller cancellation', async t => {
  const {sendWhenCapacityReturns} = await import('./message_capacity.mjs');
  // AbortSignal.timeout does not keep the process running on its own.
  const keepAlive = setTimeout(() => {}, 1000);
  t.after(() => clearTimeout(keepAlive));
  const full = {isError: true, error: {code: 'ACTIVATION_LIMIT_REACHED', message: 'capacity exhausted'}};
  let listeners = 0;
  const waiting = Promise.withResolvers();
  const root = {ctx: {on() {listeners++; return () => listeners--;}}};
  const runtime = {
    rootOf() {return root;},
    async resolveName() {return 'target';},
    async sendMessage() {waiting.resolve(); throw full.error;},
  };
  const caller = new AbortController();
  const result = await sendWhenCapacityReturns(runtime, {}, {}, caller.signal, full, 3);
  assert.equal(result.error.code, 'ACTIVATION_LIMIT_REACHED');
  assert.match(result.content[0].text, /was not accepted/);
  assert.equal(listeners, 0);

  const cancelled = sendWhenCapacityReturns(runtime, {}, {}, caller.signal, full);
  await waiting.promise;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(listeners, 1);
  caller.abort();
  await assert.rejects(cancelled, {name: 'AbortError'});
  assert.equal(listeners, 0);
});

test('the native child roster excludes only parent operations and the parent still sees them', async t => {
  const {Context} = await import('@deepseek-ai/cordis');
  const {default: Tools,defineTool} = await import('@deepseek-ai/dsh-tools');
  const {default: SystemPrompt} = await import('@deepseek-ai/dsh-system-prompt');
  const {createScope,scopeTarget} = await import('@deepseek-ai/dsh-scope');
  const ctx = new Context();
  t.after(()=>ctx.fiber.dispose());
  await ctx.plugin(SystemPrompt,{});
  await ctx.plugin(Tools);
  for (const name of ['benchforge_task_code','benchforge_pipeline_run','benchforge_review_play','benchforge_template_play','ask_user_question'])
    ctx.tools.register(defineTool({name, description:name, parameters:{}, output:{schema:{type:'object',additionalProperties:true},render:()=>[]}, execute:async()=>({})}));
  const policy={persona:'worker',parentTools:['benchforge_task_code','benchforge_pipeline_run']};
  apply(ctx,policy);
  const parent = {id:'p',session:{header:{id:'p',agentPreset:'benchforge'}}};
  parent.ctx = createScope(ctx,parent).ctx;
  const lift = projectRoleTools(parent,undefined,policy.parentTools);
  const admitted = await ctx.tools.resolve({agent:parent,signal:new AbortController().signal});
  assert.ok(ctx.tools.executable('benchforge_pipeline_run',parent,admitted));
  assert.equal(ctx.tools.executable('ask_user_question',parent,admitted),undefined);
  assert.equal(ctx.tools.executable('benchforge_template_play',parent,admitted),undefined);
  assert.ok(ctx.tools.executable('ask_user_question'));
  lift();
  assert.ok(ctx.tools.executable('ask_user_question',parent));
  const child={id:'c',session:{header:{origin:'subagent',id:'c',parentSession:'p',cwd:'/c'}}};
  const childScope=createScope(ctx,child);
  child.ctx=childScope.ctx;
  await ctx.serial(scopeTarget(child),'agent/created',{agent:child});
  assert.ok(ctx.tools.executable('benchforge_task_code',child));
  assert.equal(Boolean(ctx.tools.executable('benchforge_pipeline_run',child)),false);
  assert.ok(ctx.tools.executable('benchforge_pipeline_run'));
  assert.equal(ctx.tools.executable('benchforge_review_play',child),undefined);
  assert.ok(ctx.tools.executable('benchforge_template_play',child));

  const resident={id:'resident',session:{header:{origin:'subagent',id:'resident',parentSession:'p',cwd:'/r'}}};
  resident.ctx=createScope(ctx,resident).ctx;
  const grants = [];
  const access = {get:()=>({grants})};
  const release = projectRoleTools(resident,access,policy.parentTools);
  assert.equal(ctx.tools.executable('benchforge_review_play',resident),undefined);
  assert.equal(ctx.tools.executable('benchforge_pipeline_run',resident),undefined);
  assert.ok(ctx.tools.executable('benchforge_task_code',resident));
  release();
  grants.push({kind:'input',parentSessionId:'p',source:'/p/synthesis/item-quality-'+'1'.repeat(32)+'/item.json'});
  const clear = projectRoleTools(resident,access,policy.parentTools);
  assert.ok(ctx.tools.executable('benchforge_review_play',resident));
  assert.equal(ctx.tools.executable('benchforge_pipeline_run',resident),undefined);
  assert.equal(ctx.tools.executable('benchforge_review_play',child),undefined);
  clear();
  assert.ok(ctx.tools.executable('benchforge_pipeline_run',resident));
});
