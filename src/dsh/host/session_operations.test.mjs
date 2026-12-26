import assert from 'node:assert/strict';
import test from 'node:test';
import {Context} from '@deepseek-ai/cordis';
import * as operations from './session_operations.mjs';

test('production host activates in Cordis and releases its domain on unload', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: production host activates in Cordis and releases its domain on unload. */ async () => {
  const ctx = new Context();
  const records = new Map();
  const registered = [];
  let opened = 0, closed = 0;
  ctx.provide('sessionProjections', {/** Record plugin registration definitions for subsequent test invocations or projection initialization. */ register: async definition => {
    registered.push(definition);
    return {/** Initialize test session projection based on registered definitions. */ stateOf: session => definition.init(session.header)};
  }});
  ctx.provide('storageDomain', {/** Provide storage or session opening behavior for use case configurations and record resource lifecycles. */ open: async () => {
    opened++;
    return {/** Omit table rendering irrelevant to current assertions. */ table: () => records, /** Simulate resource closure, and record release counts if the test case configures a counter. */ close: async () => {closed++;}};
  }});
  ctx.provide('agents', {/** Return the Agent list configured for the case. */ list: () => [], /** Read in-memory records or mock services by test key. */ get: () => undefined});
  ctx.provide('sessionController', {/** Return the Agent resolution results configured for the case. */ resolveAgent: async () => ({agent: undefined})});
  ctx.provide('subprocess', {});

  const fiber = ctx.plugin(operations, {});
  try {
    await fiber;
    const service = ctx.get('benchforgeSessions');
    assert.ok(service?.production, 'production host must activate with the built-in Cordis logger');
    assert.equal(typeof service.execution.dispose, 'function');
    assert.deepEqual(registered.map(({key}) => key), ['benchforgeProduction', 'dshOutputLimitRecovery']);
    assert.equal(opened, 1);
  } finally {
    await fiber.dispose();
  }
  assert.equal(closed, 1);
  assert.equal(ctx.get('benchforgeSessions'), undefined);
});


test('structured append is a user request without being an independent production round', async()=>{
  const {isProductionRequest,isNewProductionRequest,isAppendProductionRequest}=await import('../production/request.mjs');
  const text='Apply the following requirements to the current session’s production task, preserving existing artifacts.\nproduction_action=append\nexecution_mode=production;quantity_contract=minimum.\nSupplement quota.';
  const message={source:{kind:'user'},content:[{type:'text',text}]};
  assert.equal(isProductionRequest(message),true);
  assert.equal(isAppendProductionRequest(message),true);
  assert.equal(isNewProductionRequest(message),false);
  assert.equal(isAppendProductionRequest({...message,source:{kind:'benchforge/production-continue'}}),false);
});


test('production recovery distinguishes external evidence from explicit suspension',()=>{
  const waiting={suspended:true,review:null};
  assert.equal(operations.permitsProductionRecovery(waiting,{state:'needs_evidence'}),true);
  assert.equal(operations.permitsProductionRecovery({...waiting,workflowState:'needs_evidence'}),true);
  assert.equal(operations.permitsProductionRecovery({...waiting,suspensionReason:'user_cancelled'},
    {state:'needs_evidence'}),false);
  assert.equal(operations.permitsProductionRecovery({suspended:false,review:{state:'paused'}},
    {state:'needs_evidence'}),false);
  assert.equal(operations.permitsProductionRecovery({suspended:false},{state:'completed'}),false);
});

test('S5 review work stays eligible while streaming production awaits other shards',()=>{
  const view={active:true,stage:'S3',state:'needs_evidence',plan:'plan.json',run:'streaming-run'};
  for(const stage of ['S2','S3','S4','S5'])
    assert.deepEqual(operations.qualityRunTarget({...view,stage}),{plan:'plan.json',run:'streaming-run'});
  for(const state of ['completed','paused','waiting_user','interrupted','needs_plan_revision'])
    assert.equal(operations.qualityRunTarget({...view,state}),null);
  assert.equal(operations.qualityRunTarget({...view,serviceBlock:{tool:'pipeline_run'}}),null);
  assert.equal(operations.qualityRunTarget(view,{stage:'S5',state:'waiting_user'}),null);
});
