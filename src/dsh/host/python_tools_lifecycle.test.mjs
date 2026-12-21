import assert from 'node:assert/strict';
import test from 'node:test';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {apply} from '../tools/benchmark/tools.mjs';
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
  await assert.rejects(initialization,{name:'AbortError'});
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
