import {createOutputLimitRecovery, outputLimitProjection} from '../host/output_limit_recovery.mjs';
import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductionLifecycle, deferRecoveryQuestion, recoveryInstruction} from './lifecycle.mjs';
import {createWorkbenchState} from '../../ui/workbench/state.js';
import {productionProjection, recoveryAttemptKey} from './projection.mjs';
import {compactReceipt} from '../host/python_tools.mjs';

test('control recovery tracks outstanding item roles independently of row order', () => {
  const task = roles => ({
    operation:'supply_counterfactuals', step:'package',
    completion:{tool:'benchforge_pipeline_run', binding:'question_quality_controls', step:'package'},
    scope:{items:['a','b'], required_controls:roles},
  });
  const original = task({a:['changed','invariant'], b:['invariant']});
  const reordered = task({b:['invariant'], a:['invariant','changed']});
  const partial = task({a:['changed'], b:['invariant']});
  assert.equal(recoveryAttemptKey(original), recoveryAttemptKey(reordered));
  assert.notEqual(recoveryAttemptKey(original), recoveryAttemptKey(partial));
  assert.match(recoveryInstruction({tasks:[partial]}, {}, 0), /a=changed, b=invariant/);
});

test('production projection consumes canonical execution metadata after a misspelled call', () => {
  let state = productionProjection.init({cwd: '/workspace'});
  state = productionProjection.apply(state, {type: 'tool/call', seq: 1, time: 1, data: {
    callId: 'c1', name: 'benchmarkforge_pipeline_plan', arguments: '{"workspace":"/wrokspace"}',
  }});
  state = productionProjection.apply(state, {type: 'tool/result', seq: 2, time: 2, data: {
    message: {toolCallId: 'c1', content: [{type: 'text', text: JSON.stringify({state: 'planned', plan: '/workspace/plan.json',
      production_contract: 'benchforge.production-stages/v1'})}]},
    meta: {benchforgeInvocation: {resolved: {name: 'benchforge_pipeline_plan', arguments: {workspace: '/workspace'}}}},
  }});
  assert.equal(state.view.active, true);
  assert.equal(state.view.workspace, '/workspace');
  assert.equal(state.view.lastTool, 'benchforge_pipeline_plan');
  assert.equal(state.view.plan, '/workspace/plan.json');
});

/** Create controllable clocks, event projections, persistence tables, and scheduling queues to drive production review lifecycle tests. */
function harness(waitingForCapture=()=>false, waitingForPreparation=()=>false, options={}) {
  let clock=100000,state=productionProjection.init({cwd:'/workspace'}),seq=0,live=true,restored=0;
  const events=[],sent=[],records=new Map(),timers=[];
  const agent={id:'session-test',status:'running',session:{header:{cwd:'/workspace'}},
    inbox:{nextTurn:[],nextStep:[]},/** Record the guidance message received by the current step and add it to the test inbox. */ steer:message=>{sent.push(message);agent.inbox.nextStep.push(message);},
    /** Log the follow-up message received in the next round and add it to the test inbox. */
    followup:message=>{sent.push(message);agent.inbox.nextTurn.push(message);}};
  const table={get:id=>records.get(id),put:async(id,value)=>{records.set(id,value);},/** Return all records in the test memory table for recovery and traversal logic. */ entries:()=>records.entries()};
  /** Append incrementing sequence native events, reduce production projections, and immediately validate state structure. */
  const event=(type,data)=>{const row={seq:++seq,time:clock,type,data};events.push(row);state=productionProjection.apply(state,row);productionProjection.stateSchema.parse(state);return row;};
  let review={id:1,state:'waiting_user',deadline:400,stage:'S1'};
  /** Create production lifecycle instances using test schedulers, controllable review services, and Agent recovery counts. */
  const create=(advanceReview,reconcileCaptures)=>createProductionLifecycle({projection:{/** Return the current production projection of the fixture, simulating the session projection service. */ stateOf:()=>state},table,agents:{/** Determine whether the current Agent can directly access based on the fixture’s residency marker. */ get:()=>live?agent:undefined},advanceReview,reconcileCaptures,
    /** Restore the resident state of the test Agent and accumulate host recovery counts. */
    waitingForCapture,waitingForPreparation,restoreAgent:async()=>{restored++;live=true;return agent;},
    /** Return review-pending or expired status based on the controllable clock. */
    readReview:async()=>{
      if(review instanceof Error)throw review;
      return {...review,state:review.state==='waiting_user'&&clock>=review.deadline*1000?'elapsed':review.state};
    },
    /** Preserve the test message structure to facilitate assertions on actual delivered content. */
    createMessage:value=>value,/** Return the fixture’s current millisecond clock to prevent tests from depending on real time. */ now:()=>clock,/** Record pending scheduled tasks and delays to allow tests to trigger them on demand. */ schedule:(fn,ms)=>{timers.push({fn,ms});return timers.length;},/** The scheduler’s removal interface is explicitly controlled by test cases, eliminating the need for real timers. */ unschedule:()=>{},...options});
  /** Write business receipts via standard tool call and result events to drive real production projections. */
  const receipt=(name,value)=>{
    event('tool/call',{name,callId:'call-'+seq,arguments:'{"workspace":"/workspace"}'});
    const callId=events.at(-1).data.callId;
    event('tool/result',{message:{source:{callId},content:[{type:'text',text:JSON.stringify(value)}]}});
  };
  /** Initiate the production round and write a plan receipt with an S1 review gate. */
  const plan=()=>{
    event('turn/start',{turn:1});
    receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan.json',total_steps:4,
      stage_review:{review_id:1,stage:'S1',artifact:'/workspace/plan.json',deadline:400,state:'waiting_user'}});
  };
  /** Execute the production admission middleware and collect the appended prompt messages. */
  const preStep=async runtime=>{
    const result=await runtime.preStep({agent},async()=>({kind:'enter',messages:[]}));
    sent.push(...result.messages);
    return result;
  };
  /** Execute registered scheduled tasks with zero delay, simulating immediate host coordination. */
  const fire=async()=>{for(const timer of timers.splice(0))if(timer.ms===0)await timer.fn();};
  return {agent,event,receipt,plan,create,sent,records,timers,preStep,fire,events,/** Read the fixture’s current production view consumed by the UI. */ view:()=>state.view,/** Set the fixture clock to precisely cover review wait boundaries. */ setTime:value=>clock=value,/** Replace the fixture’s review snapshot to simulate server-side state changes. */ setReview:value=>review=value,
    /** Mark the Agent as non-resident to simulate session recovery after host reload. */
    cold:()=>live=false,/** Return the Agent recovery count to assert whether background coordination performs duplicate recoveries. */ restores:()=>restored};
}

test('S1 evidence gap is actionable once per alternative and clears on revised validation',async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.event('turn/start',{turn:1});
  const draft={state:'needs_plan_revision',production_contract:'benchforge.production-stages/v1',
    issues:['No certified targets'],evidence_work:{schema:'benchforge.evidence-work/v1',stage:'S1',
      target_items:10,allow_new_scenes:false,selection_version:2,tasks:[{template_id:'sample',required:10}],
      actions:[{operation:'find_equivalent_measurement',tool:'benchforge_pipeline_catalog',
        arguments:{section:'template_inventory',executable_only:true}}]}};
  for (let i=0;i<2;i++) {
    h.receipt('benchforge_pipeline_plan',draft);
    h.event('assistant/message',{message:{content:[{type:'text',text:'Supply blocked.'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
  }
  assert.equal(h.sent.length,1);
  assert.match(JSON.stringify(h.sent),/target_items=10/);
  assert.match(JSON.stringify(h.sent),/saved revisions/);
  draft.evidence_work.actions.push({operation:'inspect_program_contract',tool:'benchforge_template_review',
    arguments:{action:'guide'}});
  h.event('user/message',h.agent.inbox.nextStep.shift());
  h.receipt('benchforge_pipeline_plan',draft);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,2);
  assert.match(h.sent.at(-1).content[0].text,/needs admission/);
  h.receipt('benchforge_pipeline_plan',{state:'validated'});
  assert.equal(h.view().evidenceWork,undefined);
});

test('terminal failures cannot restart production on a status read, but new work can resume it',async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  const decision={schema:'benchforge.decision/v2',contract_rev:1,next_action:'failed',due_at:null,
    certified:4,authored:0,delivered:0,target:10,issues:{},quantity_status:'unsatisfied',in_flight:[],ready:[]};
  for (const stage of ['S3','S4','S5']) {
    h.receipt('benchforge_pipeline_run',{state:'failed',stage,run:'/workspace/run',
      decision:{...decision,state_rev:h.view().revision+1}});
    h.event('assistant/message',{message:{content:[{type:'text',text:'No further authorized work.'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
    assert.equal(h.sent.length,0);
  }
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{...decision,state_rev:20,next_action:'dispatch_recovery'}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
});

test('S3 waits for active preparation without injecting another recovery',async()=>{
  let pending=true;
  const h=harness(undefined,()=>pending),runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Waiting for original shards.'}]}});
  for(let attempt=0;attempt<10;attempt++) await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
  pending=false;
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('a restored production wait resumes once at the committed retry time',async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  h.receipt('benchforge_pipeline_run',{state:'waiting',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:3,next_action:'wait',
      due_at:new Date(115000).toISOString(),certified:2,authored:0,delivered:0,target:4,
      issues:{},quantity_status:'unsatisfied'}});
  h.event('turn/end',{reason:{kind:'completed'}});
  assert.equal(h.view().state,'waiting');
  await runtime.resume(h.agent);
  await runtime.resume(h.agent);
  assert.deepEqual(h.timers.map(timer=>timer.ms),[15000]);
  assert.equal(h.sent.length,0);
  h.setTime(115000);
  h.timers[0].fn();
  h.timers[0].fn();
  assert.equal(h.sent.length,1);
  assert.match(h.sent[0].content[0].text,/Resume the same run/);
  h.event('user/message',h.sent[0]);
  await runtime.resume(h.agent);
  assert.equal(h.timers.length,1);
});

test('S3 evidence repair continues after a visible report and a successful preflight is only a candidate',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'One piece of evidence requires repair.'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_run/);
  h.receipt('benchforge_pipeline_run',{preflight_only:true,ready:true,state:'completed',stage:'S3',run:'/workspace/run'});
  assert.equal(h.view().state,'needs_evidence');
  assert.equal(h.view().stage,'S3');
});

test('recoverable S4 and S5 receipts keep Qwen working after a visible report', async t => {
  for (const stage of ['S4','S5']) {
    const h=harness(),runtime=h.create();
    t.after(()=>runtime.dispose());
    h.plan();
    h.receipt('benchforge_pipeline_run',{state:'needs_input',stage,run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:3,next_action:'repair',
        due_at:null,certified:4,authored:2,delivered:0,target:4,
        issues:{pending:{gaps:{T1:2}}},quantity_status:'unsatisfied'}});
    h.event('assistant/message',{message:{content:[{type:'text',text:'Some items require repair.'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
    await runtime.stopping({agent:h.agent,turn:1});
    assert.equal(h.sent.length,1);
    assert.match(h.sent[0].content[0].text,stage==='S4'? /question_evidence_by_step/ : /item_quality/);
  }
});

test('S5 without an actionable receipt reports and leaves independent work alone', async t => {
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_input',stage:'S5',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:3,next_action:'needs_input',
      due_at:null,certified:4,authored:4,delivered:0,target:4,issues:{},
      quantity_status:'satisfied'}});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Waiting for the independent reviews.'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
});

test('S3 service exceptions stop automatic continuation and preserve the original run',async t=>{
  const h=harness(),runtime=h.create();t.after(()=>runtime.dispose());
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'running',stage:'S3',run:'/workspace/run'});
  for (const text of [
    "Error: Traceback (most recent call last):\n  at validate_public_assets\nAttributeError: 'str' object has no attribute 'is_file'",
    'Error: {"error":"pipeline_run encountered an internal TypeError","repair_owner":"benchforge_service","retryable":false}',
  ]) {
    h.event('tool/call',{name:'benchforge_pipeline_run',callId:'fault',arguments:'{}'});
    h.event('tool/result',{message:{toolCallId:'fault',isError:true,content:[{type:'text',text}]}});
    assert.equal(h.view().state,'blocked');
    assert.equal(h.view().run,'/workspace/run');
    h.receipt('benchforge_pipeline_run',{preflight_only:true,ready:true,state:'completed',stage:'S3',run:'/workspace/run'});
    assert.ok(h.view().serviceBlock);
    await runtime.stopping({agent:h.agent,turn:1});
    assert.equal(h.sent.length,0);
  }
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  assert.equal(h.view().serviceBlock,null);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
});

test('S3 counts each native checkpoint advance once, including new episode receipts',()=>{
  const h=harness();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  const receipt={action:'collect_trajectories',request_id:'first-route',samples_completed:2,episodes:[]};
  h.receipt('benchforge_isaac_sim',receipt);
  const sampled=h.view().trajectoryProgress;
  assert.ok(sampled);
  h.receipt('benchforge_isaac_sim',receipt);
  h.receipt('benchforge_isaac_sim',{...receipt,samples_completed:1});
  assert.equal(h.view().trajectoryProgress,sampled);
  h.event('tool/call',{name:'benchforge_isaac_sim',callId:'trajectory',arguments:'{}'});
  h.event('tool/result',{message:{source:{callId:'trajectory'},content:[{type:'text',text:'truncated'}]},
    meta:{benchforgeReceipt:{...receipt,episodes:undefined,episodes_completed:1}}});
  assert.ok(h.view().trajectoryProgress>sampled);
});

test('automatic runner start becomes the first projected execution stage', ()=>{
  for(const [startPlan, expectedStage, compact] of [
    ['/workspace/plan.json','S3',true],
    ['/workspace/other.json','S1',true],
    ['/workspace/plan.json','S1',false],
  ]) {
    const h=harness();
    h.event('turn/start',{turn:1});
    const text=createWorkbenchState({}).productionRequest({mode:'new',objective:'Make six questions.',count:6,capability:''});
    const requestSeq=h.event('user/message',{source:{kind:'user'},content:[{type:'text',text}]}).seq;
    const plan='/workspace/plan.json', run='/workspace/pipeline_run';
    const receipt={state:'planned',production_contract:'benchforge.production-stages/v1',plan,total_steps:4,
      review_revision:{kind:'new_task',user_request_seq:requestSeq},stage_review:{review_id:1,stage:'S1',
        artifact:plan,deadline:400,state:'elapsed',continuation_mode:'automatic'},
      runner_start:{state:'needs_evidence',stage:'S3',run,resume:{plan:startPlan,run}}};
    h.event('tool/call',{name:'benchforge_pipeline_plan',callId:'auto-start',arguments:'{"workspace":"/workspace"}'});
    h.event('tool/result',{message:{source:{callId:'auto-start'},content:[{type:'text',text:compact?'truncated':JSON.stringify(receipt)}]},
      meta:{benchforgeReceipt:compact?receipt:{...receipt,runner_start:undefined}}});
    assert.equal(h.view().stage,expectedStage);
    assert.equal(h.view().run,expectedStage==='S3'?run:'');
    assert.equal(h.view().lastTool,expectedStage==='S3'?'benchforge_pipeline_run':'benchforge_pipeline_plan');
    assert.equal(h.view().state,expectedStage==='S3'?'needs_evidence':'planned');
    if (expectedStage!=='S3') continue;
    assert.equal(h.view().awaitingFirstDecision,true);
    h.receipt('benchforge_stage_review',{review_id:2,stage:'S2',artifact:run+'/reviews/S2.json',
      state:'elapsed',deadline:500,continuation_mode:'automatic'});
    assert.equal(h.view().stage,'S3');
    assert.equal(h.view().state,'needs_evidence');
    h.receipt('benchforge_pipeline_plan',executionRepair());
    assert.equal(h.view().plan,'/workspace/repaired-plan.json');
    assert.equal(h.view().run,run);
    h.receipt('benchforge_pipeline_plan',executionRepair({
      plan:'/workspace/revision-2.json',
      review_revision:{kind:'execution_repair',review_reused:true,base_plan:'/workspace/repaired-plan.json'},
    }));
    assert.equal(h.view().plan,'/workspace/revision-2.json');
    assert.equal(h.view().stage,'S3');
    assert.equal(h.view().run,run);
  }
});

test('same-run status restores a legacy S1 handoff and waits for active scene children', async()=>{
  const h=harness(undefined,()=>h.view().stage==='S2' && h.view().state==='needs_evidence');
  const runtime=h.create();
  h.event('turn/start',{turn:1});
  const plan='/workspace/plan.json', run='/workspace/pipeline_run';
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan,
    stage_review:{review_id:1,stage:'S1',artifact:plan,deadline:400,state:'elapsed',continuation_mode:'automatic'}});
  const receipt={schema:'benchforge.pipeline-state/v1',production_contract:'benchforge.production-stages/v1',
    source_plan:plan,run,state:'needs_evidence',steps:{accepted_scenes:{state:'needs_evidence',result:{stage:'S2'}}}};
  for(const rejected of [{source_plan:'/workspace/other.json'}, {run:'/workspace/other_run'}, {preflight_only:true}]) {
    h.receipt('benchforge_pipeline_status',{...receipt,...rejected});
    assert.equal(h.view().stage,'S1');
  }
  h.event('tool/call',{name:'benchforge_pipeline_status',callId:'legacy-status',arguments:'{"workspace":"/workspace"}'});
  h.event('tool/result',{message:{toolCallId:'legacy-status',content:[{type:'text',text:'truncated'}]},
    meta:{benchforgeReceipt:receipt}});
  assert.equal(h.view().stage,'S2');
  assert.equal(h.view().run,run);
  assert.equal(h.view().review,null);
  h.receipt('benchforge_stage_review',{review_id:1,stage:'S1',artifact:plan,deadline:400,state:'elapsed'});
  assert.equal(h.view().stage,'S2');
  h.event('assistant/message',{message:{content:[{type:'text',text:'Waiting for scene acceptance receipts.'}]}});
  for(let retry=0; retry<5; retry++) await runtime.stopping({agent:h.agent,turn:1});
  assert.deepEqual(h.sent,[]);
});

test('relative plan and truncated terminal receipt close a delivered run, while another plan stays isolated',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  const text=createWorkbenchState({}).productionRequest({mode:'new',objective:'Execute one evaluation',count:100,capability:''});
  const requestSeq=h.event('user/message',{source:{kind:'user'},content:[{type:'text',text}]}).seq;
  const plan='/workspace/operations/current/plan.json';
  h.receipt('benchforge_pipeline_plan',{state:'planned',plan,total_steps:4,production_contract:'benchforge.production-stages/v1',
    review_revision:{kind:'new_task',user_request_seq:requestSeq},stage_review:{stage:'S1',artifact:plan,review_id:2,state:'elapsed',deadline:400}});
  assert.equal(h.view().plan,plan);
  const terminal={state:'completed',run:'/workspace/run',total_steps:4,
    steps:Object.fromEntries(['accepted_scenes','collection','questions','package'].map(key=>[key,{state:'completed'}]))};
  function submit(callId,file) {
    h.event('tool/call',{name:'benchforge_pipeline_run',callId,arguments:JSON.stringify({plan:file})});
    h.event('tool/result',{message:{source:{callId},content:[{type:'text',text:'truncated receipt...'}]},meta:{benchforgeReceipt:terminal}});
  }
  submit('stale','operations/other/plan.json');
  assert.notEqual(h.view().state,'completed');
  submit('current','./operations/current/plan.json');
  assert.equal(h.view().state,'completed');
  assert.equal(h.view().completed,4);
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Delivered.'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
});

test('review outages preserve the turn and review record, then recover on the next step',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  await h.preStep(runtime);
  const before=h.records.get(h.agent.id);
  h.setReview(Object.assign(new Error('backend unavailable'),{code:'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'}));
  assert.equal((await h.preStep(runtime)).kind,'enter');
  await runtime.stopping({agent:h.agent,turn:1});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.filter(message=>message.source?.noticeKey?.endsWith(':review-unavailable')).length,1);
  assert.equal(h.records.get(h.agent.id),before);
  h.setReview({review_id:1,state:'paused',stage:'S1',deadline:500});
  await h.preStep(runtime);
  assert.equal(h.records.get(h.agent.id).review.state,'paused');
  await runtime.dispose();
});

