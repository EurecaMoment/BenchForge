import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {setImmediate as nextTick} from 'node:timers/promises';
import {createStageReviewReader} from '../../../production/reviews.mjs';
import {createCaptureContinuation} from './continuation.mjs';
import {captureContinuations,createCaptureHistory,repeatedRepairFailure} from './continuation_state.mjs';
import {repairEvidence,repairImageContent} from './repair_evidence.mjs';
import {trackCaptureSubmission} from './submission.mjs';
import {pendingCapture} from './quality_review.mjs';

test('post-delivery scene inspection cannot reopen an old capture but a fresh submission is still reviewed',()=>{
  const events=[{seq:1,type:'turn/start',data:{turn:1}}];
  const invoke=(name,id,args,value)=>{
    events.push({seq:events.length+1,type:'tool/call',data:{name,callId:id,arguments:JSON.stringify(args)}});
    events.push({seq:events.length+1,type:'tool/result',data:{message:{source:{callId:id},content:[{type:'text',text:value}]}}});
  };
  invoke('benchforge_capture','old',{},'{"run_id":"sf_old"}');
  invoke('benchforge_scene_status','inspect',{run_id:'sf_old'},'{}');
  assert.equal(pendingCapture(events,1,3),undefined);
  invoke('benchforge_capture','bad',{},'truncated');
  assert.equal(pendingCapture(events,1,3),undefined);
  invoke('benchforge_capture','new',{},'{"run_id":"sf_new"}');
  assert.equal(pendingCapture(events,1,3).runId,'sf_new');
});

test('capture history distinguishes a ready preflight from truncated production completion',()=>{
  const events=[];
  function receipt(name,result,args={},truncated=false) {
    const callId='tool-'+events.length;
    events.push({seq:events.length+1,type:'tool/call',data:{name,callId,arguments:JSON.stringify(args)}});
    events.push({seq:events.length+1,type:'tool/result',data:{meta:{benchforgeReceipt:result},
      message:{source:{callId},content:[{type:'text',text:truncated?'truncated':JSON.stringify(result)}]}}});
  }
  const plan={plan:'/work/plan.json',production_contract:'benchforge.production-stages/v1',state:'planned'};
  receipt('benchforge_pipeline_plan',plan);
  receipt('benchforge_pipeline_run',{state:'completed',run:'/work/run',preflight_only:true});
  assert.equal(captureContinuations(events,'/work').completed,false);
  receipt('benchforge_pipeline_run',{state:'waiting_user',run:'run'},{plan:'plan.json'});
  receipt('benchforge_pipeline_status',{state:'completed',run:'/work/other'});
  assert.equal(captureContinuations(events,'/work').completed,false);
  receipt('benchforge_pipeline_status',{state:'completed',run:'/work/run'},{},true);
  const boundary=captureContinuations(events,'/work').completedSeq;
  assert.equal(boundary,events.at(-1).seq);
  receipt('benchforge_pipeline_status',{state:'completed',run:'/work/run'});
  receipt('benchforge_pipeline_plan',{...plan,plan:'/work/draft',review_revision:{kind:'new_task'}});
  assert.equal(captureContinuations(events,'/work').completedSeq,boundary);
  receipt('benchforge_pipeline_plan',plan);
  assert.equal(captureContinuations(events,'/work').completed,true);
});
import {captureNotice} from './notice.mjs';
import {createDeliveryReview} from './quality_review.mjs';
import {currentAccessScope, runWithAccessScope} from '../../../access/context.mjs';
import {createProductionLifecycle} from '../../../production/lifecycle.mjs';

/** Construct a final failed observation result with scenario quality diagnostics, allowing specification of the run and specific issues. */
const failure = (run='sf_scene', issue='dog_go2 has no recognizable asset', scene='apartment') => ({
  run_id:run,state:'FAILED_FINAL',terminal:true,tasks:[{id:run+'.scene0',state:'FAILED_FINAL',unit:{revision:0},
    failure:{next_action:'repair_complete_program_and_resubmit',scene_review:{passed:false,issues:[issue],
      production_acceptance:{passed:false,enforced:true,scene_id:scene}}},result:{directory:'/artifacts/'+run+'.scene0/revision_0'}}],
});
const running = {run_id:'sf_scene',state:'RUNNING',terminal:false,tasks:[]};
/** Create controllable event history, persistent continuation tables, and collection services to gather notifications, requests, and errors. */
function harness({read=async()=>failure(),data=new Map(),events=[],artifacts='/artifacts',review=()=>null,readOwner,deliverMessage,canObserve,observeRetained,advanceTrajectory,retryService}={}) {
  const sent=[],errors=[],requests=[],abort=new AbortController();
  let seq=events.at(-1)?.seq||0;
  /** Add native events to the test history, assigning sequential numbers and deterministic timestamps. */
  const append=(type,values)=>{const event={type,seq:++seq,time:seq*1000,data:values};events.push(event);return event;};
  /** Record a collection business receipt using standard tool call and result events. */
  const call=(name,value)=>{
    const callId='call-'+seq;
    append('tool/call',{name,callId,arguments:'{}'});
    append('tool/result',{message:{source:{callId},toolCallId:callId,content:[{type:'text',text:JSON.stringify(value)}]}});
  };
  const agent={id:'session-owner',status:'idle',session:{header:{cwd:'/workspace'},/** Return the fixture’s current native history for incremental reduction of continuation context. */ snapshotEvents:()=>events},
    inbox:{nextStep:[],nextTurn:[]},/** Record the guidance message received by the current step and add it to the test inbox. */ steer:message=>{sent.push(message);agent.inbox.nextStep.push(message);},
    /** Log the follow-up message received in the next round and add it to the test inbox. */
    followup:message=>{sent.push(message);agent.inbox.nextTurn.push(message);}};
  /** Write pending notifications to the native user message history, then clear the test inbox. */
  const consume=()=>{
    for(const message of [...agent.inbox.nextStep,...agent.inbox.nextTurn]) append('user/message',message);
    agent.inbox.nextStep=[];agent.inbox.nextTurn=[];
  };
  const table={/** Read in-memory records or mock services by test key. */ get:key=>data.get(key),/** Return all records in the test memory table for recovery and traversal logic. */ entries:()=>data.entries(),/** Save copies of test records to simulate persistent writes and prevent reference sharing. */ put:async(key,value)=>{data.set(key,structuredClone(value));},
    /** Modify persisted records via the update function and save a copy, simulating an atomic table update. */
    update:async(key,fn)=>{const value=fn(data.get(key));data.set(key,structuredClone(value));return value;}};
  const runtime=createCaptureContinuation({table,artifacts,signal:abort.signal,readReview:review,canObserve,observeRetained,advanceTrajectory,retryService,
    /** Collect collection service routes and parameters, then pass them to the controllable reader provided by the test. */
    read:async(route,args,signal)=>{requests.push({route,args});return read(route,args,signal);},
    /** Return a test Agent holding collection tasks, simulating native recovery after reload. */
    resolveAgent:async()=>agent,readOwner,deliverMessage,/** Preserve the test message structure to facilitate assertions on actual delivered content. */ createMessage:value=>value,/** Collect background continuation errors to allow tests to confirm no exceptions were missed at the end. */ onError:error=>errors.push(error),/** Immediately complete the test backoff wait so that fault retries do not require real timing. */ delay:async()=>{}});
  /** Write native turn start and production plan receipts to establish the production task for continuation. */
  const plan=()=>{append('turn/start',{turn:1});call('benchforge_pipeline_plan',{production_contract:'benchforge.production-stages/v1',state:'planned'});};
  /** Write a collection submission receipt for the specified run, simulating successful task initiation by the model. */
  const capture=(run='sf_scene')=>call('benchforge_capture',{run_id:run,task_id:run+'.scene0',state:'submitted'});
  /** Trigger pre-shutdown collection coordination using the fixture cancellation signal. */
  const stop=()=>runtime.stopping({agent,signal:abort.signal});
  return {runtime,agent,append,call,consume,plan,capture,stop,sent,requests,data,events,errors,abort,
    /** Cancel and wait for background observations to exit, then assert no unhandled continuation exceptions. */
    dispose:async()=>{abort.abort();await runtime.dispose();assert.deepEqual(errors,[]);}};
}

