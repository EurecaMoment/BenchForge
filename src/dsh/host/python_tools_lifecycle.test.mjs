import assert from 'node:assert/strict';
import {mkdtemp,rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {apply} from '../tools/benchmark/tools.mjs';
import {invoke} from './python_tools.mjs';
import {definitions,schemas} from '../tools/benchmark/contracts.mjs';

test('benchmark initialization is awaited and disposed registration stops before accessing tools',async()=>{
  let dispose,accessed=0;
  const ctx={
    effect:factory=>{dispose=factory();},
    get:()=>undefined,
    get tools(){accessed++;throw new Error('Required service tools is already inactive');},
  };
  const initialization=apply(ctx,{includeTools:[],environment:{}});
  assert.equal(typeof initialization?.then,'function');
  await dispose();
  await assert.doesNotReject(initialization);
  assert.equal(accessed,0);
});

test('every public benchmark parameter contract compiles through the native DSH DSL',()=>{
  for(const [name,parameters] of Object.entries(schemas))
    assert.doesNotThrow(()=>defineTool({
      name,description:definitions[name] || name,parameters,
      output:{schema:{type:'object',additionalProperties:true},render:()=>[]},
      execute:async()=>({}),
    }),name);
});


test('the Python host requests the model presentation only when explicitly selected', async t => {
  const workspace = await mkdtemp(path.join(os.tmpdir(), 'benchforge-receipt-'));
  t.after(() => rm(workspace, {recursive:true, force:true}));
  const commands = [];
  const subprocess = {
    resolveExecutable: async python => python,
    spawn: ({argv}) => {
      commands.push(argv);
      const capture = text => ({readFrom: () => ({text})});
      return {done:Promise.resolve({exitCode:0}),
        collected:{stdout:capture('{}'), stderr:capture('')},
        terminate(){}, waitForExit:async () => true};
    },
  };
  const options = {module:'server.cli'};
  await invoke(subprocess, 'python3', workspace, undefined, 'pipeline_run', {}, undefined,
    {...options, modelReceipt:true});
  await invoke(subprocess, 'python3', workspace, undefined, 'pipeline_status', {}, undefined, options);
  assert.ok(commands[0].includes('--model-receipt'));
  assert.ok(!commands[1].includes('--model-receipt'));
});