test('a review outage after changing stages schedules the current review and wakes an idle session',async t=>{
  const h=harness();
  let checked;
  const runtime=h.create(async(_workspace,_session,reviewId)=>{
    checked=reviewId;
    return {review_id:reviewId,stage:'S2',state:'elapsed',deadline:400};
  });
  t.after(()=>runtime.dispose());
  h.plan();
  await h.preStep(runtime);
  h.receipt('benchforge_pipeline_run',{state:'running',stage:'S2',run:'/workspace/run',
    stage_review:{review_id:2,stage:'S2',artifact:'/workspace/run/reviews/S2.json',deadline:400,state:'waiting_user'}});
  h.setReview(Object.assign(new Error('backend unavailable'),{code:'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'}));
  await h.preStep(runtime);
  assert.equal(h.records.get(h.agent.id).review.review_id,2);
  h.agent.status='idle';
  await h.timers.at(-1).fn();
  assert.equal(checked,2);
  assert.equal(h.sent.at(-1).source.kind,'benchforge/production-resume');
});

test('restored production notices adopt migrated review IDs without rewriting session events', async () => {
  const h = harness(), runtime = h.create();
  h.plan();
  h.setReview({review_id: 42, state: 'waiting_user', deadline: 400, stage: 'S1'});
  await h.preStep(runtime);
  assert.equal(h.records.get('session-test').review.review_id, 42);
  assert.equal(h.records.get('session-test').key, 'session-test:42');
  assert.equal(h.view().review.review_id, 1);
  await runtime.dispose();
});

test('capture submissions and terminal notices project distinct production states without approving scenes',()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_capture',{run_id:'sf_capture',state:'submitted',scene_acceptance:'pending'});
  assert.equal(h.view().state,'waiting_capture');assert.equal(h.view().stage,'S2');assert.equal(h.view().review,null);
  h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_capture',state:'FAILED_FINAL',failed:true}}});
  assert.equal(h.view().state,'needs_repair');assert.equal(h.view().completed,0);
  h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_capture',state:'SUCCEEDED',failed:false}}});
  assert.equal(h.view().state,'scene_ready');assert.equal(h.view().completed,0);
  h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_capture',state:'observer_failed',failed:false}}});
  assert.equal(h.view().state,'capture_error');
  h.receipt('benchforge_scene_blocker',{run_id:'sf_capture',state:'blocked',reason:'Required asset is unavailable.'});
  assert.equal(h.view().state,'blocked');
});

test('a synchronous retry budget rejection blocks only its current S2 capture',async t=>{
  const h=harness(),runtime=h.create();t.after(()=>runtime.dispose());h.plan();
  h.receipt('benchforge_capture',{run_id:'sf_scene',state:'submitted'});
  const code='S2_CAPTURE_BUDGET_EXHAUSTED';
  const budget={scene_id:'room',scene_key:'frozen-room',limit:10,used:81,remaining:0,
    evidence:[{task_id:'sf_scene.scene0',revision:0,token:'room-token',accepted:false,captured:true}]};
  const reject=()=>h.event('tool/ptc-dispatch',{name:'benchforge_retry',subCallId:'retry',isError:true,
    content:[{type:'text',text:'Error: '+JSON.stringify({code,issues:[{code,capture_budget:budget}]})}]});
  reject();assert.equal(h.view().state,'blocked');assert.deepEqual(h.view().capture_budget,budget);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal((await h.preStep(runtime)).messages.length,0);
  assert.deepEqual(h.sent,[]);

  h.receipt('benchforge_capture',{run_id:'sf_other',state:'submitted'});
  reject();
  assert.equal(h.view().state,'waiting_capture');assert.equal(h.view().capture_budget,null);
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'Please check another scenario'}]});
  assert.equal((await h.preStep(runtime)).kind,'enter');
});

test('capture outcomes preserve user input and update the projection without a second notice',/** Verify that unsubmitted capture terminal notices enter the model as-is, without simultaneously appending old reminders still waiting for capture. */ async()=>{
  for(const state of ['FAILED_FINAL','SUCCEEDED','observer_failed']) {
    const h=harness();h.plan();h.receipt('benchforge_capture',{run_id:'sf_capture',state:'submitted'});h.setTime(161000);
    const runtime=h.create(),capture={source:{kind:'benchforge/capture-watch',noticeKey:'capture:sf_capture:'+state,
      capture:{run_id:'sf_capture',state,failed:state==='FAILED_FINAL'}},content:[{type:'text',text:'Acquisition status and next steps'}]};
    const input={source:{kind:'user'},content:[{type:'text',text:'Preserve original parameters'}]};
    const decision={kind:'enter',messages:[capture,input]};
    assert.equal(h.view().state,'waiting_capture');
    const result=await runtime.preStep({agent:h.agent},async()=>decision);
    assert.equal(result,decision);assert.deepEqual(result.messages,[capture,input]);
    assert.equal(h.view().state,'waiting_capture');
    h.event('user/message',capture);
    const expected=state==='FAILED_FINAL'?'needs_repair':state==='SUCCEEDED'?'scene_ready':'capture_error';
    assert.equal(h.view().state,expected);
    assert.deepEqual((await h.preStep(runtime)).messages,[]);
    await runtime.dispose();
  }
});

test('accepted waits remain visible at turn end and layout results do not complete a scene',()=>{
  const h=harness();
  h.event('turn/start',{turn:1});
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan.json'});
  for(const run_id of ['sf_layout','sf_other']) {
    h.receipt('benchforge_wait',{run_id,state:'RUNNING',terminal:false,tasks:[],watch:{background:true,accepted:true}});
  }
  h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  assert.equal(h.view().state,'waiting_capture');
  h.event('turn/start',{turn:2});
  h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_layout',state:'SUCCEEDED',workflow:'layout',failed:false}}});
  assert.equal(h.view().state,'running');
  assert.equal(h.view().delivered,false);
  assert.equal(h.view().completed,0);
  h.event('turn/end',{turn:2,reason:{kind:'completed'}});
  assert.equal(h.view().state,'waiting_capture');
  h.event('turn/start',{turn:3});
  h.receipt('benchforge_cancel',{run_id:'sf_other',cancel_requested:true});
  h.receipt('benchforge_wait',{run_id:'sf_cancelled',state:'CANCELED',terminal:true,tasks:[],watch:{background:true,accepted:true}});
  h.event('turn/end',{turn:3,reason:{kind:'completed'}});
  assert.equal(h.view().state,'incomplete');
});

const productionRequest={source:{kind:'user'},content:[{type:'text',text:
  'Please actually execute one BenchForge evaluation dataset production task, fully completing all five stages.\nexecution_mode=production;quantity_contract=minimum.\nGenerate 100 robot dog trajectory data entries.'}]};
const emptyReply={message:{role:'assistant',content:[]}};

test('released plan resumes scene preparation and a new stage resets the retry budget',async t=>{
  const h=harness(),runtime=h.create();t.after(()=>runtime.dispose());h.plan();
  const diagnostic={schema:'benchforge.scene-diagnostics/v1',passed:true,blocking_total:0};
  h.receipt('benchforge_scene_preflight',diagnostic);
  assert.equal(h.view().stage,'S1');
  h.receipt('benchforge_stage_review',{stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
  h.receipt('benchforge_scene_preflight',diagnostic);
  assert.equal(h.view().stage,'S2');
  assert.equal(h.view().plan,'/workspace/plan.json');
  for(let i=0;i<3;i++){
    if(i===2)h.receipt('benchforge_pipeline_run',{state:'running',stage:'S3',run:'/workspace/run'});
    h.event('assistant/message',{message:{content:[{type:'text',text:'Start execution now.'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
    const notice=h.sent.at(-1);
    assert.match(notice.content[0].text,/Issue the real tool call directly/);
    assert.ok(notice.source.noticeKey.endsWith(':recovery:'+(i===1?2:1)));
    h.event('user/message',notice);h.agent.inbox.nextStep=[];
  }
});

test('the host-owned capture wait ends silently even without a visible progress report',async()=>{
  let watching=true;
  const h=harness(()=>watching),runtime=h.create();
  h.plan();h.receipt('benchforge_capture',{run_id:'sf_capture',state:'submitted'});
  for(let i=0;i<4;i++)await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
  watching=false;
  await runtime.stopping({agent:h.agent,turn:1});assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('production is tracked before its first saved plan and an empty stop requests the next concrete action',async()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('assistant/message',{message:{content:[{type:'text',text:'Read the contract first.'}]}});
  h.receipt('benchforge_pipeline_catalog',{items:[]});h.event('assistant/message',emptyReply);
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.view().active,true);assert.equal(h.view().state,'planning');assert.equal(h.view().plan,'');
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_plan/);
  assert.equal(h.sent.at(-1).source.kind,'benchforge/production-continue');await runtime.dispose();
});

test('repeated empty stops fail visibly after bounded recovery, including a host reload',async()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  let runtime=h.create();
  for(let attempt=0;attempt<2;attempt++){
    h.event('assistant/message',emptyReply);await runtime.stopping({agent:h.agent,turn:1});
    h.event('user/message',h.sent.at(-1));h.agent.inbox.nextStep=[];
    await runtime.dispose();runtime=h.create();
  }
  h.event('assistant/message',emptyReply);
  await assert.rejects(runtime.stopping({agent:h.agent,turn:1}),{code:'BENCHFORGE_PRODUCTION_INCOMPLETE'});
  h.event('turn/end',{turn:1,reason:{kind:'error'}});assert.equal(h.view().state,'incomplete');
  assert.equal(h.sent.length,2);await runtime.dispose();
});

test('an old completed turn without a production receipt replays as unfinished',()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('assistant/message',emptyReply);h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  assert.equal(h.view().state,'incomplete');assert.equal(h.view().running,false);assert.equal(h.view().delivered,false);
});

test('the ending failure replaces an older tool error without declaring production complete',()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('tool/call',{name:'benchforge_isaac_sim',callId:'failed-call',arguments:'{}'});
  h.event('tool/result',{message:{toolCallId:'failed-call',isError:true,content:[{type:'text',text:'Older capability error'}]}});
  h.event('turn/end',{turn:1,reason:{kind:'error',error:{message:'database is locked',code:'UNKNOWN'}}});
  assert.equal(h.view().error,'database is locked');assert.equal(h.view().state,'incomplete');
  assert.equal(h.view().running,false);assert.equal(h.view().delivered,false);
});

test('system summaries and quoted execution-mode mentions do not start production',()=>{
  const h=harness();h.event('turn/start',{turn:1});
  h.event('user/message',{...productionRequest,source:{kind:'compaction'}});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'Explain the meaning of execution_mode=production'}]});
  assert.equal(h.view().active,false);
});

test('a released review cannot permit a premature final reply to replace continuing production',async()=>{
  const h=harness();h.plan();h.setReview({review_id:1,state:'continued',deadline:100,stage:'S1'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Continue next.'}]}});
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.at(-1).source.kind,'benchforge/production-resume');
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_run/);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('a real waiting gate with a visible update can end its turn without skipping the gate',async()=>{
  const h=harness();h.plan();h.event('assistant/message',{message:{content:[{type:'text',text:'Plan saved; awaiting review window.'}]}});
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
  h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  assert.equal(h.view().state,'waiting_user');
  await runtime.dispose();
});

test('a silent stop at a real waiting gate receives one status prompt',async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.event('assistant/message',emptyReply);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent[0].content[0].text,/current audit still requires waiting/);
  h.event('user/message',h.agent.inbox.nextStep.shift());
  h.event('assistant/message',emptyReply);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  assert.equal(h.records.get(h.agent.id).review.state,'waiting_user');
});

test('stop interrupts a pre-step queued behind a stuck background review and prevents a late continuation',async()=>{
  const h=harness();h.plan();const controller=new AbortController(),entered=Promise.withResolvers(),backend=Promise.withResolvers();
  let backendSignal;
  const runtime=h.create(async(_workspace,_session,_id,_now,signal)=>{backendSignal=signal;entered.resolve();return backend.promise;});
  await runtime.preStep({agent:h.agent,signal:controller.signal},async()=>({kind:'enter',messages:[]}));
  const refreshing=runtime.refresh(h.agent.id),refreshStopped=assert.rejects(refreshing,{name:'AbortError'});
  await entered.promise;
  const preStep=runtime.preStep({agent:h.agent,signal:controller.signal},async()=>({kind:'enter',messages:[]}));
  const stopped=assert.rejects(preStep,{name:'AbortError'});
  controller.abort(new DOMException('User stopped','AbortError'));
  await Promise.all([stopped,refreshStopped]);assert.equal(backendSignal.aborted,true);
  backend.resolve({state:'continued',review_id:1,deadline:100,stage:'S1'});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.sent.length,0);assert.equal(h.records.get(h.agent.id).suspended,true);
  await runtime.dispose();
});

test('PTC capture dispatches use the same production projection as native tools',()=>{
  const {apply,init,stateSchema}=productionProjection;
  let state=init({cwd:'/workspace'});
  state=apply(state,{type:'tool/ptc-dispatch',seq:1,time:1,data:{subCallId:'plan',name:'benchforge_pipeline_plan',arguments:{workspace:'/workspace'},
    content:[{type:'text',text:JSON.stringify({production_contract:'benchforge.production-stages/v1',state:'planned',stage:'S1'})}]}});
  state=apply(state,{type:'tool/ptc-dispatch',seq:2,time:2,data:{subCallId:'capture',name:'benchforge_capture',arguments:{},
    content:[{type:'text',text:JSON.stringify({run_id:'sf_capture',state:'submitted'})}]}});
  stateSchema.parse(state);assert.equal(state.view.state,'waiting_capture');assert.equal(state.view.stage,'S2');
});

test('tool activity remains visible without asking the model for a status report',async()=>{
  const h=harness(),runtime=h.create();h.plan();
  h.setTime(161000);h.event('tool/call',{name:'bash',callId:'shell',arguments:'{}'});
  await h.preStep(runtime);
  assert.equal(h.view().shells,1);
  await h.preStep(runtime);
  assert.deepEqual(h.sent,[]);
  await runtime.dispose();
});