test('failure after the model final response wakes the same idle conversation without a wait tool',/** Verify the specific boundaries of capture background observation, state recovery, and notification delivery in this use case, completing preparation, invocation, and result assertions. Use case: failure after the model final response wakes the same idle conversation without a wait tool. */ async()=>{
  const terminal=Promise.withResolvers();let reads=0;
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async()=>++reads===1?running:terminal.promise});h.plan();h.capture();
  await h.runtime.reconcile(h.agent);
  await h.stop();
  h.append('turn/end',{turn:1,reason:{kind:'completed'}});
  assert.equal(h.sent.length,0);
  terminal.resolve(failure());await h.runtime.settled();
  assert.equal(h.sent.length,1);assert.equal(h.agent.inbox.nextTurn.length,1);
  assert.match(h.sent[0].content[0].text,/dog_go2 has no recognizable asset/);
  assert.match(h.sent[0].content[0].text,/Retain original hard requirements/);
  assert.deepEqual(h.requests.map(row=>row.route),['/observe','/wait']);
  await h.dispose();
});

test('concurrent registrations observe one run once and preserve independent runs',/** Verify the specific boundaries of capture background observation, state recovery, and notification delivery in this use case, completing preparation, invocation, and result assertions. Use case: concurrent registrations observe one run once and preserve independent runs. */ async()=>{
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async(_route,args)=>failure(args.run_id)});
  await Promise.all(Array.from({length:8},()=>h.runtime.register(h.agent,{run_id:'sf_scene'})));
  await h.runtime.settled();
  assert.equal(h.requests.length,1);assert.equal(h.sent.length,1);
  await h.runtime.register(h.agent,{run_id:'sf_second'});await h.runtime.settled();
  assert.equal(h.sent.length,2);assert.equal(h.data.size,2);
  await h.dispose();
});

test('a rejected eleventh capture stops older prompts for the same frozen scene',async t=>{
  const budget={scene_id:'apartment',scene_design_id:'design',scene_key:'frozen-one',used:81,limit:10,remaining:0,
    evidence:[{task_id:'sf_historical.scene0',revision:0,token:'old-token',captured:true,accepted:true}]};
  const code='S2_CAPTURE_BUDGET_EXHAUSTED';
  const rejection={code,issues:[{code,capture_budget:budget}]};
  const h=harness({read:async(_route,{run_id})=>{
    const raw=failure(run_id);
    raw.tasks[0].capture_scene_key=run_id==='sf_scene'?'frozen-one':'frozen-two';
    return raw;
  }});
  t.after(()=>h.dispose());h.plan();h.capture();
  await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.append('tool/ptc-dispatch',{name:'benchforge_capture',subCallId:'blocked',isError:true,
    content:[{type:'text',text:'Error: '+JSON.stringify(rejection)}]});
  assert.deepEqual(h.runtime.currentBudget(h.agent),budget);
  await h.stop();await h.runtime.reconcile(h.agent);await h.runtime.settled();
  assert.equal(h.sent.length,1);

  h.capture('sf_independent');
  await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  assert.equal(h.runtime.currentBudget(h.agent),undefined);
  await h.stop();
  assert.equal(h.sent.at(-1).source.kind,'benchforge/capture-continuation');
  assert.match(h.sent.at(-1).content[0].text,/sf_independent/);
});

test('delivery review uses retained evidence after the matching scene is exhausted',async t=>{
  const code='S2_CAPTURE_BUDGET_EXHAUSTED';
  const capture_budget={scene_id:'apartment',scene_key:'frozen-one',used:10,limit:10,remaining:0,evidence:[]};
  const h=harness();t.after(()=>h.dispose());h.plan();h.capture();
  h.append('tool/ptc-dispatch',{name:'benchforge_capture',subCallId:'refused',isError:true,
    content:[{type:'text',text:'Error: '+JSON.stringify({code,capture_budget})}]});
  const task={id:'sf_scene.scene0',state:'SUCCEEDED',capture_scene_key:'frozen-one',unit:{intent:{},revision:0},
    result:{operation:'capture_only',directory:'/artifacts/sf_scene.scene0/revision_0',report:{status:'captured'}}};
  const review=createDeliveryReview({api:async()=>({tasks:[task]}),createMessage:value=>value});
  await review({agent:h.agent,turn:1,signal:h.abort.signal});
  assert.match(h.sent.at(-1).content[0].text,/capture budget.*exhausted/);
  assert.doesNotMatch(h.sent.at(-1).content[0].text,/submit one revised capture/);
  task.capture_scene_key='frozen-two';
  await review({agent:h.agent,turn:1,signal:h.abort.signal});
  assert.match(h.sent.at(-1).content[0].text,/submit one revised capture/);
});

test('delivery review uses the capture owner even when a parent wakes the worker', async t => {
  const h = harness();
  t.after(() => h.dispose());
  h.plan();
  h.capture();
  const scope = {session_id: h.agent.id, root_path: h.agent.session.header.cwd};
  const checked = [];
  let denied = true;
  const review = createDeliveryReview({
    scopeForHeader: async header => {
      assert.equal(header, h.agent.session.header);
      return scope;
    },
    api: async (route, args) => {
      checked.push([route, args, currentAccessScope()]);
      if (denied) throw Object.assign(new Error('Run is unavailable'), {status: 403});
      return failure();
    },
    createMessage: value => value,
  });
  const input = {agent: h.agent, turn: 1, signal: h.abort.signal};
  await runWithAccessScope({session_id: 'parent'}, async () => {
    await review(input);
    assert.equal(currentAccessScope().session_id, 'parent');
    denied = false;
    await review(input);
  });
  assert.deepEqual(checked, Array(2).fill(['/inspect', {run_id: 'sf_scene'}, scope]));
  assert.equal(h.sent.length, 0);
});

const layout = (run, state='RUNNING') => ({run_id:run,state,terminal:state!=='RUNNING',
  tasks:[{id:run+'.scene0',state,workflow:'layout'}]});

test('production stops while an explicit owned layout wait is live and resumes normal limits after it settles',async t=>{
  const terminal=Promise.withResolvers();
  const h=harness({read:()=>terminal.promise});h.plan();
  t.after(async()=>{terminal.resolve(layout('sf_layout','SUCCEEDED'));await h.dispose();});
  const view={active:true,pendingCaptures:[{run:'sf_layout',name:'Layout'}],turn:1,workflowTurn:1,state:'running',plan:'/workspace/plan.json',workspace:'/workspace',run:'',revision:1};
  const lifecycle=createProductionLifecycle({projection:{stateOf:()=>({view,notices:[],lastResponse:{seq:h.events.length,visible:false}})},
    table:{get:()=>undefined,put:()=>{}},createMessage:value=>value,hasPendingWait:h.runtime.hasPendingWait});
  t.after(()=>lifecycle.dispose());

  const wait=await h.runtime.wait(h.agent,'sf_layout',layout('sf_layout'));
  assert.equal(wait.watch.accepted,true);
  h.call('benchforge_wait',wait);
  await lifecycle.stopping({agent:h.agent,turn:1});
  assert.deepEqual(h.sent,[]);
  await lifecycle.stopping({agent:h.agent,turn:1});
  assert.deepEqual(h.sent,[]);
  terminal.resolve(layout('sf_layout','SUCCEEDED'));await h.runtime.settled();
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.capture.workflow,'layout');
  assert.equal(h.sent[0].source.capture.state,'SUCCEEDED');
  view.pendingCaptures=[];
  h.consume();
  for(let attempt=0;attempt<2;attempt++){
    h.append('assistant/message',{message:{content:[]}});
    await lifecycle.stopping({agent:h.agent,turn:2});h.consume();
  }
  h.append('assistant/message',{message:{content:[]}});
  await assert.rejects(lifecycle.stopping({agent:h.agent,turn:2}),{code:'BENCHFORGE_PRODUCTION_INCOMPLETE'});
});

