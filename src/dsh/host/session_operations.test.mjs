import assert from 'node:assert/strict';
import test from 'node:test';
import {Context} from '@deepseek-ai/cordis';
import * as operations from './session_operations.mjs';

test('production host activates in Cordis and releases its domain on unload', async () => {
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
  ctx.provide('agents', {/** Return the Agent list configured for the case. */ list: () => [], get: () => undefined});
  ctx.provide('sessionController', {/** Return the Agent resolution results configured for the case. */ resolveAgent: async () => ({agent: undefined})});
  ctx.provide('subprocess', {});

  const fiber = ctx.plugin(operations, {});
  try {
    await fiber;
    const service = ctx.get('benchforgeSessions');
    assert.ok(service?.production, 'production host must activate with the built-in Cordis logger');
    assert.equal(typeof service.execution.dispose, 'function');
    assert.deepEqual(registered.map(({key}) => key), ['benchforgeProduction', 'dshOutputLimitRecovery']);
    assert.equal(opened, 2);
  } finally {
    await fiber.dispose();
  }
  assert.equal(closed, 2);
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

test('host restoration and review polling honor a terminal decision without discarding live dependencies',()=>{
  const view={active:true,state:'failed',stage:'S4',plan:'plan',run:'run',decision:{next_action:'failed'}};
  assert.equal(operations.permitsProductionRecovery({suspended:false},view),false);
  assert.equal(operations.qualityRunTarget(view),null);
  for (const patch of [{in_flight:['work']},{ready:['step']},{due_at:'later'},{recovery_work:{tasks:[{}]}}]) {
    const pending={...view,decision:{...view.decision,...patch}};
    assert.equal(operations.permitsProductionRecovery({suspended:false},pending),true);
    assert.deepEqual(operations.qualityRunTarget(pending),{plan:'plan',run:'run'});
  }
});

test('S5 review work stays eligible while streaming production awaits other shards',()=>{
  const view={active:true,stage:'S3',state:'needs_evidence',plan:'plan.json',run:'streaming-run'};
  for(const stage of ['S2','S3','S4','S5'])
    assert.deepEqual(operations.qualityRunTarget({...view,stage}),{plan:'plan.json',run:'streaming-run'});
  for(const state of ['completed','paused','waiting_user','interrupted','needs_plan_revision'])
    assert.equal(operations.qualityRunTarget({...view,state}),null);
  for (const stopReason of ['disposed','parent','user']) {
    const pending = {...view,state:'interrupted',stage:'S5',stopReason,decision:{next_action:'await_receipt'}};
    assert.deepEqual(operations.qualityRunTarget(pending),
      stopReason==='user' ? null : {plan:view.plan,run:view.run});
    assert.equal(operations.qualityRunTarget({...pending,decision:{next_action:'dispatch'}}),null);
  }
  assert.equal(operations.qualityRunTarget({...view,serviceBlock:{tool:'pipeline_run'}}),null);
  assert.equal(operations.qualityRunTarget(view,{stage:'S5',state:'waiting_user'}),null);
});


test('a helper waiting only for messages can yield to parent recovery, including after replay', async () => {
  const {productionProjection} = await import('../production/projection.mjs');
  const child = {inbox:{nextTurn:[],nextStep:[]}};
  let state = productionProjection.init({origin:'subagent',cwd:'/workspace'});
  let seq = 0;
  const event = (type,data) => {
    state = productionProjection.apply(state,{type,data,seq:++seq,time:seq});
    state = productionProjection.stateSchema.parse(state);
  };
  const waiting = () => operations.waitingOnlyForMessages(child,state);
  assert.equal(waiting(),false);
  event('tool/call',{callId:'w',name:'wait_agent',arguments:'{}'});
  assert.equal(waiting(),true);
  assert.equal(operations.waitingOnlyForMessages(child,{...state,view:{pendingCaptures:[{run:'active'}]}}),false);
  child.inbox.nextTurn.push({text:'work'});
  assert.equal(waiting(),false);
  child.inbox.nextTurn.pop();
  event('tool/call',{callId:'b',name:'bash',arguments:'{}'});
  assert.equal(waiting(),false);
  event('tool/result',{message:{toolCallId:'b',content:[]}});
  assert.equal(waiting(),true);
  event('tool/result',{message:{toolCallId:'w',content:[]}});
  assert.equal(waiting(),false);
});


test('S1 recovery after Host replacement preserves explicit stops and review gates', () => {
  const view={active:true,stage:'S1',state:'needs_plan_revision'};
  assert.equal(operations.permitsProductionRecovery({},view),false);
  assert.equal(operations.permitsProductionRecovery({},view,'host-reload'),true);
  assert.equal(operations.permitsProductionRecovery({suspended:true},view,'host-reload'),false);
  assert.equal(operations.permitsProductionRecovery({}, {...view,review:{state:'paused'}},'host-reload'),false);
});