test('a stale projection never describes a released domain review as waiting',async()=>{
  for(const state of ['elapsed','continued']) {
    const h=harness(),runtime=h.create();h.plan();h.setTime(161000);
    h.setReview({id:1,state,deadline:400,stage:'S1'});
    await h.preStep(runtime);
    assert.equal(h.view().review.state,'waiting_user');
    const text=h.sent[0].content[0].text;
    assert.equal(h.sent[0].source.kind,'benchforge/production-resume');
    assert.match(text,/has been approved/);assert.doesNotMatch(text,/still pending|during review/);
    await runtime.dispose();
  }
});

test('an applied execution repair does not enqueue a second continuation for the same window',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setReview({id:1,state:'continued',deadline:400,stage:'S1'});h.setTime(400000);
  await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',
    plan:'/workspace/repaired-plan.json',total_steps:4,
    stage_review:{review_id:1,stage:'S1',artifact:'/workspace/repaired-plan.json',deadline:400,state:'continued'}});
  await runtime.observe(h.agent);await h.fire();
  assert.equal(h.sent.length,1);
  assert.equal(h.records.get(h.agent.id).plan,'/workspace/repaired-plan.json');
  await runtime.dispose();
});

/** Record the server-approved S1 and proceed to S3 with partial completion evidence and run identity. */
function enterCollection(h,release='continued') {
  h.plan();
  h.receipt('benchforge_stage_review',{review_id:1,revision:9,state:release,stage:'S1',artifact:'/workspace/plan.json',deadline:400});
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/existing-run',total_steps:6,
    steps:{scene:{state:'completed'},collection:{state:'pending'}}});
}

/** Construct server-side receipts for patching the current plan execution; allow test cases to replace contract fields requiring validation. */
function executionRepair(overrides={}) {
  return {state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/repaired-plan.json',total_steps:4,
    review_revision:{kind:'execution_repair',review_reused:true,base_plan:'/workspace/plan.json'},
    stage_review:{review_id:1,revision:9,stage:'S1',artifact:'/workspace/repaired-plan.json',deadline:400,state:'continued'},...overrides};
}

test('equivalent released plan repairs preserve collection progress after the active review is cleared',/** Verify that execution repair only updates plan references, retains run and progress after clearing the current review, and yields consistent results upon standard event replay. */ ()=>{
  for(const release of ['elapsed','continued']) {
    const h=harness();enterCollection(h,release);h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
    const before=h.view();
    assert.equal(before.review,null);
    h.receipt('benchforge_pipeline_plan',executionRepair());
    const after=h.view();
    assert.equal(after.plan,'/workspace/repaired-plan.json');
    for(const key of ['run','state','stage','completed','total','delivered','review'])assert.deepEqual(after[key],before[key],key);
    const replayed=h.events.reduce(productionProjection.apply,productionProjection.init({cwd:'/workspace'}));
    productionProjection.stateSchema.parse(replayed);
    assert.deepEqual(replayed.view,after);
    assert.equal(replayed.planReview.review_id,1);assert.equal(replayed.planReview.revision,9);
    assert.equal(productionProjection.stateVersion,41);
  }
});

test('a freshly released repair receipt can update an earlier waiting S1 snapshot',/** Verify that when background release notifications are not yet submitted, the updated server receipt for the same review is used, eliminating the need for client-side approval inference. */ ()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/existing-run',total_steps:6,
    steps:{scene:{state:'completed'},collection:{state:'pending'}}});
  h.receipt('benchforge_pipeline_plan',executionRepair());
  assert.equal(h.view().plan,'/workspace/repaired-plan.json');assert.equal(h.view().run,'/workspace/existing-run');
  assert.equal(h.view().stage,'S3');assert.equal(h.view().completed,1);assert.equal(h.view().total,6);
});

test('reused S1 repairs retain the newer stage review and its single continuation notice',/** Verify that patching an old S1 does not override the S2 review, the lifecycle preserves the running identity, and the release notification for the current window is delivered only once. */ async()=>{
  const h=harness();enterCollection(h);
  const sceneReview={review_id:2,revision:3,state:'waiting_user',stage:'S2',artifact:'/workspace/scene.json',deadline:700};
  h.receipt('benchforge_stage_review',sceneReview);h.setReview(sceneReview);
  const runtime=h.create();await runtime.observe(h.agent);
  h.receipt('benchforge_pipeline_plan',executionRepair());
  assert.equal(h.view().plan,'/workspace/repaired-plan.json');assert.deepEqual(h.view().review,sceneReview);
  assert.equal(h.view().state,'waiting_user');assert.equal(h.view().stage,'S2');assert.equal(h.view().completed,1);
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,0);
  assert.equal(h.records.get(h.agent.id).plan,'/workspace/repaired-plan.json');
  assert.equal(h.records.get(h.agent.id).run,'/workspace/existing-run');
  h.setReview({...sceneReview,revision:4,state:'continued'});await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);assert.equal(h.sent[0].source.review.review_id,2);
  assert.match(h.sent[0].content[0].text,/plan=\/workspace\/repaired-plan\.json; run=\/workspace\/existing-run/);
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.receipt('benchforge_pipeline_plan',executionRepair({plan:'/workspace/repaired-again.json',
    review_revision:{kind:'execution_repair',review_reused:true,base_plan:'/workspace/repaired-plan.json'}}));
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);assert.equal(h.view().review.review_id,2);assert.equal(h.view().review.state,'continued');
  assert.equal(h.records.get(h.agent.id).plan,'/workspace/repaired-again.json');
  await runtime.dispose();
});

test('new plan receipts cannot reopen S1 after execution has entered a later stage',/** Verify that new tasks, contract changes, and unreleased plans after S2 cannot override the current production. */ ()=>{
  const base=executionRepair();
  const cases=[
    {review_revision:{...base.review_revision,kind:'contract_change'}},
    {review_revision:{...base.review_revision,kind:'new_task'}},
    {review_revision:{...base.review_revision,review_reused:false}},
    {review_revision:{...base.review_revision,base_plan:'/workspace/other-plan.json'}},
    {stage_review:{...base.stage_review,review_id:3}},
    ...['waiting_user','paused','needs_input','check_failed'].map(state=>({stage_review:{...base.stage_review,state,revision:10}})),
  ];
  for(const overrides of cases) {
    const h=harness();enterCollection(h);h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
    const receipt=executionRepair(overrides);h.receipt('benchforge_pipeline_plan',receipt);
    assert.equal(h.view().plan,'/workspace/plan.json');assert.equal(h.view().stage,'S3');assert.equal(h.view().state,'needs_repair');
    assert.equal(h.view().run,'/workspace/existing-run');assert.equal(h.view().completed,1);assert.equal(h.view().total,6);
    assert.equal(h.view().delivered,false);assert.equal(h.view().review,null);
  }
  const h=harness();enterCollection(h);
  h.receipt('benchforge_stage_review',{review_id:2,revision:3,state:'waiting_user',stage:'S2',artifact:'/workspace/scene.json',deadline:700});
  h.receipt('benchforge_pipeline_plan',executionRepair({
    review_revision:{...base.review_revision,kind:'contract_change',review_reused:false},
    stage_review:{...base.stage_review,review_id:3,state:'waiting_user'},
  }));
  assert.equal(h.view().stage,'S2');assert.equal(h.view().review.review_id,2);assert.equal(h.view().review.state,'waiting_user');
  assert.equal(h.view().run,'/workspace/existing-run');assert.equal(h.view().completed,1);
});

test('a stale S1 repair cannot reset progress after the current review was cleared',/** Verify that clearing the current review does not lose S1 version protection, and old patch receipts cannot regress stages or override plans. */ ()=>{
  const h=harness();enterCollection(h);const before=h.view(),base=executionRepair();
  h.receipt('benchforge_pipeline_plan',executionRepair({stage_review:{...base.stage_review,revision:8}}));
  for(const key of ['plan','run','state','stage','completed','total','review'])assert.deepEqual(h.view()[key],before[key],key);
});

test('plan validation and historical S1 reads preserve every execution stage',/** Verify that draft pre-checks and history queries for S2–S5 do not modify active execution and progress. */ ()=>{
  for(const stage of ['S2','S3','S4','S5']) {
    const h=harness();enterCollection(h);
    h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage,run:'/workspace/run',completed:1});
    const before=h.view();
    for(const receipt of [{state:'validated'}, {state:'needs_plan_revision',issues:['Fix draft field']},
        {state:'needs_template_selection'}]) {
      h.receipt('benchforge_pipeline_plan',receipt);
      for(const key of ['plan','run','state','stage','completed','total','review']) assert.deepEqual(h.view()[key],before[key],key);
    }
    h.receipt('benchforge_stage_review',executionRepair().stage_review);
    assert.equal(h.view().stage,stage);assert.equal(h.view().run,'/workspace/run');
  }
});

test('replay cannot regress a started stage after a newly saved replacement plan',/** Verify that a normal new plan receipt after historical S2 execution cannot clear the run and reopen S1. */ ()=>{
  const h=harness();enterCollection(h);const before=h.view();
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',
    plan:'/workspace/accidental-new-plan.json',total_steps:4,review_revision:{kind:'new_task',review_reused:false},
    stage_review:{review_id:2,stage:'S1',artifact:'/workspace/accidental-new-plan.json',deadline:900,state:'waiting_user'}});
  assert.equal(h.view().stage,'S3');assert.equal(h.view().run,before.run);
  assert.equal(h.view().state,'needs_repair');assert.equal(h.view().review,null);
  assert.match(h.view().error,/cannot be reset/);
});

test('a rejected replacement points at execution repair without arming S1 again',/** Verify that when the backend rejects an override, the original run continuation entry is used, old S1 displays are cleared, but completion is not falsely reported. */ async()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_pipeline_plan',{state:'needs_execution_repair',stage:'S2',
    plan:'/workspace/plan.json',run:'/workspace/run',completed:0,total_steps:4,error:'Repair current scene',
    review_revision:{kind:'new_task',applied:false}});
  assert.equal(h.view().stage,'S2');assert.equal(h.view().state,'needs_repair');
  assert.equal(h.view().run,'/workspace/run');assert.equal(h.view().review,null);
  const runtime=h.create();await runtime.observe(h.agent);
  assert.equal(h.timers.length,0);await runtime.dispose();
});

test('a real capture notice repairs historical S1 display but preserves an unreleased review',/** Verify that replaying real collection notifications can restore the S2 display for old conversations, while unreleased reviews are retained. */ ()=>{
  for(const state of ['elapsed','continued','waiting_user','paused','check_failed']) {
    const h=harness();h.plan();
    h.receipt('benchforge_stage_review',{review_id:1,stage:'S1',state,artifact:'/workspace/plan.json',deadline:400});
    h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_capture',state:'FAILED_FINAL',failed:true}}});
    if(['elapsed','continued'].includes(state)) {
      assert.equal(h.view().stage,'S2');assert.equal(h.view().review,null);
    } else {assert.equal(h.view().stage,'S1');assert.equal(h.view().review.state,state);}
    assert.equal(h.view().completed,0);
  }
});

test('release notices remain reusable after capture clears the current review without reopening S1',/** Verify that the S1 release obtained via standard lifecycle notifications can be reused for subsequent patches and does not reschedule the old window. */ async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setReview({review_id:1,revision:9,state:'continued',deadline:400,stage:'S1'});await runtime.refresh(h.agent.id);
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.receipt('benchforge_capture',{run_id:'sf_capture',state:'submitted'});
  h.receipt('benchforge_pipeline_plan',executionRepair());
  assert.equal(h.view().stage,'S2');assert.equal(h.view().state,'waiting_capture');assert.equal(h.view().review,null);
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.equal(h.records.get(h.agent.id).review,null);assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('long tool errors do not become model progress text',()=>{
  const h=harness();h.plan();const before=h.view().lastTextAt;
  h.setTime(160000);h.receipt('benchforge_scene_status',{state:'SUCCEEDED'});
  assert.equal(h.view().lastTextAt,before);
  assert.equal(h.view().state,'planned');
});

test('a synchronous review release does not schedule another automatic release',async t=>{
  const h=harness();
  let advances=0;
  const runtime=h.create(()=>{advances++;return {review_id:1,state:'continued',deadline:400,stage:'S1'};});
  t.after(()=>runtime.dispose());
  h.plan();
  h.setTime(400000);
  const released={review_id:1,state:'continued',deadline:400,stage:'S1',artifact:'/workspace/plan.json'};
  h.setReview(released);
  h.receipt('benchforge_stage_review',released);
  await runtime.observe(h.agent);
  await runtime.resume(h.agent);
  await h.fire();
  assert.equal(advances,0);
  assert.equal(h.sent.length,0);
});

test('review expiry continues the same plan exactly once across reload',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.agent.status='idle';h.setTime(400000);runtime=h.create();await runtime.resume(h.agent);await h.fire();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/plan=\/workspace\/plan.json/);
  await runtime.dispose();
});

test('an enqueued notice lost before log commit is recovered after reload',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);
  h.agent.status='idle';h.setTime(400000);await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,1);await runtime.dispose();
  h.agent.inbox.nextTurn=[];
  runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);
  h.event('user/message',h.sent.at(-1));h.agent.inbox.nextTurn=[];
  await runtime.dispose();runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);await runtime.dispose();
});

test('paused review and explicit cancellation never trigger continuation',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setTime(400000);h.setReview({id:1,state:'paused',deadline:400,stage:'S1'});
  await runtime.resume(h.agent);await h.fire();assert.equal(h.sent.length,0);
  h.setReview({id:1,state:'elapsed',deadline:400,stage:'S1'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
  await runtime.refresh(h.agent.id);assert.equal(h.sent.length,0);await runtime.dispose();
});

test('manual continue can fall back when the prior notice has already settled',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.agent.status='idle';h.setTime(400000);await runtime.resume(h.agent);await h.fire();
  h.event('user/message',h.sent[0]);h.agent.inbox.nextTurn=[];
  h.setReview({id:1,state:'continued',deadline:400,stage:'S1'});
  assert.equal(await runtime.refresh(h.agent.id),false);
  assert.equal(h.sent.length,1);await runtime.dispose();
});

test('only an unload interruption is recoverable automatically',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  h.agent.status='idle';h.setTime(401000);runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,1);await runtime.dispose();
});

test('a resumed native S2 turn reopens dispatch after host disposal only', () => {
  for (const [kind, expected] of [['disposed', 'running'], ['user', 'interrupted']]) {
    const h = harness();
    h.plan();
    h.receipt('benchforge_pipeline_run', {stage:'S2',state:'needs_evidence',run:'/workspace/run'});
    h.event('turn/end', {turn:1,reason:{kind:'aborted',reason:{kind}}});
    assert.equal(h.view().state, 'interrupted');
    h.event('turn/start', {turn:2});
    assert.equal(h.view().state, expected);
    assert.equal(h.view().plan, '/workspace/plan.json');
    assert.equal(h.view().run, '/workspace/run');
  }
});

test('a committed review notice does not suppress recovery after a later disposal',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);
  h.agent.status='idle';h.setTime(401000);await runtime.resume(h.agent);await h.fire();
  h.event('user/message',h.sent[0]);h.agent.inbox.nextTurn=[];
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  await runtime.dispose();runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);assert.match(h.sent[1].source.noticeKey,/disposal:/);
  h.event('user/message',h.sent[1]);h.agent.inbox.nextTurn=[];
  await runtime.dispose();runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);await runtime.dispose();
});

test('a released review and committed notice never override user cancellation',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setTime(401000);await runtime.resume(h.agent);await h.fire();
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.setReview({id:1,state:'continued',deadline:400,stage:'S1'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
  assert.equal(await runtime.refresh(h.agent.id),false);
  assert.equal(h.sent.length,1);await runtime.dispose();
});

test('startup restores only an expired active production session',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.cold();h.agent.status='idle';h.setTime(401000);runtime=h.create();runtime.start();await h.fire();
  assert.equal(h.restores(),1);assert.equal(h.sent.length,1);await runtime.dispose();
});

test('a persisted paused review does not activate a cold session',async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.cold();h.setTime(401000);h.setReview({id:1,state:'paused',deadline:400,stage:'S1'});
  runtime=h.create();runtime.start();await h.fire();
  assert.equal(h.restores(),0);assert.equal(h.sent.length,0);await runtime.dispose();
});

test('missing delivery gets a bounded stop-time reminder',async()=>{
  const h=harness();h.plan();const runtime=h.create();h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  await runtime.stopping({agent:h.agent,turn:1});await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/present/);
  await runtime.dispose();
});

test('read-only ordinary conversations do not acquire production lifecycle',async()=>{
  const h=harness();h.event('turn/start',{turn:1});h.receipt('benchforge_pipeline_catalog',{items:[]});
  h.setTime(600000);const runtime=h.create();await h.preStep(runtime);
  assert.equal(h.view().active,false);assert.equal(h.sent.length,0);assert.equal(h.records.size,0);await runtime.dispose();
});

test('ordinary follow-up chat does not inherit a completed task reminder',async()=>{
  const h=harness();h.plan();const runtime=h.create();
  h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  h.event('turn/start',{turn:2});h.setTime(600000);
  await h.preStep(runtime);await runtime.stopping({agent:h.agent,turn:2});
  assert.equal(h.sent.length,0);await runtime.dispose();
});

test('a rejected pre-step never changes admission or injects a progress message',async()=>{
  const h=harness();h.plan();h.setTime(600000);const runtime=h.create();
  const rejected={kind:'reject',reason:'paused'};
  assert.equal(await runtime.preStep({agent:h.agent},async()=>rejected),rejected);
  assert.equal(h.sent.length,0);assert.equal(h.records.size,0);await runtime.dispose();
});