test('explicit waits keep distinct outcomes across reload and cancellation',async t=>{
  const read=(_route,_args,signal)=>new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}));
  const h=harness({read});h.plan();
  await assert.rejects(h.runtime.wait(h.agent,'sf_foreign',layout('sf_other')),/identity/);
  assert.equal((await h.runtime.wait(h.agent,'sf_old',layout('sf_old','SUCCEEDED'))).watch,undefined);
  for(const run of ['sf_layout','sf_second','sf_cancelled'])
    h.call('benchforge_wait',await h.runtime.wait(h.agent,run,layout(run)));
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  assert.equal(h.runtime.hasPendingWait({...h.agent,id:'another-session'}),false);
  h.call('benchforge_cancel',{run_id:'sf_cancelled',cancel_requested:true});
  const outcomes=new Map([['sf_layout','SUCCEEDED'],['sf_second','FAILED_FINAL'],['sf_cancelled','CANCELED']]);
  await h.dispose();

  const next=harness({data:h.data,events:h.events,read:async(_route,args)=>layout(args.run_id,outcomes.get(args.run_id))});
  t.after(()=>next.dispose());
  next.runtime.restore();
  await next.runtime.settled();
  assert.equal(next.runtime.hasPendingWait(next.agent),false);
  assert.deepEqual(next.sent.map(message=>message.source.capture.state).sort(),['FAILED_FINAL','SUCCEEDED']);
  next.consume();
  next.runtime.restore();await next.runtime.settled();
  assert.equal(next.sent.length,2);
});

test('capture reconciliation and stopping can be cancelled during a stalled backend read',/** Verify the specific boundaries of capture background observation, state recovery, and notification delivery in this use case, completing preparation, invocation, and result assertions. Use case: capture reconciliation and stopping can be cancelled during a stalled backend read. */ async t=>{
  const reader=createStageReviewReader({/** Provide service responses for use case control, covering normal returns, timeouts, and cancellation read boundaries. */ service:()=>new Promise(()=>{})});
  const h=harness({review:reader.latest});h.plan();h.capture();
  t.after(()=>h.dispose());
  for(const operation of ['reconcile','stopping']){
    const controller=new AbortController();
    const pending=operation==='reconcile'?h.runtime.reconcile(h.agent,{signal:controller.signal}):
      h.runtime.stopping({agent:h.agent,signal:controller.signal});
    const rejected=assert.rejects(pending,{name:'AbortError'});
    await nextTick();controller.abort();await rejected;
    assert.equal(h.requests.length,0);assert.equal(h.sent.length,0);assert.equal(h.data.size,0);
  }
});

test('a review read delayed past cancellation, completion or a new task cannot deliver an old capture',/** Verify the specific boundaries of capture background observation, state recovery, and notification delivery in this use case, completing preparation, invocation, and result assertions. Use case: a review read delayed past cancellation, completion or a new task cannot deliver an old capture. */ async()=>{
  for(const change of ['cancel','complete','new-task']){
    const entered=Promise.withResolvers(),released=Promise.withResolvers();let reads=0;
    const h=harness({/** Provide a controllable review state for this use case and allow concurrent changes at the read boundary. */ review:async()=>{if(++reads===3){entered.resolve();await released.promise;}return null;}});
    h.plan();h.capture();
    try{
      await h.runtime.reconcile(h.agent);await entered.promise;
      if(change==='cancel')h.append('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
      else if(change==='complete')h.call('benchforge_pipeline_run',{state:'completed'});
      else h.call('benchforge_pipeline_plan',{production_contract:'benchforge.production-stages/v1',plan:'/workspace/new.json',review_revision:{kind:'new_task'}});
      released.resolve();await h.runtime.settled();assert.equal(h.sent.length,0,change);
    }finally{released.resolve();await h.dispose();}
  }
});

test('host reload restores an unfinished wait; consumed notices do not replay',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: host reload restores an unfinished wait; consumed notices do not replay. */ async()=>{
  const entered=Promise.withResolvers();
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:(_route,_args,signal)=>new Promise((resolve,reject)=>{
    entered.resolve();signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
  })});h.plan();h.capture();await h.runtime.reconcile(h.agent);await entered.promise;
  await h.dispose();
  const next=harness({data:h.data,events:h.events});next.runtime.restore();await next.runtime.settled();
  assert.equal(next.sent.length,1);next.consume();await next.dispose();
  const restored=harness({data:next.data,events:next.events});restored.runtime.restore();await restored.runtime.settled();
  assert.equal(restored.sent.length,0);assert.equal(restored.requests.length,0);await restored.dispose();
});

test('failed repair notification identifies the preserved baseline across runs',async()=>{
  const observation=failure();
  const base={task_id:'sf_previous.scene0',revision:2,token:'a'};
  observation.tasks[0].failure.scene_review.repair_progress={decision:'rollback',round:4,
    next_base:base,baseline:base,candidate:{task_id:'sf_scene.scene0',revision:0,token:'b'},findings:[]};
  const h=harness({read:async()=>observation});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();
  assert.match(h.sent[0].content[0].text,/"next_base":\{"task_id":"sf_previous.scene0","revision":2/);
  await h.dispose();
});

test('failed scene media comes from scoped evidence and retains the exact before/after revisions',async()=>{
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'scene-repair-evidence-'));
  try {
    const image=path.join(root,'view_4.png');
    await fs.writeFile(image,Buffer.from('89504e470d0a1a0a','hex'));
    const base={task_id:'sf_base.scene0',revision:2,token:'base'};
    const progress={baseline:base,next_base:base,decision:'rollback',round:4,
      findings:[{kind:'regressed',after_view:'view_4.png',before_view:'view_1.png'}]};
    const task={id:'sf_current.scene0',revision:0,failure:{scene_review:{passed:false,repair_progress:progress}}};
    const evidence=repairEvidence(task);
    assert.deepEqual(evidence.program,{task_id:base.task_id,revision:2,file:'program.json'});
    const scope={session_id:'owner'};
    const ctx={llm:{resolveModelInfo:async()=>({inputModalities:['image']})},
      attachments:{saveImage:async({data})=>({size:data.length})}};
    const agent={ctx:{get:key=>ctx[key]},session:{requestHeader:()=>({config:{model:'vision',provider:'local'}})},options:{}};
    const requests=[];
    const blocks=await repairImageContent([task],agent,new AbortController().signal,{
      access:{scope:()=>scope},service:async(route,args,signal,options)=>{
        assert.equal(route,'/evidence');assert.equal(options.scope,scope);requests.push(args);return {image_path:image};
      }});
    assert.deepEqual(requests.map(x=>x.file),['capture/view_4.png','capture/view_1.png']);
    assert.deepEqual(requests.map(x=>x.revision),[0,2]);
    assert.deepEqual(blocks.map(x=>x.type),['text','image','text','image']);
    assert.equal(repairEvidence({state:'SUCCEEDED'}),undefined);
  } finally {await fs.rm(root,{recursive:true,force:true});}
});

test('consecutive failures are compared per scene and by the retained evidence, not reviewer wording',()=>{
  const base={task_id:'sf_origin.scene0',revision:0,token:'frozen'};
  const sample=(round,token,description)=>({tasks:[{
    failure:{scene_review:{repair_progress:{decision:'rollback',round,next_base:{...base,token}}}},
    diagnostics:[{issues:[description]}]}]});
  assert.equal(repeatedRepairFailure(sample(3,'a','placement'),sample(4,'a','contact')),true);
  assert.equal(repeatedRepairFailure(sample(3,'a','placement'),sample(4,'b','contact')),false);
  assert.equal(repeatedRepairFailure(sample(3,'a','placement'),sample(5,'a','contact')),false);
});

test('a transport failure offers only the original failed task for retry, without repair feedback',async()=>{
  const terminal=Promise.withResolvers();
  const h=harness({read:()=>terminal.promise});h.plan();h.capture('sf_original');
  await h.runtime.reconcile(h.agent);
  assert.equal(h.runtime.waitingForCapture(h.agent),true);
  terminal.resolve({run_id:'sf_original',state:'FAILED_FINAL',terminal:true,tasks:[
    {id:'sf_original.scene0',state:'FAILED_FINAL',phase:'capture',failure:{stage:'capture_execution',error:'OperationalError'}},
  ]});
  await h.runtime.settled();
  const message=h.sent[0].content[0].text;
  assert.match(message,/"recovery":\{"tool":"benchforge_retry","arguments":\{"task_id":"sf_original.scene0"\}\}/);
  assert.doesNotMatch(message,/This collection acceptance failed | Batch pre-check /);
  assert.equal(h.runtime.waitingForCapture(h.agent),false);
  await h.dispose();
});

