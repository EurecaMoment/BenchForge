import assert from 'node:assert/strict';
import test from 'node:test';
import {Context} from '@deepseek-ai/cordis';
import SystemPrompt from '@deepseek-ai/dsh-system-prompt';
import ToolRuntime from '@deepseek-ai/dsh-tools';
import {ToolExecutionPipeline} from '@deepseek-ai/dsh-tools/pipeline';
import * as askUser from '@deepseek-ai/dsh-tool-ask-user';
import * as operations from './session_operations.mjs';

for (const mode of ['timed','legacy']) {
  test('production questions stay internal through native ' + mode + ' tool validation', async t => {
    const ctx = new Context();
    t.after(() => ctx.fiber.dispose());
    let requests = 0;
    let pending = false;
    const answer = async () => {
      requests++;
      if (pending) return {pending:true,callId:'ask'};
      return {answers:[{id:'choice',selected:['yes']}]};
    };
    ctx.provide('userQuestions', {ask:answer,askTimed:answer});
    ctx.provide('sessionProjections', {register:async definition=>({
      stateOf:session=>definition.init(session.header),
    })});
    ctx.provide('storageDomain', {open:async()=>({table:()=>new Map(),close:async()=>{}})});
    ctx.provide('sessionController', {});
    ctx.provide('agents', {list:()=>[],get:()=>undefined});
    ctx.provide('subprocess', {});
    let sandbox = 'workspace-write';
    ctx.provide('sandboxPolicy', {resolve:()=>({mode:sandbox})});
    await ctx.plugin(SystemPrompt);
    await ctx.plugin(ToolRuntime);
    await ctx.plugin(askUser,{mode});
    await ctx.plugin(operations,{});
    async function run(agentPreset) {
      const agent = {id:'test',ctx,session:{header:{id:'test',agentPreset}}};
      const pipeline = new ToolExecutionPipeline(ctx);
      const prepared = await pipeline.prepare({
        agent,callId:'ask',name:'ask_user_question',signal:new AbortController().signal,
        arguments:{questions:[{id:'choice',question:'Which material?'}]},
      });
      const outcome = prepared.kind === 'dispatch' ? await pipeline.dispatch(prepared.exec) : prepared;
      return pipeline.complete(prepared.exec,outcome);
    }
    const deferred = await run('benchforge');
    assert.equal(deferred.error?.info?.code,'BENCHFORGE_INTERNAL_CLARIFICATION',JSON.stringify(deferred));
    assert.match(deferred.content[0].text,/Resolve this question yourself/);
    assert.equal('value' in deferred,false);
    assert.equal(deferred.meta.state,'continue_production');
    sandbox = 'danger-full-access';
    assert.equal((await run('benchforge')).error?.info?.code,'BENCHFORGE_DANGER_ACCESS_DISABLED');
    assert.equal(requests,0);
    sandbox = 'workspace-write';
    const ordinary = await run('ordinary');
    assert.equal(ordinary.isError,false,JSON.stringify(ordinary));
    assert.deepEqual(ordinary.value,{answers:[{id:'choice',selected:['yes']}]});
    assert.equal(requests,1);
    if (mode === 'timed') {
      pending = true;
      const waiting = await run('ordinary');
      assert.equal(waiting.isError,false);
      assert.equal(waiting.value.pending,true);
      assert.equal(waiting.value.callId,'ask');
      assert.equal(requests,2);
    }
  });
}