test('unchanged production state does not rewrite domain storage on every tool',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  const initial=h.records.get(h.agent.id);
  h.event('tool/call',{name:'bash',callId:'shell',arguments:'{}'});await runtime.observe(h.agent);
  assert.equal(h.records.get(h.agent.id),initial);await runtime.dispose();
});

test('ordinary progress stays in the workbench even after silence or reload',async()=>{
  const h=harness();h.plan();const runtime=h.create();
  const input={source:{kind:'user'},content:[{type:'text',text:'Preserve original parameters'}]};
  const stale={source:{kind:'benchforge/production-progress'},content:[]};
  h.setTime(161000);
  const result=await runtime.preStep({agent:h.agent},async()=>({kind:'enter',messages:[input,stale]}));
  assert.deepEqual(result.messages,[input]);
  h.setTime(222000);h.setReview({id:1,state:'waiting_user',deadline:600,stage:'S1',revision:2});
  assert.deepEqual((await h.preStep(runtime)).messages,[]);
  assert.equal(h.records.get(h.agent.id).review.deadline,600);
  await runtime.dispose();
  const restored=h.create();
  h.setTime(590000);
  assert.deepEqual((await h.preStep(restored)).messages,[]);
  assert.deepEqual(h.sent,[]);
  await restored.dispose();
});

test('backend rounds advance with the browser closed, retain their deadline after reload, then resume once',async()=>{
  const h=harness();h.plan();let calls=0;
  /** Sequentially return multiple review windows and the final release status, verifying that timed progression respects the wait duration for each round. */
  const advance=async()=>{
    calls++;
    return calls===1 ? {state:'waiting_user',deadline:220,stage:'S1'} :
      calls===2 ? {state:'waiting_user',deadline:280,stage:'S1'} : {state:'elapsed',deadline:280,stage:'S1'};
  };
  let runtime=h.create(advance);await runtime.observe(h.agent);
  h.agent.status='idle';h.setTime(160000);await runtime.refresh(h.agent.id);
  assert.equal(h.records.get(h.agent.id).review.deadline,220);
  assert.equal(h.sent.length,0);await runtime.dispose();
  runtime=h.create(advance);await runtime.resume(h.agent);
  assert.equal(h.timers.at(-1).ms,60000);
  h.setTime(220000);await runtime.refresh(h.agent.id);
  assert.equal(h.records.get(h.agent.id).review.deadline,280);
  assert.equal(h.sent.length,0);
  h.setTime(280000);await runtime.refresh(h.agent.id);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/Three rounds of self-checks and waiting completed/);
  await runtime.dispose();
});

test('a pending backend check cannot cause a zero-delay timer spin',async()=>{
  const h=harness();h.plan();const runtime=h.create(async()=>({state:'waiting_user',deadline:100,stage:'S1'}));
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.ok(h.timers.at(-1).ms>=1000);assert.equal(h.sent.length,0);
  await runtime.dispose();
});

test('stale tool projections cannot reset a deadline already advanced by the backend',async()=>{
  const h=harness();h.plan();const runtime=h.create();
  h.setReview({id:1,state:'waiting_user',deadline:460,stage:'S1'});
  await runtime.observe(h.agent);
  assert.equal(h.view().review.deadline,400);
  assert.equal(h.records.get(h.agent.id).review.deadline,460);
  h.event('tool/call',{name:'read',callId:'draft',arguments:'{}'});
  await runtime.observe(h.agent);
  assert.equal(h.records.get(h.agent.id).review.deadline,460);
  await runtime.dispose();
});

test('failed artifact checks report the issue once without a production-resume notice',async()=>{
  const h=harness();h.plan();h.agent.status='idle';
  const runtime=h.create(async()=>({state:'check_failed',deadline:100,stage:'S1',last_check:{checked_at:160},
    check_failure:{error:'Saved collection source changed'}}));
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);assert.equal(h.sent[0].source.kind,'benchforge/production-check-failed');
  assert.match(h.sent[0].content[0].text,/Saved collection source changed/);
  assert.equal(h.records.get(h.agent.id).suspended,false);
  await runtime.dispose();
});

test('reload redelivers a failed check that was lost before its log commit', async()=>{
  const h=harness();h.plan();h.agent.status='idle';
  const failedReview={review_id:1,revision:2,state:'check_failed',deadline:100,stage:'S1',
    check_failure:{code:'source_changed',error:'Saved collection source changed'}};
  const make=()=>h.create(async()=>failedReview);
  let runtime=make();await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);
  await runtime.dispose();h.agent.inbox.nextTurn=[];
  runtime=make();runtime.start();await h.fire();
  assert.equal(h.sent.length,2);
  assert.equal(h.sent[0].source.noticeKey,h.sent[1].source.noticeKey);
  h.event('user/message',h.sent[1]);h.agent.inbox.nextTurn=[];
  await runtime.dispose();runtime=make();runtime.start();await h.fire();
  assert.equal(h.sent.length,2);
  await runtime.dispose();
});

test('committed release notices refresh the projection and durable observer without advancing stages',async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setReview({review_id:1,revision:9,state:'elapsed',deadline:400,stage:'S1'});
  await runtime.refresh(h.agent.id);
  assert.equal(h.view().review.state,'waiting_user'); // queued messages are not yet committed
  assert.equal(h.records.get(h.agent.id).review.state,'elapsed');
  const message=h.sent.at(-1);
  assert.equal(message.source.review.revision,9);
  h.event('user/message',message);
  assert.equal(h.view().review.state,'elapsed');assert.equal(h.view().state,'running');
  assert.equal(h.view().stage,'S1');assert.equal(h.view().completed,0);assert.equal(h.view().delivered,false);
  await runtime.dispose();
});

test('a newly released review emits one actionable event and updates the projection',async()=>{
  const h=harness();h.plan();const runtime=h.create();
  assert.deepEqual((await h.preStep(runtime)).messages,[]);
  h.setReview({review_id:1,revision:8,state:'continued',deadline:400,stage:'S1'});
  const changed=await h.preStep(runtime);
  assert.equal(changed.messages.length,1);
  assert.equal(changed.messages[0].source.kind,'benchforge/production-resume');
  assert.equal(changed.messages[0].source.review.state,'continued');
  assert.doesNotMatch(changed.messages[0].content[0].text,/state=waiting_user/);
  h.event('user/message',changed.messages[0]);
  assert.equal(h.view().state,'running');assert.equal(h.view().review.revision,8);
  assert.equal((await h.preStep(runtime)).messages.length,0);
  await runtime.dispose();
});

test('unstructured, obsolete and out-of-order notices cannot release a newer review',()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_stage_review',{review_id:2,revision:7,state:'paused',stage:'S2',artifact:'/workspace/scene.json',deadline:400});
  const source={kind:'benchforge/production-resume',noticeKey:'old',previousReviewId:1,
    review:{review_id:1,revision:20,state:'elapsed',stage:'S1',artifact:'/workspace/plan.json',deadline:100}};
  h.event('user/message',{source});
  assert.equal(h.view().state,'paused');assert.equal(h.view().review.review_id,2);
  h.event('user/message',{source:{...source,noticeKey:'stale',previousReviewId:2,
    review:{...source.review,review_id:2,revision:6,stage:'S2'}}});
  assert.equal(h.view().review.state,'paused');assert.equal(h.view().review.revision,7);
  h.event('user/message',{source:{kind:'benchforge/production-continue',noticeKey:'prose'},
    content:[{type:'text',text:'The timer elapsed and all checks passed.'}]});
  assert.equal(h.view().state,'paused');
});

test('continue recovery carries authoritative release and never mistakes a stale pause for a blocker',async()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_stage_review',{review_id:1,revision:3,state:'paused',stage:'S1',artifact:'/workspace/plan.json',deadline:400});
  h.setReview({review_id:1,revision:4,state:'continued',deadline:400,stage:'S1'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Ready to continue.'}]}});
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);assert.equal(h.sent[0].source.kind,'benchforge/production-resume');
  assert.match(h.sent[0].content[0].text,/benchforge_pipeline_run/);
  h.event('user/message',h.sent[0]);assert.equal(h.view().state,'running');
  await runtime.dispose();
});

test('a successful canonical retry clears its own error but unrelated successes do not',()=>{
  const h=harness();h.plan();
  h.event('tool/call',{name:'benchforge_scene_preflight',callId:'relative',arguments:'{"scene_program_path":"tasks/scene.json"}'});
  h.event('tool/result',{message:{toolCallId:'relative',isError:true,content:[{type:'text',text:'Relative path was not found'}]}});
  h.receipt('benchforge_scene_status',{state:'RUNNING'});
  assert.equal(h.view().error,'Relative path was not found');
  h.receipt('benchforge_pipeline_status',{state:'running'});
  assert.equal(h.view().error,'Relative path was not found');
  h.event('tool/call',{name:'benchmarkforge_scene_preflight',callId:'absolute',arguments:'{"scene_program_path":"/workspace/tasks/scene.json"}'});
  h.event('tool/result',{meta:{benchforgeInvocation:{resolved:{name:'benchforge_scene_preflight',arguments:{workspace:'/workspace'}}}},
    message:{toolCallId:'absolute',content:[{type:'text',text:JSON.stringify({schema:'benchforge.scene-diagnostics/v1',status:'blocked',passed:false})}]}});
  assert.equal(h.view().error,'');assert.equal(h.view().state,'planned');assert.equal(h.view().completed,0);
});

test('an earlier concurrent success cannot erase a newer failed invocation',()=>{
  const h=harness();h.plan();
  h.event('tool/call',{name:'benchforge_scene_preflight',callId:'older',arguments:'{}'});
  h.event('tool/call',{name:'benchforge_scene_preflight',callId:'newer',arguments:'{}'});
  h.event('tool/result',{message:{toolCallId:'newer',isError:true,content:[{type:'text',text:'Newer input missing'}]}});
  h.event('tool/result',{message:{toolCallId:'older',content:[{type:'text',text:'{"passed":true}'}]}});
  assert.equal(h.view().error,'Newer input missing');
  h.receipt('benchforge_scene_preflight',{passed:true});
  assert.equal(h.view().error,'');
});

test('older tool receipts cannot downgrade a committed review notice or a newer review window',()=>{
  const h=harness();h.plan();
  h.event('user/message',{source:{kind:'benchforge/production-resume',noticeKey:'release',previousReviewId:1,
    review:{review_id:1,revision:9,state:'continued',stage:'S1',artifact:'/workspace/plan.json',deadline:400}}});
  for(const name of ['benchforge_stage_review','benchforge_pipeline_run']) {
    const review={review_id:1,revision:8,state:'waiting_user',stage:'S1',artifact:'/workspace/plan.json',deadline:700};
    h.receipt(name,name==='benchforge_stage_review'?review:{state:'waiting_user',stage_review:review});
    assert.equal(h.view().review.revision,9);assert.equal(h.view().state,'running');
  }
  h.receipt('benchforge_stage_review',{review_id:2,revision:1,state:'waiting_user',stage:'S2',artifact:'/workspace/scene.json',deadline:800});
  h.receipt('benchforge_stage_review',{review_id:1,revision:12,state:'continued',stage:'S1',artifact:'/workspace/plan.json',deadline:400});
  assert.equal(h.view().review.review_id,2);assert.equal(h.view().state,'waiting_user');assert.equal(h.view().stage,'S2');
  h.receipt('benchforge_stage_review',{review_id:2,revision:2,state:'check_failed',stage:'S2',artifact:'/workspace/scene.json',deadline:800});
  assert.equal(h.view().review.state,'check_failed');assert.equal(h.view().completed,0);
});

test('accepted parallel scene submissions remain visible until their individual outcomes arrive',()=>{
  const h=harness();h.plan();
  for (const name of ['A','B','C']) {
    const run='sf_'+name;
    h.event('tool/call',{callId:run,name:'benchforge_capture',arguments:JSON.stringify({name})});
    h.event('tool/result',{message:{toolCallId:run,content:[{type:'text',text:JSON.stringify({
      run_id:run,state:'submitted',submission_accepted:true,watch:{accepted:true,background:true}
    })}]}});
  }
  h.event('turn/end',{reason:{kind:'completed'}});
  assert.equal(h.view().state,'waiting_capture');
  assert.deepEqual(h.view().pendingCaptures.map(row=>row.name),['A','B','C']);
  h.event('turn/start',{turn:2});
  for (const [name,remaining] of [['A',['B','C']],['C',['B']],['B',[]]]) {
    h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_'+name,state:'SUCCEEDED'}}});
    assert.deepEqual(h.view().pendingCaptures.map(row=>row.name),remaining);
    assert.equal(h.view().stage,'S2');assert.equal(h.view().workflowTurn,2);
  }
  h.event('turn/end',{reason:{kind:'max-tokens'}});
  assert.equal(h.view().stopReason,'max-tokens');
  h.event('turn/start',{turn:3});
  assert.equal(h.view().stopReason,'');
});