test('a review deadline in a turn hook preserves the turn and the original capture',async()=>{
  let offline=true;
  const h=harness({review:()=>{if(offline)throw new DOMException('review deadline','TimeoutError');return null;}});
  h.plan();h.capture();
  await h.runtime.reconcile(h.agent);
  await h.stop();
  assert.equal(h.sent.length,0);
  offline=false;
  await h.runtime.reconcile(h.agent);await h.runtime.settled();
  assert.equal(h.sent.length,1);
  await h.dispose();
});

test('a background review outage keeps the same observer and honors a newly paused review',async()=>{
  let reads=0;
  const h=harness({review:()=>{
    if(++reads===1)throw Object.assign(new Error('review unavailable'),{code:'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'});
    return {state:'paused'};
  }});
  await h.runtime.register(h.agent,{run_id:'sf_scene'});
  await h.runtime.settled();
  assert.equal(reads,2);assert.equal(h.sent.length,0);assert.equal(h.requests.length,0);
  assert.equal(h.runtime.records(h.agent.id)[0].state,'paused');await h.dispose();
});

test('a notice lost before log commit is redelivered after restart',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: a notice lost before log commit is redelivered after restart. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();await h.dispose();
  const next=harness({data:h.data,events:h.events});next.runtime.restore();await next.runtime.settled();
  assert.equal(next.sent.length,1);await next.dispose();
});

test('reload during an unfinished repair resumes once after the original notice was consumed',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: reload during an unfinished repair resumes once after the original notice was consumed. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.append('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});await h.dispose();
  const next=harness({data:h.data,events:h.events});next.runtime.restore();await next.runtime.settled();
  assert.equal(next.sent.length,1);assert.match(next.sent[0].source.noticeKey,/:disposal:/);
  assert.equal(next.requests.length,0);next.consume();await next.dispose();
  const again=harness({data:next.data,events:next.events});again.runtime.restore();await again.runtime.settled();
  assert.equal(again.sent.length,0);await again.dispose();
});

test('explicit cancellation and a paused review park results until authorized continuation',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: explicit cancellation and a paused review park results until authorized continuation. */ async()=>{
  let state='paused';
  const h=harness({/** Provide a controllable review state for this use case and allow concurrent changes at the read boundary. */ review:()=>({state})});h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();
  assert.equal(h.sent.length,0);assert.equal(h.runtime.records(h.agent.id)[0].state,'paused');
  state='elapsed';h.append('turn/start',{turn:2});h.append('user/message',{source:{kind:'benchforge/production-resume'}});
  await h.runtime.reconcile(h.agent);await h.runtime.settled();assert.equal(h.sent.length,1);await h.dispose();
  const cancelled=harness();cancelled.plan();cancelled.capture();
  cancelled.append('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
  await cancelled.runtime.reconcile(cancelled.agent);assert.equal(cancelled.requests.length,0);await cancelled.dispose();
});

test('final text does not discharge repair obligations; duplicate queued reminders are suppressed',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: final text does not discharge repair obligations; duplicate queued reminders are suppressed. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.append('assistant/message',{message:{content:[{type:'text',text:'I will fix this in the next step.'}]}});
  await h.stop();await h.stop();assert.equal(h.sent.length,2);
  h.consume();await h.stop();h.consume();await h.stop();
  assert.equal(h.runtime.records(h.agent.id)[0].state,'blocked');
  assert.match(h.sent.at(-1).content[0].text,/three consecutive finalizations/);
  h.consume();const count=h.sent.length;await h.stop();assert.equal(h.sent.length,count);
  await h.dispose();
});

test('pipeline completion releases capture obligations; unrelated follow-up is not restarted',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: pipeline completion releases capture obligations; unrelated follow-up is not restarted. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.call('benchforge_pipeline_run',{state:'completed'});await h.stop();assert.equal(h.sent.length,1);
  h.append('turn/start',{turn:2});h.append('assistant/message',{message:{content:[{type:'text',text:'Explain the workflow.'}]}});
  await h.stop();assert.equal(h.sent.length,1);await h.dispose();
});

test('shell activity cannot reset repeated final responses, including after host reload',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: shell activity cannot reset repeated final responses, including after host reload. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  await h.stop();h.consume();h.call('bash',{output:'go'});await h.stop();h.consume();await h.dispose();
  const next=harness({data:h.data,events:h.events});
  next.call('bash',{output:'true'});await next.stop();
  assert.equal(next.runtime.records(next.agent.id)[0].state,'blocked');
  assert.ok(next.sent.every(message=>message.content[0].text.length<1000));
  await next.dispose();
});

test('a newly submitted repair gets its own budget; active captures are never stopped',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: a newly submitted repair gets its own budget; active captures are never stopped. */ async()=>{
  const h=harness();h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  await h.stop();h.consume();await h.stop();h.consume();
  h.capture('sf_repaired');await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  await h.stop();assert.notEqual(h.runtime.records(h.agent.id).at(-1).state,'blocked');
  await h.dispose();
});

test('capture notices deduplicate and bound diagnostics while retaining evidence references',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: capture notices deduplicate and bound diagnostics while retaining evidence references. */ ()=>{
  const issues=Array.from({length:30},(_,i)=>`object_${i}: wrong support `+'x'.repeat(800));
  const records={scene_review_path:'/artifacts/review.json'};
  const value=captureNotice({run_id:'sf_scene',state:'FAILED_FINAL',tasks:[{id:'sf_scene.scene0',records,
    failure:{scene_review:{issues}},quality:{feedback:{issues}},diagnostics:[{issues}]}]});
  assert.equal(value.issue_count,30);assert.equal(value.issues.length,12);
  assert.ok(JSON.stringify(value).length<8000);assert.deepEqual(value.tasks[0].records,records);
  assert.deepEqual(value.detail,{tool:'benchforge_scene_status',run_id:'sf_scene',detail:true});
});

test('retrying a settled service task tracks its new attempt and receives one new result',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: retrying a settled service task tracks its new attempt and receives one new result. */ async()=>{
  const h=harness();await h.runtime.register(h.agent,{run_id:'sf_scene',call_id:'first'});await h.runtime.settled();h.consume();
  await h.runtime.register(h.agent,{run_id:'sf_scene',call_id:'retry',retry:true});await h.runtime.settled();
  assert.equal(h.sent.length,2);assert.notEqual(h.sent[0].source.noticeKey,h.sent[1].source.noticeKey);await h.dispose();
});

test('a background wait resumes an external retry without replaying a stale active observation',async t=>{
  const h=harness();t.after(()=>h.dispose());h.plan();h.capture();
  await h.runtime.register(h.agent,{run_id:'sf_scene',call_id:'first'});
  await h.runtime.settled();h.consume();
  const [{finished_at}] = h.runtime.records(h.agent.id);
  const stale = await h.runtime.wait(h.agent,'sf_scene',running,{observedAfter:finished_at-1});
  assert.equal(stale.watch.accepted,false);
  assert.equal(h.sent.length,1);

  const resumed = await h.runtime.wait(h.agent,'sf_scene',running,{observedAfter:finished_at+1});
  assert.equal(resumed.watch.accepted,true);
  assert.equal(resumed.state,'RUNNING');
  await h.runtime.settled();
  assert.equal(h.sent.length,2);
  assert.notEqual(h.sent[0].source.noticeKey,h.sent[1].source.noticeKey);
});

test('a retry supersedes an active observation without losing the new generation',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: a retry supersedes an active observation without losing the new generation. */ async()=>{
  const entered=Promise.withResolvers();let reads=0,aborted=false;
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async(_route,_args,signal)=>{
    if(++reads>1)return failure();
    entered.resolve();
    return new Promise((resolve,reject)=>signal.addEventListener('abort',()=>{aborted=true;reject(signal.reason);},{once:true}));
  }});
  await h.runtime.register(h.agent,{run_id:'sf_scene',call_id:'first'});await entered.promise;
  await h.runtime.register(h.agent,{run_id:'sf_scene',call_id:'retry',retry:true});await h.runtime.settled();
  assert.equal(aborted,true);assert.equal(reads,2);assert.equal(h.sent.length,1);
  assert.match(h.sent[0].source.noticeKey,/:retry:FAILED_FINAL$/);await h.dispose();
});

