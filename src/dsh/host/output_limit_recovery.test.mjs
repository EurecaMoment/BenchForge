import test from 'node:test';
import assert from 'node:assert/strict';
import {outputLimitProjection, createOutputLimitRecovery} from './output_limit_recovery.mjs';

function sessionHarness() {
  let state = outputLimitProjection.init({});
  let seq = 0;
  const session = {id: 'session-1'};
  const projection = {stateOf: () => state};
  const apply = (type, data) => {
    state = outputLimitProjection.apply(state, {type, data, seq: ++seq});
  };
  return {session, projection, apply, state: () => state};
}

test('resumes any idle session after output limit and deduplicates the same stop', () => {
  const h = sessionHarness();
  h.apply('turn/start', {turn: 1});
  h.apply('turn/end', {turn: 1, reason: {kind: 'max-tokens'}});
  const sent = [];
  const agent = {id: h.session.id, session: h.session, status: 'idle', inbox: {nextTurn: [], nextStep: []},
    followup: message => sent.push(message)};
  const recovery = createOutputLimitRecovery({projection: h.projection, createMessage: value => value});
  assert.equal(recovery.recover(agent), true);
  assert.equal(recovery.recover(agent), false);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].source.attempt, 1);
});

test('preserves queued user work and bounds repeated truncation recovery', () => {
  const h = sessionHarness();
  h.apply('turn/start', {turn: 1});
  h.apply('turn/end', {turn: 1, reason: {kind: 'max-tokens'}});
  const sent = [];
  const agent = {id: h.session.id, session: h.session, status: 'idle', inbox: {nextTurn: [], nextStep: []},
    followup: message => sent.push(message)};
  const recovery = createOutputLimitRecovery({projection: h.projection, createMessage: value => value, maxRecoveries: 1});
  agent.inbox.nextTurn.push({});
  assert.equal(recovery.recover(agent), false);
  agent.inbox.nextTurn.length = 0;
  assert.equal(recovery.recover(agent), true);
  h.apply('user/message', {source: {kind: 'dsh/output-limit-continue', attempt: 1, stopSeq: h.state().stopSeq}});
  h.apply('turn/start', {turn: 2});
  h.apply('turn/end', {turn: 2, reason: {kind: 'max-tokens'}});
  assert.equal(recovery.recover(agent), false);
  assert.equal(sent.length, 1);
});


test('a newly saved draft resets repeated truncation recovery', () => {
  const h = sessionHarness(), sent = [];
  const agent = {id:h.session.id,session:h.session,status:'idle',followup:message=>sent.push(message)};
  const recovery = createOutputLimitRecovery({projection:h.projection,createMessage:value=>value,maxRecoveries:1});
  h.apply('turn/end',{turn:1,reason:{kind:'max-tokens'}});
  assert.equal(recovery.recover(agent),true);
  h.apply('user/message',sent[0]);
  h.apply('turn/start',{turn:2});
  h.apply('tool/call',{name:'write',callId:'draft',arguments:JSON.stringify({path:'tasks/scene.py',content:'draft'})});
  h.apply('tool/result',{message:{toolCallId:'draft',content:[]}});
  h.apply('turn/end',{turn:2,reason:{kind:'max-tokens'}});
  assert.equal(recovery.recover(agent),true);
  assert.equal(sent[1].source.attempt,1);
});


test('scene recovery progress requires changed native evidence instead of local scripts',()=>{
  const h=sessionHarness();
  const call=(id,name,args,receipt)=>{
    h.apply('tool/call',{callId:id,name,arguments:JSON.stringify(args)});
    h.apply('tool/result',{message:{toolCallId:id,content:[{type:'text',text:JSON.stringify(receipt)}]}});
  };
  call('file','write',{path:'tasks/scene.js',content:'export default 1'},null);
  assert.ok(h.state().progressSeq);
  assert.equal(h.state().receiptProgressSeq,undefined);
  call('code','benchforge_task_code',{code:'print(1)'},{stdout:'1'});
  assert.equal(h.state().receiptProgressSeq,undefined);
  call('layout','benchforge_layout',{}, {task_id:'layout-1',state:'SUCCEEDED'});
  const first=h.state().receiptProgressSeq;
  assert.ok(first);
  call('read','benchforge_layout',{}, {task_id:'layout-1',state:'SUCCEEDED'});
  assert.equal(h.state().receiptProgressSeq,first);
  call('native','benchforge_scene_status',{}, {task_id:'scene-1',revision:2,state:'SUCCEEDED'});
  assert.ok(h.state().receiptProgressSeq>first);
});