test('a truncated run receipt completes production from compact metadata and stops after delivery',async()=>{
  const h=harness(),runtime=h.create();h.plan();
  h.receipt('benchforge_stage_review',{stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
  h.event('tool/call',{name:'benchforge_pipeline_artifacts',callId:'call-read-error',arguments:'{"workspace":"/workspace"}'});
  h.event('tool/result',{message:{source:{callId:'call-read-error'},isError:true,content:[{type:'text',text:'only listed evidence and public export files may be read'}]}});
  assert.match(h.view().error,/only listed/);
  const steps={package:{state:'completed',result:{}},questions:{state:'completed',result:{}},
    collection:{state:'completed',result:{stage:'S3'}},accepted_scenes:{state:'completed',result:{stage:'S2'}}};
  const full={run:'/workspace/pipeline_run',state:'completed',steps,total_steps:4,production_contract:'benchforge.production-stages/v1'};
  h.event('tool/call',{name:'benchforge_pipeline_run',callId:'call-truncated',arguments:'{"workspace":"/workspace"}'});
  h.event('tool/result',{meta:{benchforgeReceipt:full},message:{source:{callId:'call-truncated'},
    content:[{type:'text',text:JSON.stringify(full).slice(0,60)+' [...] (Omitted 102924 bytes.)'}]}});
  assert.equal(h.view().state,'completed');
  assert.equal(h.view().completed,4);
  assert.equal(h.view().error,'');
  h.event('assistant/message',{message:{content:[{type:'text',text:'Dataset generated.'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent.at(-1).content[0].text,/present/);
  h.event('user/message',h.sent.at(-1));h.agent.inbox.nextStep=[];
  h.receipt('benchforge_pipeline_status',{run:'/workspace/pipeline_run',state:'completed',steps});
  h.event('assistant/message',{message:{content:[{type:'text',text:'Status reviewed.'}]}});
  const sent=h.sent.length;
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,sent);
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,sent);
  await runtime.dispose();
});

test('diagnostic calls cannot extend the stop retry budget in S1 through S5',async t=>{
  for(const stage of ['S1','S2','S3','S4','S5']) {
    const h=harness(),runtime=h.create();
    t.after(()=>runtime.dispose());
    h.plan();
    h.setReview({stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
    h.receipt('benchforge_stage_review',{stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
    if(stage!=='S1')h.receipt('benchforge_pipeline_run',{state:'running',stage,run:'/workspace/run'});
    for(let attempt=0;attempt<3;attempt++) {
      h.receipt('benchforge_pipeline_status',{state:'running',stage,run:h.view().run});
      h.event('assistant/message',{message:{content:[{type:'text',text:'Continue checking.'}]}});
      if(attempt===2) {
        await assert.rejects(runtime.stopping({agent:h.agent,turn:1}),{
          code:'BENCHFORGE_PRODUCTION_INCOMPLETE',message:/automatically resumed at the same point 2 times/,
        });
      } else {
        await runtime.stopping({agent:h.agent,turn:1});
        h.event('user/message',h.agent.inbox.nextStep.shift());
      }
    }
    assert.equal(h.sent.length,2,stage);
  }
});

/** Construct production sessions that have passed S5 review and are confirmed complete by run receipts. */
function completeRun(h) {
  h.plan();
  h.receipt('benchforge_stage_review',{stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
  h.receipt('benchforge_stage_review',{stage:'S5',review_id:5,state:'elapsed',artifact:'/workspace/package',deadline:900});
  const steps={package:{state:'completed',result:{}},questions:{state:'completed',result:{}},
    collection:{state:'completed',result:{}},accepted_scenes:{state:'completed',result:{}}};
  h.receipt('benchforge_pipeline_run',{run:'/workspace/pipeline_run',state:'completed',steps,total_steps:4,production_contract:'benchforge.production-stages/v1'});
  assert.equal(h.view().state,'completed');assert.equal(h.view().stage,'S5');
}

test('presenting drafts or partial packages never marks an unfinished production run delivered',()=>{
  const h=harness();
  enterCollection(h);
  h.event('deliverables/presented',{files:[{path:'/workspace/draft.md'}]});
  assert.equal(h.view().delivered,false);
  h.receipt('benchforge_pipeline_run',{state:'needs_input',stage:'S5',run:'/workspace/existing-run',
    steps:{package_1:{state:'completed'},package_2:{state:'needs_input'}}});
  h.event('deliverables/presented',{files:[{path:'/workspace/partial.zip'}]});
  assert.equal(h.view().delivered,false);
  h.receipt('benchforge_pipeline_run',{state:'completed',stage:'S5',run:'/workspace/existing-run'});
  assert.equal(h.view().delivered,false);
  h.event('deliverables/presented',{files:[]});
  assert.equal(h.view().delivered,false);
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  assert.equal(h.view().delivered,true);
});

test('terminal run and delivery survive late results, review controls, abort and follow-up turns',async()=>{
  const h=harness(),runtime=h.create();completeRun(h);
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',run:'/workspace/pipeline_run',steps:{}});
  h.receipt('benchforge_stage_review',{state:'check_failed',stage:'S3',review_id:10,artifact:'/workspace/S3.json',deadline:900});
  h.receipt('benchforge_scene_blocker',{state:'blocked',reason:'late scene job'});
  h.receipt('benchforge_pipeline_plan',{state:'needs_execution_repair',run:'/workspace/pipeline_run',stage:'S3'});
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan.json'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  h.event('turn/start',{turn:2});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'View results'}]});
  assert.deepEqual([h.view().state,h.view().completed,h.view().delivered,h.view().error],['completed',4,true,'']);
  const stale={source:{kind:'benchforge/production-resume'},content:[]};
  const fresh={source:{kind:'user'},content:[{type:'text',text:'View results'}]};
  const decision=await runtime.preStep({agent:h.agent},async()=>({kind:'enter',messages:[stale,fresh]}));
  assert.deepEqual(decision.messages,[fresh]);
  await runtime.stopping({agent:h.agent,turn:2});
  assert.equal(h.sent.length,0);await runtime.dispose();
});

test('reload delivers the completed original run after its uncommitted handoff was lost',async()=>{
  const h=harness();completeRun(h);
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  h.agent.status='idle';
  let runtime=h.create();await runtime.resume(h.agent);await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,1);
  assert.equal(h.sent[0].source.completedDelivery,true);
  assert.match(h.sent[0].content[0].text,/\/workspace\/pipeline_run/);
  await runtime.dispose();h.agent.inbox.nextTurn=[];
  runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);
  assert.equal(h.sent[0].source.noticeKey,h.sent[1].source.noticeKey);
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});h.agent.inbox.nextTurn=[];
  await runtime.dispose();runtime=h.create();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,2);
  await runtime.dispose();
});

test('reload reconciles an interrupted pipeline without reopening a previous review',async()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_pipeline_run',{stage:'S4',state:'needs_evidence',run:'/workspace/original-run'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  h.agent.status='idle';
  let reconciled=0;
  const runtime=h.create(undefined,async()=>{reconciled++;});
  await runtime.resume(h.agent);await runtime.resume(h.agent);await h.fire();
  assert.equal(reconciled,1);
  assert.equal(h.sent.length,1);
  assert.match(h.sent[0].content[0].text,/\/workspace\/original-run/);
  await runtime.dispose();
});

test('old timer rechecks completion after async capture reconciliation',async()=>{
  const h=harness();h.plan();
  const runtime=h.create(undefined,()=>h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'}));
  await runtime.observe(h.agent);h.setTime(401000);
  await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,0);assert.equal(h.records.get(h.agent.id).suspended,true);
  await runtime.dispose();
});

test('same run status path closes the task and full step count cannot release a pending S5',()=>{
  const h=harness();h.plan();
  const steps={package:{state:'completed'}};
  h.receipt('benchforge_pipeline_run',{run:'./run',state:'waiting_user',steps,total_steps:1,
    stage_review:{review_id:5,state:'waiting_user',stage:'S5',artifact:'/workspace/S5.json',deadline:500}});
  h.receipt('benchforge_pipeline_status',{run:'/workspace/other',state:'completed',steps});
  assert.equal(h.view().state,'waiting_user');
  h.receipt('benchforge_pipeline_plan',{state:'planned',plan:'/workspace/unrelated',production_contract:'benchforge.production-stages/v1'});
  assert.notEqual(h.view().plan,'/workspace/unrelated');
  h.receipt('benchforge_pipeline_status',{run:'/workspace/run',state:'completed',steps});
  assert.equal(h.view().state,'completed');
});

test('status recovers a lost first run receipt only for the confirmed plan and its default run',async()=>{
  const h=harness(),runtime=h.create();h.plan();
  const receipt={state:'completed',production_contract:'benchforge.production-stages/v1',source_plan:'/workspace/plan.json',
    run:'/workspace/pipeline_run',total_steps:1,steps:{package:{state:'completed'}}};
  h.receipt('benchforge_pipeline_status',{...receipt,source_plan:'/workspace/other.json'});
  h.receipt('benchforge_pipeline_status',{...receipt,run:'/workspace/previous_run'});
  assert.notEqual(h.view().state,'completed');
  h.receipt('benchforge_pipeline_status',receipt);
  assert.equal(h.view().state,'completed');
  assert.equal(h.view().stage,'S5');
  assert.equal(h.view().completed,1);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  const staleReminder=h.sent[0];
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  const decision=await runtime.preStep({agent:h.agent,signal:new AbortController().signal},
    async()=>({kind:'enter',messages:[staleReminder]}));
  assert.deepEqual(decision.messages,[]);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('completed run permits a confirmed new batch and ignores a prior in-flight receipt',()=>{
  const h=harness();completeRun(h);h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  h.event('tool/call',{name:'benchforge_pipeline_run',callId:'old',arguments:'{}'});
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/new.json',total_steps:4,
    review_revision:{kind:'new_task'},stage_review:{review_id:7,stage:'S1',state:'waiting_user',artifact:'/workspace/new.json',deadline:500}});
  h.event('tool/result',{message:{source:{callId:'old'},content:[{type:'text',text:JSON.stringify({run:'/workspace/old',state:'completed'})}]}});
  assert.deepEqual([h.view().state,h.view().plan,h.view().completed,h.view().delivered],['planned','/workspace/new.json',0,false]);
});

test('formal stage completion takes precedence over stale drafts, child activity and failed scene jobs',()=>{
  const {stageState}=createWorkbenchState({});
  const run={state:'completed',steps:[{stage:'S2',state:'completed',uses:'scene.acceptance'},
    {stage:'S3',state:'completed',uses:'collection.validate'},{stage:'S4',state:'completed',uses:'templates.produce'}]};
  assert.equal(stageState('S2',run,null,[],null,[],{state:'waiting'}),'completed');
  assert.equal(stageState('S3',run,{state:'FAILED_FINAL',tasks:[{stage:'S3',state:'FAILED_FINAL'}]}),'completed');
  assert.equal(stageState('S4',run,null,[],null,[],null,{state:'failed'}),'completed');
});

test('reading released reviews or running extra captures after completion keeps the run completed',()=>{
  const h=harness();completeRun(h);
  h.receipt('benchforge_stage_review',{stage:'S5',review_id:5,state:'elapsed',artifact:'/workspace/package',deadline:900});
  assert.equal(h.view().state,'completed');
  h.receipt('benchforge_capture',{run_id:'sf_extra',state:'submitted'});
  assert.equal(h.view().state,'completed');assert.equal(h.view().stage,'S5');
  h.event('user/message',{source:{kind:'benchforge/capture-watch',capture:{run_id:'sf_extra',state:'SUCCEEDED',workflow:'scene',failed:false}}});
  assert.equal(h.view().state,'completed');assert.equal(h.view().error,'');
});

test('a completed run accepts a new plan for the next batch',()=>{
  const h=harness();completeRun(h);
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan-2.json',total_steps:4,
    review_revision:{kind:'new_task'},stage_review:{review_id:6,stage:'S1',artifact:'/workspace/plan-2.json',deadline:1200,state:'waiting_user'}});
  assert.equal(h.view().state,'planned');assert.equal(h.view().stage,'S1');assert.equal(h.view().plan,'/workspace/plan-2.json');
  assert.equal(h.view().run,'');assert.equal(h.view().completed,0);assert.equal(h.view().delivered,false);
});

test('a delivered run receives no progress reminder or further work instruction',async()=>{
  const h=harness(),runtime=h.create();completeRun(h);
  h.event('assistant/message',{message:{content:[]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent.at(-1).content[0].text,/present/);
  assert.doesNotMatch(h.sent.at(-1).content[0].text,/Actions not yet executed/);
  h.event('user/message',h.sent.at(-1));h.agent.inbox.nextStep=[];
  h.event('deliverables/presented',{files:[{path:'/workspace/public.zip'}]});
  h.setTime(400000);
  const result=await h.preStep(runtime);
  assert.equal(result.messages.some(message=>message.source?.kind==='benchforge/production-progress'),false);
  await runtime.dispose();
});


test('only the explicit user production event can bind an independent S1 after needs_evidence', () => {
  const h=harness(); enterCollection(h);
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  const text=createWorkbenchState({}).productionRequest({mode:'new', objective:'Independent testing',count:10,capability:''});
  const request={source:{kind:'user'},content:[{type:'text',text}]};
  const old=h.view(), seq=h.event('user/message',request).seq;
  const plan='/workspace/new/plan.json', receipt={state:'planned',production_contract:'benchforge.production-stages/v1',
    plan,total_steps:4,review_revision:{kind:'new_task',review_reused:false,user_request_seq:seq},
    stage_review:{stage:'S1',artifact:plan,review_id:2,state:'waiting_user',deadline:900}};
  h.receipt('benchforge_pipeline_plan',{...receipt,review_revision:{...receipt.review_revision,user_request_seq:seq-1}});
  assert.equal(h.view().run,old.run);
  h.receipt('benchforge_pipeline_plan',receipt);
  assert.equal(h.view().plan,plan); assert.equal(h.view().run,''); assert.equal(h.view().stage,'S1');
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S2',plan,run:'/workspace/new/run'});
  h.receipt('benchforge_pipeline_plan',receipt);
  assert.equal(h.view().run,'/workspace/new/run');
  for(const message of [productionRequest, {...request,source:{kind:'benchforge/production-resume'}},
    {...productionRequest,content:[{type:'text',text:'Please apply the following requirements to the production task in the current session:\n'+request.content[0].text}]}]){
    const id=h.event('user/message',message).seq;
    h.receipt('benchforge_pipeline_plan',{...receipt,review_revision:{...receipt.review_revision,user_request_seq:id}});
    assert.equal(h.view().run,'/workspace/new/run');
  }
});

/** Exercise the same recovery used by the production Host. */
function outputRecovery(h) {
  return createOutputLimitRecovery({
    projection: {stateOf: () => h.events.reduce((state, event) => outputLimitProjection.apply(state, event),
      outputLimitProjection.init())},
    createMessage: value => value,
    maxRecoveries: 2,
    canRecover: () => !['waiting_user', 'paused', 'needs_input', 'check_failed'].includes(h.view().review?.state),
  });
}

test('output limit resumes the same S1 draft once at idle and respects the recovery budget',()=>{
  const h=harness(),runtime=outputRecovery(h);
  h.event('turn/start',{turn:1});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:
    'Please actually execute one BenchForge evaluation dataset production task, IMU\nproduction_action=new\nexecution_mode=production;quantity_contract=exact'}]});
  h.receipt('benchforge_pipeline_plan',{state:'needs_plan_revision',issues:['Missing theme IDs']});
  for(let turn=1;turn<=3;turn++){
    h.event('turn/end',{turn,reason:{kind:'max-tokens'}});
    runtime.recover(h.agent);
    assert.equal(h.sent.length,turn-1);
    h.agent.status='idle';
    runtime.recover(h.agent);
    runtime.recover(h.agent);
    assert.equal(h.sent.length,Math.min(turn,2));
    if(turn===3)break;
    assert.match(h.sent.at(-1).content[0].text,/continue/);
    h.agent.status='running';
    h.event('turn/start',{turn:turn+1});
    h.event('user/message',h.agent.inbox.nextTurn.shift());
    assert.equal(h.view().workflowTurn,turn+1);
  }
});

test('output limit leaves a paused review and queued user turn in control',()=>{
  const h=harness(),runtime=outputRecovery(h);
  h.plan();
  h.event('turn/end',{turn:1,reason:{kind:'max-tokens'}});
  h.agent.status='idle';
  runtime.recover(h.agent);
  assert.deepEqual(h.sent,[]);
  const queued=harness(),queuedRuntime=outputRecovery(queued);
  queued.event('turn/start',{turn:1});
  queued.event('user/message',{source:{kind:'user'},content:[{type:'text',text:
    'Please actually execute one BenchForge evaluation dataset production task, IMU\nproduction_action=new\nexecution_mode=production;quantity_contract=exact'}]});
  queued.event('turn/end',{turn:1,reason:{kind:'max-tokens'}});
  queued.agent.status='idle';
  queued.agent.inbox.nextTurn.push({source:{kind:'user'}});
  queuedRuntime.recover(queued.agent);
  assert.deepEqual(queued.sent,[]);
});


test('external S2 evidence wait stays subscribed without a suspended flag',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S2',run:'/workspace/run'});
  const record=await runtime.observe(h.agent);
  assert.equal(record.suspended,false);
  assert.equal(record.waitState,'evidence');
  assert.equal(record.workflowState,'needs_evidence');
  assert.equal(h.sent.length,0);
  await runtime.dispose();
});

test('notification member acknowledgements survive changing handoff groups and scene revisions',()=>{
  let state=productionProjection.init({cwd:'/workspace'});
  const event=(seq,keys)=>({type:'user/message',seq,data:{source:{kind:'benchforge/s2-receipts',
    noticeKey:'group-'+seq,noticeKeys:keys},content:[]}});
  state=productionProjection.apply(state,event(1,['handoff-A','scene-1/rev-0']));
  state=productionProjection.apply(state,event(2,['handoff-B','scene-1/rev-1']));
  assert.ok(state.notices.includes('handoff-A'));
  assert.ok(state.notices.includes('handoff-B'));
  assert.ok(state.notices.includes('scene-1/rev-0'));
  assert.ok(state.notices.includes('scene-1/rev-1'));
});


test('disposed turn recovery restores every stage while preserving explicit review controls',()=>{
  for(const stage of ['S1','S2','S3','S4','S5']) {
    let state=productionProjection.init({cwd:'/workspace'});
    state={...state,view:{...state.view,active:true,plan:'/workspace/plan.json',run:'/workspace/run',
      state:'running',stage,turn:1,workflowTurn:1}};
    state=productionProjection.apply(state,{type:'turn/end',seq:1,data:{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}}});
    assert.equal(state.view.state,'interrupted');
    const restored=productionProjection.apply(state,{type:'turn/start',seq:2,data:{turn:2}});
    assert.equal(restored.view.state,'running',stage);
    assert.equal(restored.view.workflowTurn,2);
    const paused=productionProjection.apply({...state,view:{...state.view,review:{
      review_id:1,stage,state:'paused',artifact:'/workspace/plan.json',deadline:100,
    }}},{type:'turn/start',seq:2,data:{turn:2}});
    assert.equal(paused.view.state,'paused',stage);
  }
});


test('an unloaded production pre-step returns its existing compaction decision without reading closed state',async()=>{
  let release,started,reads=0;
  const ready=new Promise(resolve=>started=resolve);
  const next=new Promise(resolve=>release=resolve);
  const runtime=createProductionLifecycle({
    projection:{stateOf:()=>{reads++;throw Error('closed projection');}},
    table:{get:()=>{reads++;throw Error("domain 'benchforge_production' is closed");}},
    agents:{get:()=>undefined},createMessage:value=>value,readReview:async()=>undefined,
  });
  const decision={kind:'enter',messages:[{content:[{type:'text',text:'existing checkpoint'}]}]};
  const pending=runtime.preStep({agent:{id:'original-owner'},signal:new AbortController().signal},async()=>{started();return next;});
  await ready;
  await runtime.dispose();
  release(decision);
  assert.equal(await pending,decision);
  await runtime.resume({id:'original-owner'});
  await runtime.stopping({agent:{id:'original-owner'}});
  assert.equal(reads,0);
});

test('historical replacements leave the production projection and pending canonical call unchanged',()=>{
  for(const surfaceOp of ['replace',{op:'replace',startSeq:1,endSeq:2}]) {
    let state=productionProjection.init({cwd:'/workspace'});
    state=productionProjection.apply(state,{seq:1,type:'tool/call',data:{
      callId:'plan',name:'benchforge_pipeline_plan',arguments:'{}'}});
    const event={seq:2,type:'tool/result',data:{message:{toolCallId:'plan',content:[{type:'text',
      text:JSON.stringify({state:'planned',plan:'/workspace/plan.json',production_contract:'benchforge.production-stages/v1'})}]}}};
    assert.equal(productionProjection.apply(state,{...event,surfaceOp}),state);
    const completed=productionProjection.apply(state,event);
    assert.equal(completed.view.plan,'/workspace/plan.json');
    assert.equal(completed.calls.plan,undefined);
  }
});