test('transient capture read failures keep one watcher and emit only the final service result',async t=>{
  const entered=Promise.withResolvers(), terminal=Promise.withResolvers();
  const temporary=[new DOMException('The operation was aborted due to timeout','TimeoutError'),
    Object.assign(new Error('Service unavailable'),{status:503}),
    new TypeError('fetch failed',{cause:{code:'UND_ERR_CONNECT_TIMEOUT'}}),
    new DOMException('The operation was aborted due to timeout','TimeoutError')];
  let reads=0,aborted=0;
  const h=harness({read:async(_route,_args,signal)=>{
    if (++reads===1) return running;
    if (temporary.length) throw temporary.shift();
    entered.resolve();
    signal.addEventListener('abort',()=>aborted++,{once:true});
    return terminal.promise;
  }});
  t.after(async()=>{terminal.resolve(failure());await h.dispose();});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);await entered.promise;
  const waits=await Promise.all(Array.from({length:6},()=>h.runtime.wait(h.agent,'sf_scene',running)));
  assert.ok(waits.every(wait=>wait.watch.accepted));
  await h.stop();
  assert.equal(aborted,0);assert.equal(h.sent.length,0);assert.equal(reads,6);
  assert.deepEqual(h.requests.map(request=>request.route),['/observe','/wait','/observe','/observe','/observe','/observe']);
  assert.equal(h.runtime.records(h.agent.id)[0].state,'watching');
  terminal.resolve(failure());await h.runtime.settled();
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.capture.state,'FAILED_FINAL');
  assert.match(h.sent[0].content[0].text,/dog_go2 has no recognizable asset/);
});

test('restore resumes a legacy observation timeout even after an automatic stop',async t=>{
  for (const state of ['observer_failed','delivered','blocked']) {
    const h=harness();t.after(()=>h.dispose());h.plan();h.capture();
    const context=captureContinuations(h.events);
    const generation=context.captures[0].call_id;
    const oldKey='capture:session-owner:sf_scene:'+generation+':observer_failed';
    h.data.set('session-owner:sf_scene',{owner:h.agent.id,run_id:'sf_scene',state,generation,
      submitted_at:1,task_seq:context.taskSeq,observation:running,error:'The operation was aborted due to timeout',
      notice_key:oldKey,blocker:state==='blocked' ? {kind:'execution'} : undefined});
    h.append('user/message',{source:{kind:'benchforge/capture-watch',noticeKey:oldKey,capture:{run_id:'sf_scene',state:'observer_failed'}}});
    h.runtime.restore();await h.runtime.settled();
    assert.equal(h.requests.length,1,state);
    assert.equal(h.sent.length,1,state);
    assert.equal(h.sent[0].source.capture.state,'FAILED_FINAL');
    assert.equal(h.runtime.records(h.agent.id)[0].error,undefined);
  }
});

test('observer errors are bounded; explicit recovery can deliver a distinct terminal result',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: observer errors are bounded; explicit recovery can deliver a distinct terminal result. */ async()=>{
  let available=false;
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async()=>{if(!available)throw Error('service temporarily unavailable');return failure();}});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();
  assert.equal(h.requests.length,3);assert.equal(h.sent.length,1);h.consume();
  for(let i=0;i<4;i++)await h.runtime.reconcile(h.agent);
  await h.runtime.settled();assert.equal(h.requests.length,3);
  available=true;await h.runtime.register(h.agent,{run_id:'sf_scene'},{resume:true});await h.runtime.settled();
  assert.equal(h.sent.length,2);assert.equal(h.requests.length,4);
  assert.match(h.sent[0].source.noticeKey,/:observer_failed$/);
  assert.match(h.sent[1].source.noticeKey,/:FAILED_FINAL$/);await h.dispose();
});

test('new production objectives do not inherit or wake old capture obligations',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: new production objectives do not inherit or wake old capture obligations. */ async()=>{
  const terminal=Promise.withResolvers(),entered=Promise.withResolvers();
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async()=>{entered.resolve();return terminal.promise;}});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);await entered.promise;
  h.call('benchforge_pipeline_plan',{production_contract:'benchforge.production-stages/v1',state:'planned',
    plan:'/workspace/new-plan.json',review_revision:{kind:'new_task'}});
  terminal.resolve(failure());await h.runtime.settled();await h.stop();
  assert.equal(h.sent.length,0);assert.equal(h.runtime.records(h.agent.id)[0].state,'settled');
  assert.equal(captureContinuations(h.events).captures.length,0);await h.dispose();
});

test('execution repairs retain ownership but a completed task is not resurrected on reload',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: execution repairs retain ownership but a completed task is not resurrected on reload. */ async()=>{
  const h=harness();h.plan();h.capture();
  const before=captureContinuations(h.events);
  h.call('benchforge_pipeline_plan',{production_contract:'benchforge.production-stages/v1',state:'planned',
    plan:'/workspace/repaired-plan.json',review_revision:{kind:'execution_repair'}});
  const repaired=captureContinuations(h.events);
  assert.equal(repaired.taskSeq,before.taskSeq);assert.deepEqual(repaired.captures,before.captures);
  await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.call('benchforge_pipeline_run',{production_contract:'benchforge.production-stages/v1',state:'completed'});
  await h.dispose();
  const next=harness({data:h.data,events:h.events});next.runtime.restore();await next.runtime.settled();
  assert.equal(next.sent.length,0);assert.equal(next.requests.length,0);await next.dispose();
});

test('checking an old stage does not complete production after a successful capture',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: checking an old stage does not complete production after a successful capture. */ async()=>{
  const h=harness({/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async()=>({run_id:'sf_scene',state:'SUCCEEDED',terminal:true,tasks:[]})});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);await h.runtime.settled();h.consume();
  h.call('benchforge_stage_review',{stage:'S1',state:'elapsed'});await h.stop();
  assert.equal(h.sent.length,2);h.consume();
  h.call('benchforge_pipeline_run',{state:'waiting_user',stage:'S2'});await h.stop();
  assert.equal(h.sent.length,2);await h.dispose();
});

test('a service submission retains its identity if durable tracking cannot be registered',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: a service submission retains its identity if durable tracking cannot be registered. */ async()=>{
  const exec={agent:{id:'owner'},callId:'capture-call'};
  const tracking={/** Simulate persistent registration failure and verify that committed capture receipts can still be returned and recovered. */ register:async()=>{throw Error('storage write failed');}};
  const submitted=await trackCaptureSubmission({state:'accepted',run_id:'sf_scene',task_id:'sf_scene.scene0'},'/capture',{},exec,tracking);
  assert.equal(submitted.run_id,'sf_scene');assert.equal(submitted.state,'submitted');
  assert.equal(submitted.submission_accepted,true);assert.equal(submitted.scene_acceptance,'pending');
  assert.equal(submitted.watch.accepted,false);assert.match(submitted.next,/do not submit a duplicate/);
  const retried=await trackCaptureSubmission({task_id:'sf_scene.scene0'},'/retry',{},exec,tracking);
  assert.equal(retried.run_id,'sf_scene');assert.equal(Object.hasOwn(retried,'state'),false);
  assert.deepEqual(JSON.parse(JSON.stringify(retried)),retried);
});

test('quality failure cannot masquerade as an external blocker; unchanged evidence can stop repeated repairs',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: quality failure cannot masquerade as an external blocker; unchanged evidence can stop repeated repairs. */ async()=>{
  const folder=await fs.mkdtemp(path.join(os.tmpdir(),'benchforge-continuation-'));
  const h=harness({artifacts:folder,/** Provide controllable capture service responses defined by this use case, simulating waits, final states, cancellations, or brief unavailability. */ read:async(_route,args)=>failure(args.run_id)});
  try {
    for(const run of ['sf_first','sf_second']) {
      await fs.mkdir(path.join(folder,run+'.scene0','revision_0'),{recursive:true});
      await fs.writeFile(path.join(folder,run+'.scene0','revision_0','scene_review.json'),'{}');
      await h.runtime.register(h.agent,{run_id:run,submitted_at:run==='sf_first'?100:200});await h.runtime.settled();
    }
    const args={run_id:'sf_second',kind:'external',reason:'The dog is still missing its articulated geometry.',
      missing_condition:'Need a recognizable imported robot with all legs.',evidence:[path.join(folder,'sf_second.scene0/revision_0/scene_review.json')]};
    await assert.rejects(h.runtime.block(h.agent,args),/not evidence of an external blocker/);
    const blocked=await h.runtime.block(h.agent,{...args,kind:'no_progress'});
    assert.equal(blocked.state,'blocked');assert.equal(blocked.accepted,false);
    await assert.rejects(h.runtime.block(h.agent,{...args,evidence:[path.join(folder,'sf_first.scene0/revision_0/scene_review.json')]}),/belong to this service capture/);
  } finally {
    await h.dispose();assert.equal(path.dirname(folder),os.tmpdir());assert.ok(path.basename(folder).startsWith('benchforge-continuation-'));
    await fs.rm(folder,{recursive:true,force:true});
  }
});