test('a retired production domain failure resumes the same owner once and respects the recovery boundary',()=>{
  const h=sessionHarness(),sent=[];
  const agent={id:h.session.id,session:h.session,status:'idle',inbox:{nextTurn:[],nextStep:[]},followup:message=>sent.push(message)};
  const recovery=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value,maxRecoveries:1});
  h.apply('turn/end',{turn:1,reason:{kind:'error',error:{code:'UNKNOWN',message:"domain 'benchforge_production' is closed"}}});
  assert.equal(h.state().stopReason,'host-reload');
  assert.equal(recovery.recover(agent),true);
  assert.equal(recovery.recover(agent),false);
  h.apply('user/message',sent[0]);
  h.apply('turn/start',{turn:2});
  h.apply('turn/end',{turn:2,reason:{kind:'error',error:{code:'UNKNOWN',message:"domain 'benchforge_production' is closed"}}});
  assert.equal(recovery.recover(agent),false);
  assert.equal(sent.length,1);
});

test('host reload recovery preserves user pause and does not retry unrelated domain failures',()=>{
  const h=sessionHarness(),sent=[];
  const agent={id:h.session.id,session:h.session,status:'idle',followup:message=>sent.push(message)};
  h.apply('turn/end',{turn:1,reason:{kind:'error',error:{message:"domain 'benchforge_production' is closed"}}});
  const paused=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value,canRecoverTransport:()=>false});
  assert.equal(paused.recover(agent),false);
  h.apply('turn/end',{turn:2,reason:{kind:'error',error:{message:"domain 'other' is closed"}}});
  const recovery=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value});
  assert.equal(recovery.recover(agent),false);
  assert.equal(sent.length,0);
});


test('host reload does not strand an idle original owner with a retained next-step dispatch',()=>{
  const h=sessionHarness(),sent=[],dispatch={source:{kind:'benchforge/s2-dispatch',batchKey:'original-batch'}};
  const agent={id:h.session.id,session:h.session,status:'idle',inbox:{nextTurn:[],nextStep:[dispatch]},followup:message=>sent.push(message)};
  h.apply('turn/end',{turn:1,reason:{kind:'error',error:{message:"domain 'benchforge_production' is closed"}}});
  const recovery=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value});
  assert.equal(recovery.recover(agent),true);
  assert.deepEqual(agent.inbox.nextStep,[dispatch]);
  assert.equal(sent.length,1);
  assert.equal(recovery.recover(agent),false);
  agent.inbox.nextTurn.push({source:{kind:'user'}});
  h.apply('turn/end',{turn:2,reason:{kind:'error',error:{message:"domain 'benchforge_production' is closed"}}});
  assert.equal(recovery.recover(agent),false);
});

test('transport recovery wakes retained next-step results and preserves explicit pause and next-turn user work',()=>{
  const h=sessionHarness(),sent=[],dispatch={source:{kind:'benchforge/capture-watch',noticeKey:'capture-one'}};
  const agent={id:h.session.id,session:h.session,status:'idle',inbox:{nextTurn:[],nextStep:[dispatch]},
    followup:message=>sent.push(message)};
  h.apply('turn/end',{turn:1,reason:{kind:'error',error:{code:'TIMEOUT',message:'upstream timed out'}}});
  const paused=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value,canRecoverTransport:()=>false});
  assert.equal(paused.recover(agent),false);
  const recovery=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value});
  agent.inbox.nextTurn.push({source:{kind:'user'}});
  assert.equal(recovery.recover(agent),false);
  agent.inbox.nextTurn=[];
  assert.equal(recovery.recover(agent),true);
  assert.deepEqual(agent.inbox.nextStep,[dispatch]);
  assert.equal(sent.length,1);
  assert.equal(recovery.recover(agent),false);
});


test('a stale Host service context resumes only the original interrupted step', () => {
  const h=sessionHarness(),sent=[];
  const agent={id:h.session.id,session:h.session,status:'idle',followup:message=>sent.push(message)};
  const recovery=createOutputLimitRecovery({projection:h.projection,createMessage:value=>value,
    canRecover:(_agent, reason)=>reason==='host-reload'});
  h.apply('turn/end',{turn:1,reason:{kind:'error',error:{code:'UNKNOWN',
    message:'cannot get required service "agents" in inactive context'}}});
  assert.equal(recovery.recover(agent),true);
  assert.equal(recovery.recover(agent),false);
  assert.equal(sent.length,1);
});