test('committed work defers the question and resumes the exact scope after disconnect', async t => {
  const fixture = harness();
  const runtime = fixture.create();
  t.after(() => runtime.dispose());
  fixture.plan();
  fixture.agent.status = 'idle';
  for (const [index, stage, operation, binding] of [
    [1,'S3','collect_evidence','evidence_by_step'],
    [2,'S4','repair_questions','question_evidence_by_step'],
    [3,'S5','supply_counterfactuals','question_quality_controls'],
  ]) {
    const step = 'shard_'+index;
    fixture.receipt('benchforge_pipeline_run',{
      state:index===3?'needs_input':'needs_evidence',stage,run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:index,next_action:'repair',due_at:null,
        certified:1,authored:1,delivered:0,target:2,issues:{},quantity_status:'unmet',
        recovery_work:{revision:index,progress:[index,0,0],tasks:[{
          id:step+'/'+operation,operation,step,target_step:step,scope:{rows:[1]},checks:[],
          completion:{tool:'benchforge_pipeline_run',binding,step},
        }]},
      },
    });
    const deferred = deferRecoveryQuestion(fixture.view());
    assert.equal(deferred.isError,true);
    assert.equal(deferred.meta.state,'continue_production');
    assert.equal(deferred.meta.recovery_revision,index);
    assert.match(deferred.content[0].text,new RegExp(operation));
    assert.equal(deferRecoveryQuestion({...fixture.view(),review:{state:'waiting_user'}}).meta.recovery_revision,undefined);
    assert.equal(deferRecoveryQuestion({...fixture.view(),state:'paused'}).meta.recovery_revision,undefined);
    runtime.resumeRecovery(fixture.agent);
    runtime.resumeRecovery(fixture.agent);
    assert.equal(fixture.sent.length,index);
    const message = fixture.agent.inbox.nextTurn.shift();
    assert.match(message.content[0].text,new RegExp(binding));
    fixture.event('user/message',message);
  }
});

test('infrastructure failure suspends generation until the same run recovers', async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  const run='/workspace/run';
  h.receipt('benchforge_pipeline_run',{state:'needs_infrastructure',stage:'S3',run,next:'Restore provider'});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
  assert.equal(h.view().serviceBlock.reason,'Restore provider');
  h.receipt('benchforge_pipeline_run',{state:'running',stage:'S3',run});
  assert.equal(h.view().serviceBlock,null);
});

test('a checkpoint after a review schedules one same-run retry', async t=>{
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  const decision={schema:'benchforge.decision/v2',state_rev:7,next_action:'wait',
    due_at:new Date(115000).toISOString(),certified:1,authored:0,delivered:0,target:2,
    issues:{},quantity_status:'incomplete'};
  h.receipt('benchforge_pipeline_run',{state:'waiting',checkpoint:'soft_timeout',
    stage:'S3',run:'/workspace/run',decision});
  await runtime.stopping({agent:h.agent,turn:1});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.view().review,null);
  assert.deepEqual(h.timers.map(timer=>timer.ms),[15000]);
  h.setTime(115000);
  h.timers[0].fn();
  assert.equal(h.sent.length,1);
});

test('an unobserved in-flight operation gets one status check across revision changes', async t => {
  const h = harness();
  const runtime = h.create();
  t.after(() => runtime.dispose());
  h.plan();
  h.agent.status = 'idle';
  const pending = state_rev => h.receipt('benchforge_pipeline_run',{
    state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev,next_action:'await_receipt',in_flight:['active'],
      due_at:null,certified:1,authored:0,delivered:0,target:2,issues:{},quantity_status:'unmet'},
  });
  pending(1);
  await runtime.stopping({agent:h.agent,turn:1});
  runtime.resumeRecovery(h.agent);
  pending(2);
  assert.equal(h.sent.length,0);
  assert.equal(h.timers.length,1);
  h.timers.shift().fn();
  const message = h.agent.inbox.nextTurn.shift();
  assert.match(message.content[0].text,/benchforge_pipeline_status/);
  h.event('user/message',message);
  pending(3);
  runtime.resumeRecovery(h.agent);
  assert.equal(h.timers.length,0);
  assert.equal(h.sent.length,1);
});

test('a restored production summary omits cleared optional fields and retains explicit values', () => {
  const state = productionProjection.init({cwd: '/workspace'});
  const saved = {...state, view:{...state.view, decision:undefined, repairProgress:undefined,
    serviceBlock:null, trajectoryProgress:0, pendingCaptures:[]}};
  const view = productionProjection.wire.viewSchema.parse(productionProjection.wire.view(saved));
  assert.deepEqual(view, JSON.parse(JSON.stringify(view)));
  assert.equal(view.serviceBlock, null);
  assert.equal(view.trajectoryProgress, 0);
  assert.equal(Object.hasOwn(view, 'decision'), false);
  assert.ok(Object.hasOwn(saved.view, 'decision'));
});

test('the first automatic runner receipt survives an immediate gateway failure',async t=>{
  const h=harness(undefined,undefined,{readExecution:async()=>({source_plan:'/workspace/plan.json',
    state:'needs_evidence',decision:{state_rev:2,contract_rev:1,next_action:'dispatch'}})});
  const runtime=h.create();
  t.after(()=>runtime.dispose());
  h.event('turn/start',{turn:1});
  const request=createWorkbenchState({}).productionRequest({mode:'new',objective:'Produce questions',count:4,capability:''});
  const seq=h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:request}]}).seq;
  const plan='/workspace/plan.json',run='/workspace/pipeline_run';
  const receipt={state:'planned',production_contract:'benchforge.production-stages/v1',plan,
    review_revision:{kind:'new_task',user_request_seq:seq},stage_review:{review_id:1,stage:'S1',
      artifact:plan,deadline:400,state:'elapsed',continuation_mode:'automatic'},
    runner_start:{state:'needs_evidence',stage:'S3',run,resume:{plan,run}}};
  h.event('tool/call',{name:'benchforge_pipeline_plan',callId:'auto',arguments:'{}'});
  h.event('tool/result',{message:{toolCallId:'auto',content:[]},meta:{benchforgeReceipt:receipt}});
  h.event('turn/end',{turn:1,reason:{kind:'error',error:{code:'SERVER',message:'503: busy'}}});
  h.agent.status='idle';
  await runtime.trackReceipt(h.agent);
  await h.timers.shift().fn();
  assert.equal(h.sent.length,1);
  assert.match(h.sent[0].content[0].text,/pipeline_status.*pipeline_run/);
});

test('a deferred receipt, undelivered release and unchanged dispatch keep distinct retry semantics',async t=>{
  for (const action of ['wait','released','dispatch']) {
    const decision={schema:'benchforge.decision/v2',state_rev:5,contract_rev:1,next_action:'await_receipt',
      due_at:null,certified:1,authored:1,delivered:0,target:1,issues:{},quantity_status:'satisfied'};
    const receipt={schema:'benchforge.pipeline-state/v1',production_contract:'benchforge.production-stages/v1',
      source_plan:'/workspace/plan.json',run:'/workspace/run',stage:'S5',
      state:action==='wait'?'waiting':action==='released'?'completed':'needs_input',
      decision:{...decision,state_rev:6,next_action:action,
        due_at:action==='wait'?new Date(115000).toISOString():null,
        release_status:action==='released'?'released':'pending'}};
    const h=harness(undefined,undefined,{readExecution:async()=>receipt,maxStopRecoveries:2,
      onRecoveryUnclaimed:()=>assert.fail('A notice is not a failed submission')});
    const runtime=h.create();
    t.after(()=>runtime.dispose());
    h.plan();
    h.receipt('benchforge_pipeline_run',{state:'needs_input',stage:'S5',run:receipt.run,decision});
    h.agent.status='idle';
    await runtime.trackReceipt(h.agent);
    await h.timers.shift().fn();
    h.event('user/message',h.agent.inbox.nextTurn.shift());
    if (action==='released') {
      h.event('turn/end',{reason:{kind:'error',error:{code:'SERVER',message:'503: busy'}}});
      await h.timers.shift().fn();
      assert.equal(h.sent.length,2);
      h.event('user/message',h.agent.inbox.nextTurn.shift());
    }
    h.receipt('benchforge_pipeline_status',receipt);
    if (action==='wait') {
      await runtime.trackReceipt(h.agent);
      runtime.resumeRecovery(h.agent);
      assert.equal(h.timers.at(-1).ms,15000);
      h.setTime(115000);
      await h.timers.at(-1).fn();
      assert.match(h.sent.at(-1).content[0].text,/Resume the same run/);
    } else if (action==='dispatch') {
      await h.timers.shift().fn();
      h.event('user/message',h.agent.inbox.nextTurn.shift());
      h.receipt('benchforge_pipeline_status',receipt);
      await h.timers.shift().fn();
      assert.equal(h.sent.length,2);
      assert.equal(h.timers.length,1);
    } else {
      await h.timers.shift().fn();
      assert.equal(h.view().state,'completed');
      assert.equal(h.sent.length,2);
      h.event('turn/end',{reason:{kind:'error',error:{code:'SERVER',message:'503: busy'}}});
      runtime.resumeRecovery(h.agent);
      assert.equal(h.sent.length,3);
      assert.equal(h.sent.at(-1).source.completedDelivery,true);
      h.event('user/message',h.agent.inbox.nextTurn.shift());
      h.event('deliverables/presented',{files:['result.json']});
      runtime.resumeRecovery(h.agent);
      assert.equal(h.sent.length,3);
    }
  }
});

test('a deferred shard survives an evicted parent and is checked once at the deadline',async t=>{
  const decision={schema:'benchforge.decision/v2',state_rev:8,contract_rev:1,next_action:'wait',
    due_at:new Date(115000).toISOString(),certified:1,authored:0,delivered:0,target:2,issues:{},quantity_status:'unmet'};
  const h=harness(undefined,undefined,{readExecution:async()=>({source_plan:'/workspace/plan.json',
    state:'waiting',decision})});
  const runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'waiting',checkpoint:'soft_timeout',stage:'S3',run:'/workspace/run',decision});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.records.get(h.agent.id).wake.at,115000);
  assert.deepEqual(h.timers.map(timer=>timer.ms),[15000]);
  await runtime.dispose();
  h.timers.length=0;
  h.agent.status='idle';
  h.cold();
  h.setTime(120000);
  const restored=h.create();
  t.after(()=>restored.dispose());
  restored.start();
  restored.start();
  await h.fire();
  assert.equal(h.restores(),1);
  assert.equal(h.sent.length,1);
  assert.match(h.sent[0].content[0].text,/Resume the same run/);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  restored.start();
  await h.fire();
  assert.equal(h.sent.length,1);
});

test('background review ownership transfers to the review timer only for timed or automatic gates',async t=>{
  for (const continuation_mode of ['timed','automatic','manual']) {
    const review={review_id:4,stage:'S5',artifact:'/workspace/run/reviews/S5.json',
      deadline:150,state:'waiting_user',continuation_mode,revision:1};
    const h=harness(undefined,undefined,{readExecution:async()=>({source_plan:'/workspace/plan.json',
      state:'waiting_user',stage_review:review,decision:{state_rev:6,contract_rev:1,next_action:'waiting_user'}})});
    const runtime=h.create();
    t.after(()=>runtime.dispose());
    h.plan();
    h.receipt('benchforge_pipeline_run',{state:'needs_input',stage:'S5',run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:5,contract_rev:1,next_action:'await_receipt',
        due_at:null,certified:1,authored:1,delivered:0,target:1,issues:{},quantity_status:'satisfied'}});
    h.agent.status='idle';
    h.setReview(review);
    await runtime.trackReceipt(h.agent);
    h.setTime(130000);
    await h.timers.shift().fn();
    assert.equal(h.sent.length,0);
    if (continuation_mode==='manual') {
      assert.equal(h.timers.length,0);
      continue;
    }
    assert.equal(h.records.get(h.agent.id).review.review_id,4);
    assert.equal(h.timers[0].ms,20000);
    await runtime.trackReceipt(h.agent);
    h.setTime(150000);
    if (continuation_mode==='timed') {
      await runtime.dispose();
      h.timers.length=0;
      h.cold();
      const restored=h.create();
      t.after(()=>restored.dispose());
      restored.start();
      await h.fire();
      assert.equal(h.restores(),1);
    } else await h.timers.shift().fn();
    assert.equal(h.sent.length,1);
    assert.match(h.sent[0].content[0].text,/S5 review returned elapsed.*pipeline_status/);
  }
});

test('backend review completion wakes an idle or evicted owner once after restart',async t=>{
  let next='await_receipt', reads=0;
  const h=harness(undefined,undefined,{readExecution:async()=>{
    reads++;
    return {source_plan:'/workspace/plan.json',state:'needs_input',
      decision:{state_rev:next==='repair'?8:5,next_action:next,contract_rev:1}};
  }});
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_input',stage:'S5',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:5,contract_rev:1,next_action:'await_receipt',
      due_at:null,certified:1,authored:1,delivered:0,target:1,issues:{},quantity_status:'satisfied'}});
  const first=h.create();
  await first.trackReceipt(h.agent);
  await first.dispose();
  h.timers.length=0;
  h.cold();
  h.agent.status='idle';
  h.setTime(160000);
  const restored=h.create();
  t.after(()=>restored.dispose());
  restored.start();
  restored.start();
  await h.fire();
  assert.equal(h.restores(),1);
  assert.equal(reads,1);
  assert.equal(h.sent.length,0);
  next='repair';
  await h.timers.shift().fn();
  assert.equal(h.sent.length,1);
  assert.match(h.sent[0].content[0].text,/revision 8.*pipeline_status/);
  await h.timers.shift().fn();
  assert.equal(h.sent.length,1);
  assert.equal(reads,2);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  h.receipt('benchforge_pipeline_status',{state:'completed',run:'/workspace/run',
    decision:{...h.view().decision,state_rev:9,next_action:'released',release_status:'released'}});
  await h.timers.shift().fn();
  assert.equal(h.view().state,'completed');
  assert.equal(h.sent.length,1);
});

test('a committed replacement dispatch survives an interrupted parent and honors cancellation',async t=>{
  for (const reason of ['parent','user','paused','different-plan','different-contract','newer-local']) {
    const pending=Promise.withResolvers();
    let reads=0;
    const h=harness(undefined,undefined,{readExecution:()=>{reads++;return pending.promise;}});
    h.plan();
    h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S4',run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:4,contract_rev:1,next_action:'dispatch_recovery',
        due_at:null,certified:2,authored:0,delivered:0,target:2,issues:{},quantity_status:'unsatisfied'}});
    const runtime=h.create();
    t.after(()=>runtime.dispose());
    await runtime.trackReceipt(h.agent);
    h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:reason==='user'?'user':'parent'}}});
    h.agent.status='idle';
    const timer=h.timers.shift().fn();
    await new Promise(resolve=>setImmediate(resolve));
    if (reason==='paused') h.records.get(h.agent.id).suspended=true;
    if (reason==='newer-local') h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
    pending.resolve({source_plan:reason==='different-plan'?'/workspace/other.json':'/workspace/plan.json',
      state:'needs_evidence',decision:{state_rev:5,contract_rev:reason==='different-contract'?2:1,next_action:'dispatch'}});
    await timer;
    assert.equal(reads,reason==='user'?0:1,reason);
    assert.equal(h.sent.length,reason==='parent'?1:0,reason);
    if (reason==='parent') assert.match(h.sent[0].content[0].text,/existing bindings/);
  }
});

test('unclaimed routes rotate authorized candidates across restarts without spending semantic attempts', async t=>{
  const h=harness(undefined,undefined,{maxStopsWithoutProgress:1,maxStopRecoveries:2,canReassign:()=>true});
  h.plan();
  const actions=['A','B','C','D'].map(task_id=>({operation:'inspect_source',tool:'benchforge_scene_evidence',
    arguments:{task_id,revision:0}}));
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,contract_rev:1,next_action:'dispatch_recovery',
      due_at:null,certified:0,authored:0,delivered:0,target:3,issues:{},quantity_status:'unmet',
      recovery_work:{revision:1,progress:[0,0,0],tasks:[{
        id:'gap',route_id:'collect-route',step:'collect',operation:'collect_evidence',target_step:'collect',checks:[],scope:{},
        completion:{tool:'benchforge_pipeline_run',binding:'evidence_by_step',step:'collect',source_actions:actions},
      }]}}});
  h.agent.status='idle';
  const first=h.create();
  first.resumeRecovery(h.agent);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  first.resumeRecovery(h.agent);
  await h.timers.shift().fn();
  const offered=h.agent.inbox.nextTurn.shift();
  assert.match(offered.content[0].text,/"task_id":"A".*"task_id":"B"/);
  h.event('user/message',offered);
  await first.dispose();
  h.setTime(210000);
  const restored=h.create();
  t.after(()=>restored.dispose());
  h.view().decision.recovery_work.tasks[0].completion.source_actions.reverse();
  restored.resumeRecovery(h.agent);
  await h.timers.shift().fn();
  const next=h.agent.inbox.nextTurn.shift();
  assert.match(next.content[0].text,/"task_id":"D".*"task_id":"C"/);
  assert.doesNotMatch(next.content[0].text,/"task_id":"[AB]"/);
  assert.match(next.content[0].text,/No matching submission/);
});

test('a drained S2 scene wait wakes only the idle owner of the same run and stays bounded', async () => {
  const h=harness(), runtime=h.create();
  h.event('turn/start',{turn:1});
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S2',plan:'/workspace/plan.json',run:'/workspace/run'});
  const endedSceneWait=JSON.stringify(['/workspace/plan.json','/workspace/run']);
  runtime.resumeRecovery(h.agent,{endedSceneWait});
  h.agent.status='idle';
  runtime.resumeRecovery(h.agent,{endedSceneWait:'old'});
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,0);
  for (let index=0;index<3;index++) {
    runtime.resumeRecovery(h.agent,{endedSceneWait});
    runtime.resumeRecovery(h.agent,{endedSceneWait});
    assert.equal(h.sent.length,Math.min(index+1,2));
    const message=h.agent.inbox.nextTurn.shift();
    if (message) h.event('user/message',message);
  }
  await runtime.dispose();
});