test('canonical metadata, PTC and incremental history preserve native ownership',/** Verify the specific boundaries of background observation, state recovery, and notification delivery in this use case, completing setup, invocation, and result assertions. Use case: canonical metadata, PTC and incremental history preserve native ownership. */ ()=>{
  const h=harness();h.plan();
  h.append('tool/ptc-dispatch',{name:'benchmarkforge_capture',subCallId:'inner',arguments:{},isError:false,
    content:[{type:'text',text:JSON.stringify({run_id:'sf_ptc',state:'submitted'})}]});
  const history=createCaptureHistory();const first=history(h.agent.session);
  assert.equal(first.captures.at(-1).run_id,'sf_ptc');assert.equal(history(h.agent.session),first);
  h.call('benchforge_retry',{task_id:'sf_ptc.scene0',state:'PENDING'});
  assert.equal(history(h.agent.session).captures.at(-1).retry,true);
  assert.deepEqual(history(h.agent.session),captureContinuations(h.events));
});

// The persisted owner can be cold after native child settlement; its old Agent
// must not receive a followup on its disposed driver.
test('terminal capture delivers through a durable cold-child route and retries capacity without resubmission', async()=>{
  const terminal=Promise.withResolvers();
  const deliveries=[];
  let reads=0,attempts=0;
  const h=harness({read:async()=>++reads===1?running:terminal.promise,
    readOwner:async()=>({...h.agent,status:'inactive',inbox:{nextStep:[],nextTurn:[]}}),
    deliverMessage:async(id,message)=>{
      assert.equal(id,h.agent.id);
      if (++attempts===1) throw Object.assign(new Error('native pool full'),{code:'ACTIVATION_LIMIT_REACHED'});
      deliveries.push(message);
      h.append('user/message',message);
    }});
  h.plan();h.capture();await h.runtime.reconcile(h.agent);
  h.append('turn/end',{turn:1,reason:{kind:'completed'}});
  terminal.resolve(failure());await h.runtime.settled();
  assert.equal(reads,2);
  assert.equal(attempts,2);
  assert.equal(deliveries.length,1);
  assert.equal(h.sent.length,0);
  assert.equal(h.data.get(h.agent.id+':sf_scene').state,'delivered');
  assert.equal(h.data.get(h.agent.id+':sf_scene').delivery_error,undefined);
  await h.dispose();
});

test('retained views park the turn and wake the original owner once, even after repeated polls', async()=>{
  let finish;
  const observed=new Promise(resolve=>{finish=resolve;});
  const reads=[];
  const h=harness({observeRetained:(request,owner)=>{
    reads.push([request.operation,owner.id]);
    return observed;
  }});
  h.plan();
  const first={action:'capture_views',state:'pending',requested_batch_id:'batch-one',
    source_task_id:'sf_retained.scene0',source_revision:0,operation_id:'1'.repeat(16)};
  h.call('benchforge_isaac_sim',first);
  h.call('benchforge_isaac_sim',{...first,operation_id:'2'.repeat(16)});
  await h.stop();
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  await nextTick();
  assert.deepEqual(reads,[[first.operation_id,h.agent.id]]);
  finish({...first,jobs:[{job_id:'native-job',state:'SUCCEEDED'}],
    resume:{action:'capture_views',request_id:first.requested_batch_id,request:{}}});
  await h.runtime.settled();
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.capture.workflow,'retained_views');
  assert.match(h.sent[0].content[0].text,/native-job/);
  h.consume();
  h.call('benchforge_isaac_sim',{...first,state:'completed',operation_id:'3'.repeat(16)});
  await h.runtime.reconcileRetained(h.agent);
  assert.equal(h.runtime.records(h.agent.id)[0].state,'settled');
  assert.equal(h.runtime.hasPendingWait(h.agent),false);
  assert.deepEqual(h.requests,[]);
  await h.dispose();
});

test('delegated checkpoints acquire one live watch before the worker stops, without a parent plan', async () => {
  const terminal = Promise.withResolvers();
  const reads = [];
  const h = harness({advanceTrajectory: async ({request}, owner) => {
    reads.push([request,owner.id]);
    return terminal.promise;
  }});
  const receipt = {action:'collect_trajectories',request_id:'route-1',state:'RUNNING',
    samples_completed:0,samples_total:2};
  h.append('turn/start',{turn:1});
  h.call('benchforge_isaac_sim',receipt);
  const notice = await h.runtime.reconcileRetained(h.agent);
  assert.match(notice.content[0].text,/trajectory:route-1/);
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  h.call('benchforge_isaac_sim',receipt);
  assert.equal(await h.runtime.reconcileRetained(h.agent),undefined);
  await nextTick();
  assert.deepEqual(reads,[['route-1',h.agent.id]]);
  terminal.resolve({...receipt,state:'SUCCEEDED',samples_completed:2,episodes:[{id:'episode-1'}]});
  await h.runtime.settled();
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.capture.state,'SUCCEEDED');
  assert.equal(await h.runtime.reconcileRetained(h.agent),undefined);
  await h.dispose();
});

test('a resumable transport failure cannot park the owner indefinitely or consume other routes', async () => {
  const route = (request_id, samples_completed, state = 'RUNNING') => ({
    action:'collect_trajectories', request_id, state, samples_completed, samples_total:5,
    episodes:state === 'SUCCEEDED' ? [{id:'valid'}] : [],
  });
  let reads = 0;
  const h = harness({advanceTrajectory: async ({request}) => {
    if (request === 'healthy') return route(request, 5, 'SUCCEEDED');
    reads++;
    if (reads > 8) return route(request, 5, 'SUCCEEDED');
    return {...route(request, reads <= 3 ? 1 : 2), transient_native_status:'RESOURCE_EXHAUSTED'};
  }});
  h.plan();
  h.call('benchforge_isaac_sim', {action:'collect_trajectory_batch',state:'RUNNING',
    routes:[route('stalled', 0),route('healthy', 0)]});
  await h.stop();
  await h.runtime.settled();
  assert.equal(reads, 7);
  assert.equal(h.runtime.hasPendingWait(h.agent), false);
  assert.equal(h.sent.length, 2);
  const warning = h.sent.find(message => message.content[0].text.includes('RESOURCE_EXHAUSTED'));
  assert.match(warning.content[0].text, /observer_failed.*2\/5 samples/s);
  assert.equal(h.sent.filter(message => message.source.capture.state === 'SUCCEEDED').length, 1);
  await h.runtime.reconcileRetained(h.agent);
  await h.runtime.settled();
  assert.equal(reads, 7);
  await h.dispose();
});

test('trajectory checkpoints advance in parallel and wake their original owner exactly once',async()=>{
  const first=Promise.withResolvers(), second=Promise.withResolvers();
  const reads=[];
  const receipt=(request,state='RUNNING',samples=1)=>({action:'collect_trajectories',request_id:request,
    state,samples_completed:samples,samples_total:4,episodes:state==='SUCCEEDED'?[{id:'episode'}]:[]});
  const h=harness({advanceTrajectory:async({request},owner)=>{
    reads.push([request,owner.id]);
    if (request==='first' && reads.filter(([id])=>id===request).length===1) return receipt(request,'RUNNING',2);
    return request==='first'?first.promise:second.promise;
  }});
  h.plan();
  // One batch response must register both original route requests rather
  // than leave their newly created checkpoints unadvanced.
  h.call('benchforge_isaac_sim',{action:'collect_trajectory_batch',state:'RUNNING',
    routes:[receipt('first'),receipt('second')]});
  await h.stop();
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  await h.runtime.reconcile(h.agent);
  await nextTick();
  assert.deepEqual(reads.map(([request])=>request).sort(),['first','first','second']);
  assert.ok(reads.every(([,owner])=>owner===h.agent.id));
  first.resolve(receipt('first','SUCCEEDED',4));
  second.resolve({...receipt('second','BLOCKED'),failure:{role:'sensor_capture',message:'native failure'}});
  await h.runtime.settled();
  assert.deepEqual(h.sent.map(message=>message.source.capture.state).sort(),['FAILED_FINAL','SUCCEEDED']);
  assert.ok(h.sent.every(message=>message.source.capture.workflow==='native_trajectory'));
  assert.match(h.sent.find(message=>message.source.capture.failed).content[0].text,/native failure/);
  await h.dispose();
});