test('a retained camera wait permits one independent handoff per coverage change',async t=>{
  const h=harness(undefined,undefined,{hasPendingWait:()=>true});
  const runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status='idle';
  const step='collection_a';
  function update(stage,revision,checks=[]) {
    const delivery=stage==='S5';
    const task={id:'acquire',operation:'collect_evidence',step,target_step:step,scope:{missing:{task:7}},
      checks,completion:{tool:'benchforge_pipeline_run',binding:'evidence_by_step',step,value:'Use source evidence.'}};
    h.receipt('benchforge_pipeline_run',{state:delivery?'needs_input':'needs_evidence',stage,run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:revision,contract_rev:1,
        next_action:delivery?'needs_input':'dispatch_recovery',due_at:null,certified:delivery?9:2,
        authored:delivery?9:0,delivered:0,target:9,issues:{},quantity_status:delivery?'satisfied':'unmet',
        ...(!delivery && {recovery_work:{revision,progress:[2,0,0],tasks:[task]}})}});
  }
  update('S3',1,['native_episode']);
  h.view().pendingCaptures=[{run:'retained:scene:0:batch',name:'scene'}];
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,0);
  update('S3',2,['query_truth_feasibility']);
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,1);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  update('S3',3,['query_truth_feasibility']);
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,1);
  update('S5',4);
  h.view().pendingCaptures.push({run:'trajectory:request',name:'motion'});
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,1);
  h.view().pendingCaptures.pop();
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,2);
  assert.match(h.sent[1].content[0].text,/review receipts/);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,2);
});

test('status reads and unrelated submissions cannot exhaust the bound repair budget', async t => {
  let closed=0;
  const h=harness(undefined,undefined,{maxStopRecoveries:2,maxStopsWithoutProgress:5,
    onRecoveryExhausted:()=>{closed++;}});
  const runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status='idle';
  const step='collection_a';
  const work={revision:3,progress:[2,0,0],tasks:[{
    id:'acquire',operation:'collect_evidence',step,target_step:step,scope:{missing:{task:7}},
    checks:[],completion:{tool:'benchforge_pipeline_run',binding:'evidence_by_step',step,
      value:'Reuse the accepted rows and submit independent recordings.'},
  }]};
  const receipt={state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,next_action:'dispatch_recovery',due_at:null,
      certified:2,authored:0,delivered:0,target:9,issues:{},quantity_status:'unmet',recovery_work:work}};
  h.receipt('benchforge_pipeline_run',receipt);
  function remind() {
    runtime.resumeRecovery(h.agent);
    const notice=h.agent.inbox.nextTurn.shift();
    assert.ok(notice);
    assert.match(notice.content[0].text,/task x 7/);
    assert.match(notice.content[0].text,/Reuse the accepted rows and submit independent recordings/);
    assert.match(notice.content[0].text,/bindings.evidence_by_step\[collection_a\]/);
    h.event('user/message',notice);
  }
  let revision=receipt.decision.state_rev;
  function submit(id,run,shard) {
    h.event('tool/call',{name:'benchforge_pipeline_run',callId:id,
      arguments:JSON.stringify({run,bindings:{evidence_by_step:{[shard]:'rows.jsonl'}}})});
    const rejected={...receipt, decision:{...receipt.decision,state_rev:++revision}};
    h.event('tool/result',{message:{source:{callId:id},content:[{type:'text',text:JSON.stringify(rejected)}]}});
  }
  remind();
  h.receipt('timeline_read',{});
  remind();
  submit('wrong','/workspace/other',step);
  submit('wrong-step','/workspace/run','other');
  remind();
  assert.equal(closed,0);
  submit('correct','/workspace/run',step);
  submit('repeated','/workspace/run',step);
  remind();
  submit('correct-again','run',step);
  runtime.resumeRecovery(h.agent);
  assert.equal(closed,1);
  assert.equal(h.sent.length,4);
});

test('recovery tracks the failed strategy across revision churn and renews on actual progress', t => {
  let exhausted = 0;
  const h = harness(undefined, undefined, {maxStopRecoveries:1, onRecoveryExhausted:() => exhausted++});
  const runtime = h.create();
  t.after(() => runtime.dispose());
  h.plan();
  h.agent.status = 'idle';
  const run = '/workspace/run';
  const step = 'collection';
  function receipt(rev, {check='native_episode', batch=false, coverage=1, ready=[], in_flight=[]} = {}) {
    const task = {
      id:step+'/collect', task_id:'work-'+rev, operation:'collect_evidence', step, target_step:step,
      scope:{missing:{template:5-coverage},rows:[rev]}, checks:[check],
      corrections:[{check,reason:'Invalid recording '+rev+'.jsonl'}],
      completion:{tool:'benchforge_pipeline_run', binding:'evidence_by_step', step,
        preflight:{action:'collect_trajectories',request:{candidate:'candidate-'+rev}},
        ...(batch ? {dispatch_batch:{feature_id:'prepare_batch'}} : {})},
    };
    return {state:'needs_evidence', stage:'S3', run, decision:{
      schema:'benchforge.decision/v2',contract_rev:7,state_rev:rev,due_at:null,ready,in_flight,
      next_action:in_flight.length?'await_receipt':ready.length?'dispatch':'dispatch_recovery',
      certified:coverage,authored:0,delivered:0,target:5,issues:{},quantity_status:'unmet',
      recovery_work:{revision:rev,progress:[coverage,0,0],tasks:[task]},
    }};
  }
  function remind() {
    runtime.resumeRecovery(h.agent);
    const notice = h.agent.inbox.nextTurn.shift();
    if (notice) h.event('user/message',notice);
    return notice?.content[0].text;
  }
  function submit(rev, options) {
    const callId = 'dispatch-'+rev;
    const ref = {task_id:'work-'+rev,state_rev:rev,value:['batch-'+rev+'.jsonl']};
    h.event('tool/call',{name:'benchforge_pipeline_run',callId,
      arguments:JSON.stringify({run,bindings:{recovery:ref}})});
    h.event('tool/result',{message:{source:{callId},content:[
      {type:'text',text:JSON.stringify(receipt(rev+1, options))},
    ]}});
  }
  h.receipt('benchforge_pipeline_run',receipt(1));
  assert.match(remind(),/native_episode/);
  submit(1);
  const restored = productionProjection.stateSchema.parse(
    h.events.reduce(productionProjection.apply,productionProjection.init({cwd:'/workspace'})));
  assert.equal(restored.view.decision.contract_rev,7);
  assert.equal(restored.view.decision.recovery_work.tasks[0].task_id,'work-2');
  assert.equal(restored.recoveryRounds.count,1);
  h.receipt('benchforge_pipeline_run',receipt(3,{in_flight:[step]}));
  assert.equal(remind(),undefined);
  assert.equal(exhausted,0);
  h.receipt('benchforge_pipeline_run',receipt(4,{ready:[step]}));
  assert.match(remind(),/dispatch them/);
  assert.equal(exhausted,0);
  h.receipt('benchforge_pipeline_run',receipt(5,{batch:true}));
  assert.match(remind(),/prepare_batch/);
  submit(5,{check:'query_feasibility'});
  assert.match(remind(),/query_feasibility/);
  submit(6);
  assert.equal(remind(),undefined);
  assert.equal(exhausted,1);
  h.receipt('benchforge_pipeline_run',receipt(8,{coverage:2}));
  assert.match(remind(),/template x 3/);
});

test('a recovery array charges only matching current references and skips stale handles', t => {
  const h = harness();
  const runtime = h.create();
  t.after(() => runtime.dispose());
  h.plan();
  h.agent.status = 'idle';
  const run = '/workspace/run';
  const tasks = ['left','right','other'].map(step => ({
    id:step+'/repair',task_id:'work-'+step,step,target_step:step,operation:'repair_questions',
    scope:{rows:[1]},checks:['public_observation'],
    completion:{tool:'benchforge_pipeline_run',binding:'question_evidence_by_step',step},
  }));
  const receipt = rev => ({state:'needs_input',stage:'S4',run,decision:{
    schema:'benchforge.decision/v2',state_rev:rev,next_action:'repair',due_at:null,
    certified:3,authored:0,delivered:0,target:3,issues:{},quantity_status:'unmet',
    recovery_work:{revision:rev,progress:[3,0,0],tasks},
  }});
  function remind() {
    runtime.resumeRecovery(h.agent);
    const notice = h.agent.inbox.nextTurn.shift();
    h.event('user/message',notice);
    return notice.content[0].text;
  }
  h.receipt('benchforge_pipeline_run',receipt(8));
  assert.match(remind(),/at left/);
  const recovery = tasks.slice(0,2).map(task => ({task_id:task.task_id,state_rev:8,value:'draft.jsonl'}));
  h.event('tool/call',{name:'benchforge_pipeline_run',callId:'batch',
    arguments:JSON.stringify({run,bindings:{recovery}})});
  h.event('tool/result',{message:{source:{callId:'batch'},content:[{type:'text',text:JSON.stringify(receipt(9))}]}});
  const text = remind();
  assert.match(text,/at other/);
  assert.doesNotMatch(text,/at left|at right/);
  h.event('tool/call',{name:'benchforge_pipeline_run',callId:'stale',
    arguments:JSON.stringify({run,bindings:{recovery:{task_id:'work-other',state_rev:8,value:'old.jsonl'}}})});
  h.event('tool/result',{message:{source:{callId:'stale'},content:[{type:'text',text:JSON.stringify(receipt(10))}]}});
  assert.doesNotMatch(remind(),/at left|at right/);
});

test('a quiet recovery reconciles once and sends a bounded delayed handoff', t => {
  let refills=0;
  const errors=[];
  let closed=0;
  const h=harness(undefined,undefined,{maxStopRecoveries:1,maxStopsWithoutProgress:2,
    onRecoveryQuiet:()=>refills++,onError:error=>errors.push(error),
    onRecoveryExhausted:()=>{closed++;}});
  const runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status='idle';
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S4',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,next_action:'dispatch_recovery',due_at:null,
      certified:1,authored:0,delivered:0,target:1,issues:{},quantity_status:'unmet',
      recovery_work:{revision:2,progress:[1,0,0],tasks:[{
        id:'repair',operation:'repair_questions',step:'questions',target_step:'questions',
        scope:{rows:[1]},checks:[],completion:{tool:'benchforge_pipeline_run',
          binding:'question_evidence_by_step',step:'questions'},
      }]}}});
  for (let i=0;i<4;i++) {
    runtime.resumeRecovery(h.agent);
    const notice=h.agent.inbox.nextTurn.shift();
    if (notice) h.event('user/message',notice);
  }
  assert.equal(h.sent.length,2);
  assert.equal(closed,0);

  assert.equal(refills,1);
  const fire=()=>h.timers.splice(0).find(timer=>timer.ms===15000).fn();
  fire();
  assert.equal(h.sent.length,3);
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  runtime.resumeRecovery(h.agent);
  fire();
  assert.equal(h.sent.length,3);
  assert.equal(errors.length,1);
  assert.match(errors[0].message,/questions/);
  assert.equal(closed,0);
});

test('each unclaimed recovery gets a handoff after worker exit, then a single durable stop reason', t => {
  const unresolved = [], failures = [];
  let waiting = true;
  const h = harness(undefined, () => waiting, {
    maxStopsWithoutProgress:1, onRecoveryUnclaimed:(_agent,view)=>unresolved.push(view.decision.recovery_work),
    onError:error=>failures.push(error),
  });
  const runtime = h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status = 'idle';
  const tasks = ['first','second','third'].map(step=>({
    id:step, operation:'collect_evidence', step, target_step:step, scope:{missing:{sample:1}}, checks:[],
    completion:{tool:'benchforge_pipeline_run', binding:'evidence_by_step', step},
  }));
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,next_action:'dispatch_recovery',due_at:null,
      certified:0,authored:0,delivered:0,target:3,issues:{},quantity_status:'unmet',
      recovery_work:{revision:2,progress:[0,0,0],tasks}}});
  runtime.resumeRecovery(h.agent);
  assert.equal(h.sent.length,0);
  waiting = false;
  runtime.resumeRecovery(h.agent);
  h.event('user/message', h.agent.inbox.nextTurn.shift());
  for (const task of tasks) {
    runtime.resumeRecovery(h.agent);
    runtime.resumeRecovery(h.agent);
    assert.equal(h.timers.length,1);
    h.timers.shift().fn();
    const message = h.agent.inbox.nextTurn.shift();
    assert.ok(message.content[0].text.includes('at '+task.step+' '));
    h.event('user/message',message);
    if (task === tasks[0]) h.view().decision.recovery_work.tasks = [tasks[1],tasks[2]];
  }
  runtime.resumeRecovery(h.agent);
  h.timers.shift().fn();
  runtime.resumeRecovery(h.agent);
  assert.equal(h.timers.length,0);
  assert.equal(failures.length,1);
  assert.equal(unresolved.length,1);
  assert.deepEqual(unresolved[0].tasks.map(task=>task.step),['second','third']);
});

test('an idle autonomous owner reclaims an expired handoff once across restore', async t => {
  const closed = [];
  const h = harness(undefined, undefined, {maxStopsWithoutProgress:1, maxStopRecoveries:2,
    canReassign:()=>true, onRecoveryUnclaimed:()=>closed.push(true), onError:()=>{}});
  let runtime = h.create();
  h.plan();
  h.agent.status='idle';
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,next_action:'dispatch_recovery',due_at:null,
      certified:0,authored:0,delivered:0,target:3,issues:{},quantity_status:'unmet',
      recovery_work:{revision:1,progress:[0,0,0],tasks:[{
        id:'gap',step:'collect',operation:'collect_evidence',target_step:'collect',checks:[],scope:{},
        completion:{tool:'benchforge_pipeline_run',binding:'evidence_by_step',step:'collect'},
      }]}}});
  const receive = () => h.event('user/message',h.agent.inbox.nextTurn.shift());
  const check = () => {
    runtime.resumeRecovery(h.agent);
    h.timers.shift().fn();
  };
  runtime.resumeRecovery(h.agent);
  receive();
  check();
  receive();
  await runtime.dispose();
  runtime=h.create();
  t.after(()=>runtime.dispose());
  check();
  assert.equal(h.agent.inbox.nextTurn.length,0);
  h.setTime(190001);
  h.timers.shift().fn();
  h.timers.shift().fn();
  assert.match(h.agent.inbox.nextTurn[0].content[0].text,/previous handoff/);
  receive();
  h.setTime(290000);
  check();
  assert.equal(closed.length,1);
  assert.equal(h.sent.length,3);
});

test('a rejected or unrelated replay cannot exhaust a different repair target', t => {
  const h=harness(), runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status='idle';
  const run='/workspace/run';
  const tasks=['left','right'].map(step=>({
    id:step+'/revise',operation:'revise_question_evidence',step,target_step:step,
    scope:{rows:[1]},checks:['public_binding'],corrections:[{check:'public_binding',reason:'Wrong source',fix:'Rebind retained view'}],
    completion:{tool:'benchforge_pipeline_run',binding:'replay_deficient_step',step}
  }));
  const receipt=state_rev=>({state:'needs_input',stage:'S5',run,
    decision:{schema:'benchforge.decision/v2',state_rev,next_action:'repair',due_at:null,
      certified:2,authored:2,delivered:0,target:2,issues:{},quantity_status:'unmet',
      recovery_work:{revision:1,progress:[2,2,0],tasks}}});
  h.receipt('benchforge_pipeline_run',receipt(1));
  function notice() {
    runtime.resumeRecovery(h.agent);
    const result=h.agent.inbox.nextTurn.shift();
    assert.ok(result);
    h.event('user/message',result);
    return result.content[0].text;
  }
  function submit(step,seq,isError=false) {
    const callId='call-'+seq;
    const args={run,bindings:{replay_deficient_step:{step}}};
    h.event('tool/call',{name:'benchforge_pipeline_run',callId,arguments:JSON.stringify(args)});
    h.event('tool/result',{message:{source:{callId},isError,content:[{type:'text',text:isError?'unavailable':JSON.stringify(receipt(seq))}]}});
  }
  assert.match(notice(),/Rebind retained view/);
  submit('left',2,true);
  submit('other',3);
  assert.match(notice(),/at left/);
  submit('left',4);
  const next=notice();
  assert.match(next,/at right/);
  assert.doesNotMatch(next,/at left/);
  submit('left',5);
  assert.match(notice(),/at right/);
});

test('a direct S3 replacement counts against the associated quality repair and preserves other shards', t => {
  const h=harness(),runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.agent.status='idle';
  const run='/workspace/run';
  const tasks=['left','right'].map(step=>({
    id:step+'/quality',task_id:step,operation:'supply_counterfactuals',step,target_step:step+'_draft',
    scope:{items:[step+'_item']},checks:['template_controls'],
    completion:{tool:'benchforge_pipeline_run',binding:'question_quality_controls',step:step+'_draft',
      alternatives:[{tool:'benchforge_pipeline_run',binding:'replay_deficient_step',operation:'replace_collection_evidence',
        step:step+'_source',items:[step+'_item'],requires:['evidence']}],
      source_actions:[{operation:'inspect_source',tool:'benchforge_scene_evidence',arguments:{task_id:'room',revision:2}}]},
  }));
  const receipt=state_rev=>({state:'needs_input',stage:'S5',run,
    decision:{schema:'benchforge.decision/v2',state_rev,next_action:'repair',due_at:null,
      certified:2,authored:2,delivered:0,target:2,issues:{},quantity_status:'unmet',
      recovery_work:{revision:1,progress:[2,2,0],tasks}}});
  h.receipt('benchforge_pipeline_run',receipt(1));
  runtime.resumeRecovery(h.agent);
  const notice=h.agent.inbox.nextTurn.shift();
  assert.match(notice.content[0].text,/left_source.*evidence.*benchforge_scene_evidence.*right_source/);
  assert.match(notice.content[0].text,/without asking the user/);
  h.event('user/message',notice);
  const bindings={replay_deficient_step:{step:'left_source',evidence:'new.jsonl'}};
  h.event('tool/call',{name:'benchforge_pipeline_run',callId:'replace',arguments:JSON.stringify({run,bindings})});
  h.event('tool/result',{message:{source:{callId:'replace'},content:[{type:'text',text:JSON.stringify(receipt(2))}]}});
  runtime.resumeRecovery(h.agent);
  const next=h.agent.inbox.nextTurn.shift().content[0].text;
  assert.match(next,/right_source/);
  assert.doesNotMatch(next,/left_source/);
});

function planningDraft(options={}) {
  const h=harness(undefined,undefined,{maxStopRecoveries:2,readExecution:()=>assert.fail('No run exists'),...options});
  h.event('turn/start',{turn:1});
  const request=createWorkbenchState({}).productionRequest({mode:'new',objective:'Produce questions',count:4,capability:''});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:request}]});
  h.reject=(text,name='benchforge_pipeline_plan')=>{
    h.event('tool/call',{name,callId:'bad',arguments:'{}'});
    h.event('tool/result',{message:{toolCallId:'bad',isError:true,content:[{type:'text',text}]}});
  };
  return h;
}

test('draft issues and evidence tasks survive unrelated reads, idle and a cold host',async t=>{
  for(const supply of [false,true]){
    const h=planningDraft();
    const runtime=h.create();
    h.receipt('benchforge_pipeline_plan',{state:'needs_plan_revision',issues:['Correct selected scenes'],
      authoring_sources:{request_path:'/workspace/request.json'},...(supply && {evidence_work:{
        schema:'benchforge.evidence-work/v1',target_items:4,allow_new_scenes:false,
        tasks:[{template_id:'custom',required:4}],actions:[{tool:'benchforge_scene_evidence',
          operation:'inspect_reserve',arguments:{task_id:'reserve',revision:2}}]}})});
    h.reject('Read failed','benchforge_pipeline_catalog');
    assert.equal(h.view().error,'Correct selected scenes');
    h.event('assistant/message',{message:{content:[{type:'text',text:'Stopped at planning.'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
    assert.equal(h.sent.length,0);
    h.event('turn/end',{turn:1,reason:{kind:'completed'}});
    h.agent.status='idle';
    await runtime.trackReceipt(h.agent);
    runtime.resumeRecovery(h.agent);
    assert.equal(h.timers.length,1);
    await runtime.dispose();
    h.timers.length=0;
    h.cold();
    h.setTime(135000);
    const restored=h.create();
    t.after(()=>restored.dispose());
    restored.start();
    restored.start();
    await h.fire();
    assert.equal(h.sent.length,1);
    const text=h.sent[0].content[0].text;
    assert.match(text,/Correct selected scenes/);
    assert.match(text,/target_items=4/);
    assert.match(text,/request.json/);
    if(supply) assert.match(text,/custom.*\n.*inspect_reserve/);
    h.receipt('benchforge_pipeline_plan',{state:'validated'});
    assert.equal(h.view().planCorrection,undefined);
    const stale=await restored.preStep({agent:h.agent},async()=>({kind:'enter',messages:h.sent}));
    assert.equal(stale.messages.length,0);
  }
});

test('quota errors keep a bounded request budget across turns and independent model failures',async ()=>{
  const h=planningDraft({maxStopRecoveries:1});
  for(const [turn,status] of [[1,'error'],[2,'gateway'],[3,'completed']]){
    const runtime=h.create();
    if(turn>1){
      h.agent.status='running';
      h.event('turn/start',{turn});
      h.event('user/message',h.agent.inbox.nextTurn.shift());
    }
    h.reject('Error: '+JSON.stringify({error:'Invalid quota in draft '+turn}));
    h.reject('Unrelated failure','benchforge_scene_catalog');
    h.event('turn/end',{turn,reason:status==='completed'?{kind:'completed'}:{kind:'error',
      error:status==='gateway'?{code:'SERVER',message:'503: busy'}:{message:'no progress'}}});
    h.agent.status='idle';
    await runtime.trackReceipt(h.agent);
    await h.timers.shift().fn();
    if(turn===1) assert.match(h.sent[0].content[0].text,/Invalid quota in draft 1/);
    if(turn===2) assert.match(h.sent[1].content[0].text,/capacity/);
    assert.equal(h.sent.length,Math.min(2,turn));
    await runtime.dispose();
  }
});

test('only an unowned planning correction can wake the original parent',async t=>{
  for(const stop of ['user','manual','permission','service','inbox']){
    const h=planningDraft();
    const runtime=h.create();
    t.after(()=>runtime.dispose());
    h.reject('Invalid instance quota');
    if(stop==='permission') h.reject('Permission denied for quota file');
    if(stop==='service') h.reject(JSON.stringify({error:'Invalid quota',repair_owner:'benchforge_service',retryable:false}));
    if(stop==='manual') h.receipt('benchforge_stage_review',{state:'waiting_user',stage:'S1',
      review_id:1,artifact:'/workspace/plan.json',deadline:400,continuation_mode:'manual'});
    h.event('turn/end',{turn:1,reason:stop==='user'?{kind:'aborted',reason:{kind:'user'}}:{kind:'completed'}});
    h.agent.status='idle';
    if(stop==='inbox') h.agent.inbox.nextTurn.push({source:{kind:'user'}});
    await runtime.trackReceipt(h.agent);
    for (const timer of h.timers.splice(0)) await timer.fn();
    assert.equal(h.sent.length,0,stop);
  }
});

test('an earlier delivery cannot consume a later planning request after a gateway failure',async t=>{
  const h=harness(undefined,undefined,{maxStopRecoveries:1,readExecution:()=>assert.fail('Old run must stay closed')});
  const runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'completed',stage:'S5',run:'/workspace/previous'});
  h.event('deliverables/presented',{files:['old.json']});
  await runtime.observe(h.agent);
  assert.equal(h.records.get(h.agent.id).suspensionReason,'completed');
  h.event('turn/start',{turn:2});
  const request=createWorkbenchState({}).productionRequest({mode:'new',objective:'Produce questions',count:4,capability:''});
  const seq=h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:request}]}).seq;
  const failure={kind:'error',error:{code:'SERVER',message:'503: busy'}};
  h.event('turn/end',{turn:2,reason:failure});
  h.agent.status='idle';
  await runtime.trackReceipt(h.agent);
  assert.equal(h.records.get(h.agent.id).wake.requestSeq,seq);
  await h.timers.shift().fn();
  assert.equal(h.sent.length,1);
  h.event('turn/start',{turn:3});
  const input=h.agent.inbox.nextTurn.shift();
  const step=await runtime.preStep({agent:h.agent},async()=>({kind:'enter',messages:[input]}));
  assert.equal(step.messages[0].source.requestSeq,seq);
  h.event('user/message',step.messages[0]);
  h.event('turn/end',{turn:3,reason:failure});
  await runtime.trackReceipt(h.agent);
  await h.timers.shift().fn();
  assert.equal(h.sent.length,1);
  assert.equal(h.view().run,'/workspace/previous');
});

test('S1 gateway failure before run creation is recovered on restart with one bounded request identity', async t=>{
  const errors = [];
  const h = harness(undefined, undefined, {maxStopRecoveries:1, onError:error=>errors.push(error),
    readExecution:()=>assert.fail('S1 has no execution to read')});
  const original=h.create();
  const request = createWorkbenchState({}).productionRequest({mode:'new',objective:'Produce the dataset', count:4,capability:''});
  h.event('turn/start',{turn:1});
  const row = h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:request}]});
  const fail = turn=>h.event('turn/end',{turn, reason:{kind:'error',error:{code:'SERVER',message:'503: busy'}}});
  fail(1);
  h.agent.status='idle';
  await original.trackReceipt(h.agent);
  assert.equal(h.records.get(h.agent.id).wake.requestSeq,row.seq);
  assert.equal(h.timers.length,1);
  assert.equal(h.timers[0].ms,30000);
  await original.dispose();
  h.cold();
  h.setTime(130001);
  const restored=h.create();
  t.after(()=>restored.dispose());
  restored.start();
  await h.fire();
  assert.equal(h.restores(),1);
  assert.equal(h.sent.length,1);
  h.event('turn/start',{turn:2});
  h.event('user/message',h.agent.inbox.nextTurn.shift());
  fail(2);
  await restored.trackReceipt(h.agent);
  await h.timers.at(-1).fn();
  assert.equal(h.sent.length,1);
  assert.match(errors.at(-1).message,/Gateway retries exhausted/);
});

test('S1 pre-run recovery rejects bad input and stale callbacks after a user stop', async t=>{
  for (const status of [400,403,429,502,503,504]) {
    const h = harness(undefined,undefined,{readExecution:()=>assert.fail()});
    const runtime=h.create();
    t.after(()=>runtime.dispose());
    h.event('turn/start',{turn:1});
    const request=createWorkbenchState({}).productionRequest({mode:'new',objective:'Produce the dataset',count:4,capability:''});
    h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:request}]});
    h.event('turn/end',{turn:1,reason:{kind:'error',error:{code:'SERVER',message:status+': unavailable'}}});
    h.agent.status='idle';
    await runtime.trackReceipt(h.agent);
    assert.equal(h.timers.length,status===400 || status===403 ? 0 : 1);
    h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
    for (const timer of h.timers) await timer.fn();
    assert.equal(h.sent.length,0);
  }
});

test('only net new production coverage renews the idle deadline', () => {
  const h=harness();
  h.event('turn/start',{turn:1});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:[
    'Please run a BenchForge dataset production task, with the selected scenes.',
    'production_action=new','execution_mode=production;quantity_contract=minimum.',
  ].join('\n')}]});
  const report = (revision,coverage,packaged) => {
    h.setTime(100000+revision);
    h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2',state_rev:revision,next_action:'dispatch_recovery',
        due_at:null,certified:200+revision,authored:140,delivered:0,target:200,
        issues:{},quantity_status:'unsatisfied',recovery_work:{revision,progress:[coverage,140,packaged],tasks:[]}}});
  };
  report(1,152,140);
  report(2,151,140);
  report(3,152,140);
  assert.deepEqual(h.view().productionProgress,{at:100001,counts:[152,140,140,140,0]});
  report(4,153,140);
  assert.equal(h.view().productionProgress.at,100004);
  report(5,153,141);
  assert.equal(h.view().productionProgress.at,100005);
});

test('spilled receipts keep recovery handles and only fresh, bound gains renew production', () => {
  const h = harness();
  h.event('turn/start',{turn:1});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:[
    'Please run a BenchForge dataset production task, with the selected scenes.',
    'production_action=new','execution_mode=production;quantity_contract=minimum.',
  ].join('\n')}]});
  h.receipt('benchforge_pipeline_plan',{state:'planned',plan:'/workspace/plan.json',
    production_contract:'benchforge.production-stages/v1'});
  const run = '/workspace/run';
  const task = {id:'repair',task_id:'exact',step:'questions',target_step:'questions',operation:'repair_questions',
    scope:{items:['q']},checks:['visibility'],completion:{tool:'benchforge_pipeline_run',binding:'item_repairs',step:'questions'}};
  function spill(name,rev,coverage,path=run) {
    h.setTime(101000+rev);
    const receipt = compactReceipt({schema:'benchforge.pipeline-state/v1',run:path,source_plan:h.view().plan,
      production_contract:'benchforge.production-stages/v1',state:'needs_evidence',stage:'S4',
      decision:{schema:'benchforge.decision/v2',state_rev:rev,contract_rev:2,target:10,
        certified:coverage,certified_coverage:coverage,authored:1,delivered:0,
        next_action:'dispatch_recovery',due_at:null,issues:{questions:{issue:'visibility',rows:'x'.repeat(500000)}},
        quantity_status:'unmet',recovery_work:{revision:1,progress:[coverage,1,0],tasks:[task]}}});
    assert.ok(JSON.stringify(receipt).length<3000);
    const callId = 'spill-'+rev;
    h.event('tool/call',{name,callId,arguments:'{}'});
    h.event('tool/result',{meta:{benchforgeReceipt:receipt},
      message:{source:{callId},content:[{type:'text',text:'truncated...'}]}});
  }
  spill('benchforge_pipeline_run',10,2);
  assert.equal(h.view().productionProgress.at,101010);
  assert.deepEqual(h.view().decision.recovery_work.tasks,[task]);
  spill('benchforge_pipeline_status',11,3);
  spill('benchforge_pipeline_run',9,10);
  spill('benchforge_pipeline_status',12,8,'/workspace/different');
  spill('benchforge_pipeline_run',13,3);
  assert.deepEqual(h.view().productionProgress,{at:101011,counts:[3,1,1,0,0]});
  assert.equal(h.view().decision.state_rev,13);
  assert.equal(h.view().run,run);
});

test('an archived S3 receipt refreshes capabilities once on resumed goal work', async t => {
  const h=harness(), runtime=h.create();
  t.after(()=>runtime.dispose());
  h.plan();
  const recovery = {id:'e/collect_evidence',step:'e',target_step:'e',operation:'collect_evidence',
    scope:{missing:{template:1}},checks:[],completion:{tool:'benchforge_pipeline_run',binding:'evidence_by_step',step:'e'}};
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run',
    decision:{schema:'benchforge.decision/v2',state_rev:4,next_action:'dispatch_recovery',due_at:null,
      certified:2,authored:1,delivered:0,target:3,issues:{},quantity_status:'unsatisfied',
      recovery_work:{revision:3,progress:[2,1,0],tasks:[recovery]}}});
  const enter=kind=>runtime.preStep({agent:h.agent},async()=>({kind:'enter',messages:[{source:{kind}}]}));
  assert.equal((await enter('user')).messages.length,1);
  const {messages}=await enter('goal');
  assert.equal(messages.length,2);
  assert.match(messages[1].content[0].text,/benchforge_pipeline_status/);
  h.event('user/message',messages[1]);
  assert.equal((await enter('goal')).messages.length,1);
});

test('let the runner check an append once without changing the original selection', async t => {
  for (const mode of ['new', 'append']) {
    const h = harness(), runtime = h.create();
    t.after(() => runtime.dispose());
    h.plan();
    h.receipt('benchforge_stage_review', {review_id:1, stage:'S1', artifact:'/workspace/plan.json', state:'elapsed', deadline:400});
    h.setReview({review_id:1, stage:'S1', artifact:'/workspace/plan.json', state:'elapsed', deadline:400});
    const text = createWorkbenchState({}).productionRequest({mode, objective:'Produce the dataset', count:4, capability:''});
    h.event('user/message', {source:{kind:'user'}, content:[{type:'text', text}]});
    h.receipt('benchforge_pipeline_run', {state:'plan_superseded', stage:'S5', run:'/workspace/run',
      decision:{schema:'benchforge.decision/v2', state_rev:7, next_action:'plan_superseded', due_at:null,
        certified:4, authored:4, delivered:0, target:4, issues:{}, quantity_status:'unsatisfied'}});
    const enter = () => runtime.preStep({agent:h.agent}, async () => ({kind:'enter', messages:[]}));
    const {messages} = await enter();
    assert.equal(messages.length, mode === 'append' ? 1 : 0);
    if (mode === 'append') {
      assert.match(messages[0].content[0].text, /benchforge_pipeline_run once/);
      assert.ok(messages[0].content[0].text.includes(JSON.stringify({plan:'/workspace/plan.json',run:'/workspace/run'})));
      h.event('user/message', messages[0]);
      assert.equal((await enter()).messages.length, 0);
    }
  }
});

test('a ready batch is offered once instead of replaying its preview', () => {
  const completion = {tool:'benchforge_pipeline_run', binding:'evidence_by_step', step:'collect',
    preflight:{action:'preview'},dispatch_batch:{action:'invoke',feature_id:'benchforge.prepare_trajectory_batch'}};
  const work = {tasks:[{operation:'collect_evidence',step:'collect',completion}]};
  const instruction = recoveryInstruction(work, {}, false);
  assert.match(instruction, /benchforge\.prepare_trajectory_batch/);
  assert.match(instruction, /collect_all/);
  assert.doesNotMatch(instruction, /"action":"preview"/);
  delete completion.dispatch_batch;
  assert.match(recoveryInstruction(work, {}, false), /"action":"preview"/);
});