test('an in-flight trajectory poll cannot reopen the same completed batch route',async()=>{
  const finished=Promise.withResolvers();
  let advances=0;
  const h=harness({advanceTrajectory:async()=>{advances++;return finished.promise;}});
  const route={action:'collect_trajectories',request_id:'flight-6',state:'RUNNING',
    samples_total:8,samples_completed:0,episodes:[]};
  h.plan();
  h.call('benchforge_isaac_sim',{action:'collect_trajectory_batch',routes:[route]});
  await h.stop();
  await nextTick();
  h.call('benchforge_isaac_sim',{...route,checkpoint_busy:true,samples_completed:6});
  finished.resolve({...route,state:'SUCCEEDED',samples_completed:8,episodes:[{id:'flight'}]});
  await h.runtime.settled();
  h.consume();
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  assert.equal(advances,1);
  assert.equal(h.sent.length,1);
  assert.equal(h.runtime.hasPendingWait(h.agent),false);
  await h.dispose();
});

test('a reloaded host resumes the saved trajectory using the original request ID',async()=>{
  const finish=Promise.withResolvers(), first=harness({advanceTrajectory:(_capture,_owner,signal)=>
    new Promise(resolve=>signal.addEventListener('abort',()=>resolve(undefined),{once:true}))});
  first.plan();
  first.call('benchforge_isaac_sim',{action:'collect_trajectories',request_id:'checkpoint:1',
    state:'RUNNING',samples_completed:2,samples_total:4,episodes:[]});
  await first.stop();
  await nextTick();
  await first.dispose();
  const h=harness({data:first.data,events:first.events,advanceTrajectory:async(capture,owner)=>{
    assert.equal(capture.request,'checkpoint:1');
    assert.equal(owner.id,first.agent.id);
    return finish.promise;
  }});
  h.runtime.restore();
  await nextTick();
  finish.resolve({action:'collect_trajectories',request_id:'checkpoint:1',state:'SUCCEEDED',
    samples_completed:4,samples_total:4,episodes:[{id:'accepted-episode'}]});
  await h.runtime.settled();
  assert.equal(h.sent.length,1);
  await h.dispose();
});


test('service recovery waits for a host probe and resumes the original run before delivery',async()=>{
  const run_id='sf_original';
  const task_id=run_id+'.scene0';
  const calls=[];
  let ready=false;
  const h=harness({
    read:async()=>ready ? {run_id,state:'SUCCEEDED',terminal:true,tasks:[]} :
      {run_id,state:'FAILED_FINAL',terminal:true,tasks:[{id:task_id,state:'FAILED_FINAL',phase:'capture',
        failure:{stage:'capture_transport',error:'TimeoutError'}}]},
    retryService:async(id,owner)=>{
      calls.push([id,owner]);
      if(calls.length===1) throw Object.assign(new Error('pending'),{status:503});
      ready=true;
    },
  });
  h.plan();h.capture(run_id);
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  assert.deepEqual(calls,[[task_id,h.agent.id],[task_id,h.agent.id]]);
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.capture.state,'SUCCEEDED');
  assert.equal(h.runtime.records(h.agent.id)[0].service_recovery.attempts,1);
  await h.dispose();
});

test('delivery review skips replaced native and PTC capture receipts',()=>{
  for(const surfaceOp of ['replace',{op:'replace',startSeq:1,endSeq:2}]) {
    const start={seq:1,type:'turn/start',data:{turn:1}};
    const ptc={seq:2,type:'tool/ptc-dispatch',surfaceOp,data:{
      subCallId:'stale',name:'benchforge_capture',arguments:{},
      content:[{type:'text',text:'{"run_id":"sf_stale"}'}]}};
    assert.equal(pendingCapture([start,ptc],1),undefined);
    const call={seq:2,type:'tool/call',data:{name:'benchforge_capture',callId:'capture',arguments:'{}'}};
    const result={seq:3,type:'tool/result',surfaceOp,data:{message:{toolCallId:'capture',
      content:[{type:'text',text:'{"run_id":"sf_stale"}'}]}}};
    const live={...result,seq:4,surfaceOp:undefined,data:{message:{toolCallId:'capture',
      content:[{type:'text',text:'{"run_id":"sf_live"}'}]}}};
    assert.equal(pendingCapture([start,call,result],1),undefined);
    assert.equal(pendingCapture([start,call,result,live],1).runId,'sf_live');
  }
});


test('reconciliation restores each tracked capture for the current task',async()=>{
  const runs=['sf_earlier','sf_latest'];
  const h=harness({read:async(_route,args)=>({run_id:args.run_id,state:'SUCCEEDED',terminal:true,tasks:[]})});
  h.plan();
  for(const run_id of runs) h.call('benchforge_capture',{
    run_id,state:'submitted',submission_accepted:true,watch:{background:true,accepted:true,state:'watching'},
  });
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  assert.deepEqual(h.sent.map(message=>message.source.capture.run_id).sort(),runs.sort());
  await h.dispose();
});

test('persistent service probe failures release the observer and retain the original receipt',async()=>{
  const run_id='sf_service_wait';
  let calls=0;
  const h=harness({
    read:async()=>({run_id,state:'FAILED_FINAL',terminal:true,tasks:[{id:run_id+'.scene0',
      state:'FAILED_FINAL',phase:'capture',failure:{stage:'capture_transport',error:'TimeoutError'}}]}),
    retryService:async()=>{calls++;throw Object.assign(new Error('unavailable'),{status:503});},
  });
  h.plan();
  h.capture(run_id);
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  assert.equal(calls,3);
  assert.equal(h.runtime.records(h.agent.id)[0].service_recovery.probe_failures,3);
  assert.equal(h.sent[0].source.capture.run_id,run_id);
  assert.equal(h.sent[0].source.capture.state,'FAILED_FINAL');
  await h.dispose();
});

test('completion retains only newly accepted waits from the same task',async t=>{
  const outcome=Promise.withResolvers();
  const run='sf_late';
  const h=harness({read:async()=>outcome.promise});
  t.after(()=>{outcome.resolve(layout(run,'SUCCEEDED'));return h.dispose();});
  const accepted=(id)=>({...layout(id),submission_accepted:true,watch:{background:true,accepted:true}});
  h.plan();
  h.call('benchforge_capture',accepted('sf_old'));
  h.append('tool/call',{name:'benchforge_capture',callId:'old-in-flight',arguments:'{}'});
  h.call('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  const completionSeq=h.events.at(-1).seq;
  assert.equal((await h.runtime.register(h.agent,{run_id:'sf_stale',call_id:'old-in-flight'})).watch.accepted,false);
  h.append('tool/result',{message:{source:{callId:'old-in-flight'},
    content:[{type:'text',text:JSON.stringify(accepted('sf_stale'))}]}});
  h.call('benchforge_capture',accepted('sf_cancelled'));
  h.call('benchforge_cancel',{run_id:'sf_cancelled',cancel_requested:true});
  h.call('benchforge_capture',{...accepted('sf_unaccepted'),watch:{background:true,accepted:false}});
  h.call('benchforge_capture',accepted(run));
  h.call('benchforge_wait',{...layout('sf_other'),watch:{background:true,accepted:true}});
  h.call('benchforge_scene_status',layout('sf_other','SUCCEEDED'));
  await h.runtime.reconcile(h.agent,{recover:true});
  await nextTick();
  assert.deepEqual([...h.data.values()].map(row=>[row.run_id,row.task_seq,row.completion_seq]),
    [[run,captureContinuations(h.events).taskSeq,completionSeq]]);
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  assert.equal(h.runtime.hasPendingWait({...h.agent,id:'foreign'}),false);
  outcome.resolve(layout(run,'SUCCEEDED'));
  await h.runtime.settled();
  h.consume();
  await h.runtime.reconcile(h.agent,{recover:true});
  await h.runtime.settled();
  assert.equal(h.runtime.hasPendingWait(h.agent),false);
  assert.deepEqual(h.sent.map(message=>message.source.capture.run_id),[run]);
  assert.deepEqual(h.errors,[]);
});

test('newly registered scoped background waits can finish after completion',async t=>{
  const run='sf_scoped';
  const done=Promise.withResolvers();
  const h=harness({read:async()=>done.promise});
  t.after(()=>{done.resolve(layout(run,'SUCCEEDED'));return h.dispose();});
  h.plan();
  h.call('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  const receipt=await h.runtime.wait(h.agent,run,layout(run));
  h.call('benchforge_wait',receipt);
  assert.equal(receipt.watch.accepted,true);
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  done.resolve(layout(run,'SUCCEEDED'));
  await h.runtime.settled();
  assert.equal(h.sent[0]?.source.capture.run_id,run);
});

test('cancelling a scoped wait during observation suppresses a racing success receipt',async t=>{
  const run='sf_cancel_race';
  const done=Promise.withResolvers();
  const h=harness({read:async()=>done.promise});
  t.after(()=>{done.resolve(layout(run,'SUCCEEDED'));return h.dispose();});
  h.plan();
  h.call('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  h.call('benchforge_wait',await h.runtime.wait(h.agent,run,layout(run)));
  await nextTick();
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  h.call('benchforge_cancel',{run_id:run,cancel_requested:true});
  assert.equal(h.runtime.hasPendingWait(h.agent),false);
  done.resolve(layout(run,'SUCCEEDED'));
  await h.runtime.settled();
  assert.equal([...h.data.values()][0].state,'settled');
  assert.deepEqual(h.sent,[]);
});

test('reconcile reclaims dormant explicit and earlier waits even alongside an active latest capture', async t => {
  const terminal = Promise.withResolvers();
  const h = harness({read:async (_route,{run_id})=>{
    await terminal.promise;
    return layout(run_id,'SUCCEEDED');
  }});
  t.after(async()=>{terminal.resolve();await h.dispose();});
  h.plan();
  const watch = {background:true,accepted:true,state:'watching'};
  h.call('benchforge_wait',{...layout('sf_explicit'),watch});
  h.call('benchforge_wait',{...layout('sf_missing'),watch});
  h.call('benchforge_capture',{run_id:'sf_earlier',state:'submitted',submission_accepted:true,watch});
  h.capture('sf_latest');
  const task_seq = captureContinuations(h.events).taskSeq;
  for (const run_id of ['sf_explicit','sf_earlier']) {
    h.data.set(h.agent.id+':'+run_id,{owner:h.agent.id,run_id,generation:run_id,task_seq,state:'watching',submitted_at:10});
  }
  await h.runtime.register(h.agent,{run_id:'sf_latest'});
  await h.runtime.reconcile(h.agent,{recover:true});
  await h.runtime.reconcile(h.agent);
  await nextTick();
  assert.deepEqual(h.requests.map(row=>row.args.run_id).sort(),['sf_earlier','sf_explicit','sf_latest','sf_missing']);
  assert.equal(h.runtime.hasPendingWait(h.agent),true);
  terminal.resolve();
  await h.runtime.settled();
  assert.equal(h.sent.length,4);
  assert.equal(h.runtime.pendingOwner(h.agent.id),false);
});

test('storage validates a first unsuccessful recovery probe and retains late wait ownership on reopen',async()=>{
  const {captures} = await import('./capture_runtime.mjs');
  const row = {owner:'owner',run_id:'sf_scene',generation:'one',state:'terminal',task_seq:1,
    submitted_at:1,completion_seq:3,service_recovery:{identity:'task',attempts:0,probe_failures:1}};
  assert.deepEqual(captures.tables.runs.valueSchema.parse(row),row);
});

test('an unreachable observer releases the wait and preserves the native job for explicit recovery',async t=>{
  let reads=0;
  const h=harness({read:async()=>{
    if (++reads<12) throw Object.assign(new Error('backend unavailable'),{status:503});
    return layout('sf_scene','SUCCEEDED');
  }});
  t.after(()=>h.dispose());
  h.plan();h.capture();
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  assert.equal(h.sent[0].source.capture.state,'observer_failed');
  assert.equal(h.runtime.waitingForCapture(h.agent),false);
  assert.equal(h.runtime.pendingOwner(h.agent.id),false);
  reads=11;
  await h.runtime.wait(h.agent,'sf_scene',running);
  await h.runtime.settled();
  assert.equal(h.sent[1].source.capture.state,'SUCCEEDED');
});

test('paused and closed roots cannot acquire waits, resumed observations keep their original generation',async t=>{
  let enabled=false;
  const h=harness({canObserve:()=>enabled,read:async()=>layout('sf_scene','SUCCEEDED')});
  t.after(()=>h.dispose());
  h.plan();
  const wait = await h.runtime.wait(h.agent,'sf_scene',running);
  assert.equal(wait.watch.accepted,false);
  h.runtime.restore();
  await h.runtime.resume(h.agent);
  await h.runtime.settled();
  assert.equal(h.requests.length,0);
  assert.equal(h.runtime.pendingOwner(h.agent.id),false);
  enabled=true;
  await h.runtime.resume(h.agent);
  await h.runtime.settled();
  assert.equal(h.requests.length,1);
  assert.equal(h.sent.length,1);
  assert.equal(h.runtime.records(h.agent.id)[0].generation,'sf_scene');
});

test('missing owner has a durable infrastructure blocker after bounded retries', async t=>{
  let attempts=0;
  const h=harness({readOwner:async()=>{
    if (++attempts<=10) throw Object.assign(new Error('activation unavailable'),{code:'ACTIVATION_LIMIT_REACHED'});
    return h.agent;
  }});
  t.after(()=>h.dispose());
  h.plan();h.capture();
  await h.runtime.reconcile(h.agent);
  await h.runtime.settled();
  const row=h.runtime.records(h.agent.id)[0];
  assert.equal(row.state,'blocked');
  assert.equal(row.blocker.kind,'infrastructure');
  assert.equal(row.delivery_failures,8);
  assert.equal(h.runtime.pendingOwner(h.agent.id),false);
  h.runtime.restore();
  await h.runtime.settled();
  assert.equal(attempts,8);
  assert.equal(h.requests.length,0);
});

test('host hands off registered references without re-reading frames or losing a rejected candidate', async()=>{
  const id = 'trajectory-' + 'a'.repeat(32);
  const camera = {task_id:'scene', revision:0, native_episode_ids:[id]};
  const replies = {
    camera: {camera_collection:camera},
    body: {body_collection:camera},
    foreign: {body_collection:{...camera, native_episode_ids:['trajectory-' + 'b'.repeat(32)]}},
    wrong: {camera_collection:{...camera, native_episode_ids:['trajectory-' + 'b'.repeat(32)]}},
    goal: {s3_collection:{state:'candidate', candidates:1, template_id:'goal', evidence:'path.jsonl'}},
    rejected: {s3_collection:{state:'BLOCKED', check:'navigation_reference', issue:'missing reference'}},
    visit: {history_source:{native_episode_id:id, category:'object', action_sample_ends:[2,4]}},
  };
  const route = request_id => ({action:'collect_trajectories', request_id, samples_total:4,
    samples_completed:0, state:'RUNNING', episodes:[]});
  const h = harness({advanceTrajectory:async ({request})=>({
    ...route(request), ...replies[request], state:'SUCCEEDED', samples_completed:4,
    episodes:[{id,frames:['private-frame']}],
  })});
  h.plan();
  h.call('benchforge_isaac_sim',{action:'collect_trajectory_batch',state:'RUNNING',
    routes:Object.keys(replies).map(route)});
  await h.stop();
  await h.runtime.settled();
  const messages = Object.fromEntries(h.sent.map(message=>[
    message.source.capture.run_id.slice('trajectory:'.length),message.content[0].text]));
  assert.match(messages.camera,/camera_collection/);
  assert.match(messages.body,/body_collection/);
  assert.doesNotMatch(messages.foreign,/body_collection/);
  assert.doesNotMatch(messages.wrong,/camera_collection/);
  assert.match(messages.goal,/path.jsonl/);
  assert.match(messages.rejected,/missing reference/);
  assert.match(messages.visit,/collect_all/);
  assert.doesNotMatch(JSON.stringify(messages),/private-frame/);
  await h.dispose();
});
