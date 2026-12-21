import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductionLifecycle} from './lifecycle.mjs';
import {productionProjection} from './projection.mjs';
import {createWorkbenchState} from '../../ui/workbench/state.js';

test('production projection consumes canonical execution metadata after a misspelled call', /** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：production projection consumes canonical execution metadata after a misspelled call。 */ () => {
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

/** 创建可控时钟、事件投影、持久化表与调度队列，驱动生产复核生命周期测试。 */
function harness(waitingForCapture=()=>false, waitingForPreparation=()=>false) {
  let clock=100000,state=productionProjection.init({cwd:'/workspace'}),seq=0,live=true,restored=0;
  const events=[],sent=[],records=new Map(),timers=[];
  const agent={id:'session-test',status:'running',session:{header:{cwd:'/workspace'}},
    inbox:{nextTurn:[],nextStep:[]},/** 记录当前步骤收到的引导消息，并加入测试收件箱。 */ steer:message=>{sent.push(message);agent.inbox.nextStep.push(message);},
    /** 记录下一轮收到的跟进消息，并加入测试收件箱。 */
    followup:message=>{sent.push(message);agent.inbox.nextTurn.push(message);}};
  const table={/** 按测试键读取内存记录或模拟服务。 */ get:id=>records.get(id),/** 保存测试记录的副本，模拟持久化写入并防止引用共享。 */ put:async(id,value)=>{records.set(id,value);},/** 返回测试内存表中的全部记录，供恢复与遍历逻辑使用。 */ entries:()=>records.entries()};
  /** 追加递增序号的原生事件，归约生产投影并立即校验状态结构。 */
  const event=(type,data)=>{const row={seq:++seq,time:clock,type,data};events.push(row);state=productionProjection.apply(state,row);productionProjection.stateSchema.parse(state);return row;};
  let review={id:1,state:'waiting_user',deadline:400,stage:'S1'};
  /** 用测试调度器、可控复核服务和 Agent 恢复计数创建生产生命周期实例。 */
  const create=(advanceReview,reconcileCaptures)=>createProductionLifecycle({projection:{/** 返回夹具当前生产投影，模拟会话投影服务。 */ stateOf:()=>state},table,agents:{/** 按夹具的驻留标记决定当前 Agent 是否可直接取得。 */ get:()=>live?agent:undefined},advanceReview,reconcileCaptures,
    /** 恢复测试 Agent 的驻留状态，并累计宿主恢复次数。 */
    waitingForCapture,waitingForPreparation,restoreAgent:async()=>{restored++;live=true;return agent;},
    /** 根据可控时钟返回复核等待或已到期状态。 */
    readReview:async()=>{
      if(review instanceof Error)throw review;
      return {...review,state:review.state==='waiting_user'&&clock>=review.deadline*1000?'elapsed':review.state};
    },
    /** 保留测试消息结构，便于断言实际投递内容。 */
    createMessage:value=>value,/** 返回夹具当前毫秒时钟，避免测试依赖真实时间。 */ now:()=>clock,/** 记录待执行定时任务和延迟，供测试按需触发。 */ schedule:(fn,ms)=>{timers.push({fn,ms});return timers.length;},/** 测试调度器的移除接口由用例显式控制，无需真实计时器。 */ unschedule:()=>{}});
  /** 按标准工具调用与结果事件写入业务回执，驱动真实生产投影。 */
  const receipt=(name,value)=>{
    event('tool/call',{name,callId:'call-'+seq,arguments:'{"workspace":"/workspace"}'});
    const callId=events.at(-1).data.callId;
    event('tool/result',{message:{source:{callId},content:[{type:'text',text:JSON.stringify(value)}]}});
  };
  /** 开启生产轮次并写入带 S1 复核门禁的计划回执。 */
  const plan=()=>{
    event('turn/start',{turn:1});
    receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan.json',total_steps:4,
      stage_review:{review_id:1,stage:'S1',artifact:'/workspace/plan.json',deadline:400,state:'waiting_user'}});
  };
  /** 执行生产准入中间件，并收集其追加的提示消息。 */
  const preStep=async runtime=>{
    const result=await runtime.preStep({agent},async()=>({kind:'enter',messages:[]}));
    sent.push(...result.messages);
    return result;
  };
  /** 执行已登记且延迟为零的调度任务，模拟宿主即时协调。 */
  const fire=async()=>{for(const timer of timers.splice(0))if(timer.ms===0)await timer.fn();};
  return {agent,event,receipt,plan,create,sent,records,timers,preStep,fire,events,/** 读取夹具当前供界面消费的生产视图。 */ view:()=>state.view,/** 设置夹具时钟，精确覆盖复核等待边界。 */ setTime:value=>clock=value,/** 替换夹具复核快照，模拟服务端状态变化。 */ setReview:value=>review=value,
    /** 将 Agent 标为非驻留，模拟宿主重载后需要恢复会话。 */
    cold:()=>live=false,/** 返回 Agent 恢复次数，供断言后台协调是否重复恢复。 */ restores:()=>restored};
}

test('S3 waits for active preparation without injecting another recovery',async()=>{
  let pending=true;
  const h=harness(undefined,()=>pending),runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'等待原分片。'}]}});
  for(let attempt=0;attempt<10;attempt++) await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,0);
  pending=false;
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('S3 evidence repair continues after a visible report and a successful preflight is only a candidate',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'有一条证据需要修复。'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_run/);
  h.receipt('benchforge_pipeline_run',{preflight_only:true,ready:true,state:'completed',stage:'S3',run:'/workspace/run'});
  assert.equal(h.view().state,'needs_evidence');
  assert.equal(h.view().stage,'S3');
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

test('relative plan and truncated terminal receipt close a delivered run, while another plan stays isolated',async()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  const text=createWorkbenchState({}).productionRequest({mode:'new',objective:'执行一次评测',count:100,capability:''});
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
  h.event('deliverables/presented',{});
  h.event('assistant/message',{message:{content:[{type:'text',text:'已交付。'}]}});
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

test('restored production notices adopt migrated review IDs without rewriting session events', /** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：restored production notices adopt migrated review IDs without rewriting session events。 */ async () => {
  const h = harness(), runtime = h.create();
  h.plan();
  h.setReview({review_id: 42, state: 'waiting_user', deadline: 400, stage: 'S1'});
  await h.preStep(runtime);
  assert.equal(h.records.get('session-test').review.review_id, 42);
  assert.equal(h.records.get('session-test').key, 'session-test:42');
  assert.equal(h.view().review.review_id, 1);
  await runtime.dispose();
});

test('capture submissions and terminal notices project distinct production states without approving scenes',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：capture submissions and terminal notices project distinct production states without approving scenes。 */ ()=>{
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
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'请检查另一个场景'}]});
  assert.equal((await h.preStep(runtime)).kind,'enter');
});

test('capture outcomes preserve user input and update the projection without a second notice',/** 验证尚未提交的采集终态通知原样进入模型，不同时追加仍在等待采集的旧提醒。 */ async()=>{
  for(const state of ['FAILED_FINAL','SUCCEEDED','observer_failed']) {
    const h=harness();h.plan();h.receipt('benchforge_capture',{run_id:'sf_capture',state:'submitted'});h.setTime(161000);
    const runtime=h.create(),capture={source:{kind:'benchforge/capture-watch',noticeKey:'capture:sf_capture:'+state,
      capture:{run_id:'sf_capture',state,failed:state==='FAILED_FINAL'}},content:[{type:'text',text:'采集状态与下一步'}]};
    const input={source:{kind:'user'},content:[{type:'text',text:'保留原参数'}]};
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
  '请实际执行一次 BenchForge 评测数据集生产任务，完整完成五阶段。\nexecution_mode=production；quantity_contract=minimum。\n生产100条机器狗轨迹数据。'}]};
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
    h.event('assistant/message',{message:{content:[{type:'text',text:'现在开始执行。'}]}});
    await runtime.stopping({agent:h.agent,turn:1});
    const notice=h.sent.at(-1);
    assert.match(notice.content[0].text,/直接发出真实工具调用/);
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

test('production is tracked before its first saved plan and an empty stop requests the next concrete action',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：production is tracked before its first saved plan and an empty stop requests the next concrete action。 */ async()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('assistant/message',{message:{content:[{type:'text',text:'先读取合同。'}]}});
  h.receipt('benchforge_pipeline_catalog',{items:[]});h.event('assistant/message',emptyReply);
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.view().active,true);assert.equal(h.view().state,'planning');assert.equal(h.view().plan,'');
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_plan/);
  assert.equal(h.sent.at(-1).source.kind,'benchforge/production-continue');await runtime.dispose();
});

test('repeated empty stops fail visibly after bounded recovery, including a host reload',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：repeated empty stops fail visibly after bounded recovery, including a host reload。 */ async()=>{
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

test('an old completed turn without a production receipt replays as unfinished',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：an old completed turn without a production receipt replays as unfinished。 */ ()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('assistant/message',emptyReply);h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  assert.equal(h.view().state,'incomplete');assert.equal(h.view().running,false);assert.equal(h.view().delivered,false);
});

test('the ending failure replaces an older tool error without declaring production complete',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：the ending failure replaces an older tool error without declaring production complete。 */ ()=>{
  const h=harness();h.event('turn/start',{turn:1});h.event('user/message',productionRequest);
  h.event('tool/call',{name:'benchforge_isaac_sim',callId:'failed-call',arguments:'{}'});
  h.event('tool/result',{message:{toolCallId:'failed-call',isError:true,content:[{type:'text',text:'Older capability error'}]}});
  h.event('turn/end',{turn:1,reason:{kind:'error',error:{message:'database is locked',code:'UNKNOWN'}}});
  assert.equal(h.view().error,'database is locked');assert.equal(h.view().state,'incomplete');
  assert.equal(h.view().running,false);assert.equal(h.view().delivered,false);
});

test('system summaries and quoted execution-mode mentions do not start production',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：system summaries and quoted execution-mode mentions do not start production。 */ ()=>{
  const h=harness();h.event('turn/start',{turn:1});
  h.event('user/message',{...productionRequest,source:{kind:'compaction'}});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'解释 execution_mode=production 是什么意思'}]});
  assert.equal(h.view().active,false);
});

test('a released review cannot permit a premature final reply to replace continuing production',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a released review cannot permit a premature final reply to replace continuing production。 */ async()=>{
  const h=harness();h.plan();h.setReview({review_id:1,state:'continued',deadline:100,stage:'S1'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'接下来会继续。'}]}});
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.at(-1).source.kind,'benchforge/production-resume');
  assert.match(h.sent.at(-1).content[0].text,/benchforge_pipeline_run/);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('a real waiting gate with a visible update can end its turn without skipping the gate',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a real waiting gate with a visible update can end its turn without skipping the gate。 */ async()=>{
  const h=harness();h.plan();h.event('assistant/message',{message:{content:[{type:'text',text:'计划已保存，正在等待审核窗口。'}]}});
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
  assert.match(h.sent[0].content[0].text,/当前审核仍需等待/);
  h.event('user/message',h.agent.inbox.nextStep.shift());
  h.event('assistant/message',emptyReply);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  assert.equal(h.records.get(h.agent.id).review.state,'waiting_user');
});

test('stop interrupts a pre-step queued behind a stuck background review and prevents a late continuation',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：stop interrupts a pre-step queued behind a stuck background review and prevents a late continuation。 */ async()=>{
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

test('PTC capture dispatches use the same production projection as native tools',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：PTC capture dispatches use the same production projection as native tools。 */ ()=>{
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

test('a stale projection never describes a released domain review as waiting',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a stale projection never describes a released domain review as waiting。 */ async()=>{
  for(const state of ['elapsed','continued']) {
    const h=harness(),runtime=h.create();h.plan();h.setTime(161000);
    h.setReview({id:1,state,deadline:400,stage:'S1'});
    await h.preStep(runtime);
    assert.equal(h.view().review.state,'waiting_user');
    const text=h.sent[0].content[0].text;
    assert.equal(h.sent[0].source.kind,'benchforge/production-resume');
    assert.match(text,/审核已放行/);assert.doesNotMatch(text,/审核仍未放行|审核期间不启动/);
    await runtime.dispose();
  }
});

test('an applied execution repair does not enqueue a second continuation for the same window',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：an applied execution repair does not enqueue a second continuation for the same window。 */ async()=>{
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

/** 记录服务端已放行的 S1，并进入具有部分完成证据和运行身份的 S3。 */
function enterCollection(h,release='continued') {
  h.plan();
  h.receipt('benchforge_stage_review',{review_id:1,revision:9,state:release,stage:'S1',artifact:'/workspace/plan.json',deadline:400});
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/existing-run',total_steps:6,
    steps:{scene:{state:'completed'},collection:{state:'pending'}}});
}

/** 构造服务端对当前计划执行修补的回执，允许用例替换需验证的契约字段。 */
function executionRepair(overrides={}) {
  return {state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/repaired-plan.json',total_steps:4,
    review_revision:{kind:'execution_repair',review_reused:true,base_plan:'/workspace/plan.json'},
    stage_review:{review_id:1,revision:9,stage:'S1',artifact:'/workspace/repaired-plan.json',deadline:400,state:'continued'},...overrides};
}

test('equivalent released plan repairs preserve collection progress after the active review is cleared',/** 验证执行修补仅更新计划引用，清空当前复核后仍保留运行和进度，且标准事件重放结果一致。 */ ()=>{
  for(const release of ['elapsed','continued']) {
    const h=harness();enterCollection(h,release);h.event('deliverables/presented',{});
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
    assert.equal(productionProjection.stateVersion,29);
  }
});

test('a freshly released repair receipt can update an earlier waiting S1 snapshot',/** 验证后台放行通知尚未提交时，采用同一复核的更新服务端回执，无需客户端自行推断批准。 */ ()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/existing-run',total_steps:6,
    steps:{scene:{state:'completed'},collection:{state:'pending'}}});
  h.receipt('benchforge_pipeline_plan',executionRepair());
  assert.equal(h.view().plan,'/workspace/repaired-plan.json');assert.equal(h.view().run,'/workspace/existing-run');
  assert.equal(h.view().stage,'S3');assert.equal(h.view().completed,1);assert.equal(h.view().total,6);
});

test('reused S1 repairs retain the newer stage review and its single continuation notice',/** 验证修补旧 S1 不覆盖 S2 审核，生命周期保留运行身份并只投递一次当前窗口的放行通知。 */ async()=>{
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
  assert.match(h.sent[0].content[0].text,/plan=\/workspace\/repaired-plan\.json；run=\/workspace\/existing-run/);
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.receipt('benchforge_pipeline_plan',executionRepair({plan:'/workspace/repaired-again.json',
    review_revision:{kind:'execution_repair',review_reused:true,base_plan:'/workspace/repaired-plan.json'}}));
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.equal(h.sent.length,1);assert.equal(h.view().review.review_id,2);assert.equal(h.view().review.state,'continued');
  assert.equal(h.records.get(h.agent.id).plan,'/workspace/repaired-again.json');
  await runtime.dispose();
});

test('new plan receipts cannot reopen S1 after execution has entered a later stage',/** 验证 S2 之后的新任务、合同变化及未放行计划均不能覆盖当前生产。 */ ()=>{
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
    const h=harness();enterCollection(h);h.event('deliverables/presented',{});
    const receipt=executionRepair(overrides);h.receipt('benchforge_pipeline_plan',receipt);
    assert.equal(h.view().plan,'/workspace/plan.json');assert.equal(h.view().stage,'S3');assert.equal(h.view().state,'needs_repair');
    assert.equal(h.view().run,'/workspace/existing-run');assert.equal(h.view().completed,1);assert.equal(h.view().total,6);
    assert.equal(h.view().delivered,true);assert.equal(h.view().review,null);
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

test('a stale S1 repair cannot reset progress after the current review was cleared',/** 验证清空当前复核不会丢失 S1 版本保护，旧修补回执不能倒退阶段或覆盖计划。 */ ()=>{
  const h=harness();enterCollection(h);const before=h.view(),base=executionRepair();
  h.receipt('benchforge_pipeline_plan',executionRepair({stage_review:{...base.stage_review,revision:8}}));
  for(const key of ['plan','run','state','stage','completed','total','review'])assert.deepEqual(h.view()[key],before[key],key);
});

test('plan validation and historical S1 reads preserve every execution stage',/** 验证 S2–S5 的准备稿预检和历史查询不会修改活动执行与进度。 */ ()=>{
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

test('replay cannot regress a started stage after a newly saved replacement plan',/** 验证历史 S2 执行后的普通新计划回执不能清空运行并重新打开 S1。 */ ()=>{
  const h=harness();enterCollection(h);const before=h.view();
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',
    plan:'/workspace/accidental-new-plan.json',total_steps:4,review_revision:{kind:'new_task',review_reused:false},
    stage_review:{review_id:2,stage:'S1',artifact:'/workspace/accidental-new-plan.json',deadline:900,state:'waiting_user'}});
  assert.equal(h.view().stage,'S3');assert.equal(h.view().run,before.run);
  assert.equal(h.view().state,'needs_repair');assert.equal(h.view().review,null);
  assert.match(h.view().error,/不可由新计划回执重置/);
});

test('a rejected replacement points at execution repair without arming S1 again',/** 验证后端拒绝覆盖时采用原运行续接入口，清除旧 S1 展示但不虚报完成。 */ async()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_pipeline_plan',{state:'needs_execution_repair',stage:'S2',
    plan:'/workspace/plan.json',run:'/workspace/run',completed:0,total_steps:4,error:'Repair current scene',
    review_revision:{kind:'new_task',applied:false}});
  assert.equal(h.view().stage,'S2');assert.equal(h.view().state,'needs_repair');
  assert.equal(h.view().run,'/workspace/run');assert.equal(h.view().review,null);
  const runtime=h.create();await runtime.observe(h.agent);
  assert.equal(h.timers.length,0);await runtime.dispose();
});

test('a real capture notice repairs historical S1 display but preserves an unreleased review',/** 验证重放真实采集通知可恢复旧对话的 S2 展示，未放行审核仍保留。 */ ()=>{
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

test('release notices remain reusable after capture clears the current review without reopening S1',/** 验证通过标准生命周期通知获得的 S1 放行可供后续修补复用，且不会重新调度该旧窗口。 */ async()=>{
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

test('long tool errors do not become model progress text',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：long tool errors do not become model progress text。 */ ()=>{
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

test('review expiry continues the same plan exactly once across reload',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：review expiry continues the same plan exactly once across reload。 */ async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.agent.status='idle';h.setTime(400000);runtime=h.create();await runtime.resume(h.agent);await h.fire();await runtime.resume(h.agent);await h.fire();
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/plan=\/workspace\/plan.json/);
  await runtime.dispose();
});

test('an enqueued notice lost before log commit is recovered after reload',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：an enqueued notice lost before log commit is recovered after reload。 */ async()=>{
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

test('paused review and explicit cancellation never trigger continuation',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：paused review and explicit cancellation never trigger continuation。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setTime(400000);h.setReview({id:1,state:'paused',deadline:400,stage:'S1'});
  await runtime.resume(h.agent);await h.fire();assert.equal(h.sent.length,0);
  h.setReview({id:1,state:'elapsed',deadline:400,stage:'S1'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
  await runtime.refresh(h.agent.id);assert.equal(h.sent.length,0);await runtime.dispose();
});

test('manual continue can fall back when the prior notice has already settled',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：manual continue can fall back when the prior notice has already settled。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.agent.status='idle';h.setTime(400000);await runtime.resume(h.agent);await h.fire();
  h.event('user/message',h.sent[0]);h.agent.inbox.nextTurn=[];
  h.setReview({id:1,state:'continued',deadline:400,stage:'S1'});
  assert.equal(await runtime.refresh(h.agent.id),false);
  assert.equal(h.sent.length,1);await runtime.dispose();
});

test('only an unload interruption is recoverable automatically',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：only an unload interruption is recoverable automatically。 */ async()=>{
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

test('a committed review notice does not suppress recovery after a later disposal',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a committed review notice does not suppress recovery after a later disposal。 */ async()=>{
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

test('a released review and committed notice never override user cancellation',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a released review and committed notice never override user cancellation。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  h.setTime(401000);await runtime.resume(h.agent);await h.fire();
  h.event('user/message',h.sent[0]);h.agent.inbox.nextStep=[];
  h.setReview({id:1,state:'continued',deadline:400,stage:'S1'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'user'}}});
  assert.equal(await runtime.refresh(h.agent.id),false);
  assert.equal(h.sent.length,1);await runtime.dispose();
});

test('startup restores only an expired active production session',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：startup restores only an expired active production session。 */ async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.cold();h.agent.status='idle';h.setTime(401000);runtime=h.create();runtime.start();await h.fire();
  assert.equal(h.restores(),1);assert.equal(h.sent.length,1);await runtime.dispose();
});

test('a persisted paused review does not activate a cold session',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a persisted paused review does not activate a cold session。 */ async()=>{
  const h=harness();h.plan();let runtime=h.create();await runtime.observe(h.agent);await runtime.dispose();
  h.cold();h.setTime(401000);h.setReview({id:1,state:'paused',deadline:400,stage:'S1'});
  runtime=h.create();runtime.start();await h.fire();
  assert.equal(h.restores(),0);assert.equal(h.sent.length,0);await runtime.dispose();
});

test('missing delivery gets a bounded stop-time reminder',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：missing delivery gets a bounded stop-time reminder。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  await runtime.stopping({agent:h.agent,turn:1});await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/present/);
  await runtime.dispose();
});

test('read-only ordinary conversations do not acquire production lifecycle',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：read-only ordinary conversations do not acquire production lifecycle。 */ async()=>{
  const h=harness();h.event('turn/start',{turn:1});h.receipt('benchforge_pipeline_catalog',{items:[]});
  h.setTime(600000);const runtime=h.create();await h.preStep(runtime);
  assert.equal(h.view().active,false);assert.equal(h.sent.length,0);assert.equal(h.records.size,0);await runtime.dispose();
});

test('ordinary follow-up chat does not inherit a completed task reminder',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：ordinary follow-up chat does not inherit a completed task reminder。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();
  h.receipt('benchforge_pipeline_run',{state:'completed',run:'/workspace/run'});
  h.event('turn/end',{turn:1,reason:{kind:'completed'}});
  h.event('turn/start',{turn:2});h.setTime(600000);
  await h.preStep(runtime);await runtime.stopping({agent:h.agent,turn:2});
  assert.equal(h.sent.length,0);await runtime.dispose();
});

test('a rejected pre-step never changes admission or injects a progress message',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a rejected pre-step never changes admission or injects a progress message。 */ async()=>{
  const h=harness();h.plan();h.setTime(600000);const runtime=h.create();
  const rejected={kind:'reject',reason:'paused'};
  assert.equal(await runtime.preStep({agent:h.agent},async()=>rejected),rejected);
  assert.equal(h.sent.length,0);assert.equal(h.records.size,0);await runtime.dispose();
});

test('unchanged production state does not rewrite domain storage on every tool',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：unchanged production state does not rewrite domain storage on every tool。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();await runtime.observe(h.agent);
  const initial=h.records.get(h.agent.id);
  h.event('tool/call',{name:'bash',callId:'shell',arguments:'{}'});await runtime.observe(h.agent);
  assert.equal(h.records.get(h.agent.id),initial);await runtime.dispose();
});

test('ordinary progress stays in the workbench even after silence or reload',async()=>{
  const h=harness();h.plan();const runtime=h.create();
  const input={source:{kind:'user'},content:[{type:'text',text:'保留原参数'}]};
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

test('backend rounds advance with the browser closed, retain their deadline after reload, then resume once',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：backend rounds advance with the browser closed, retain their deadline after reload, then resume once。 */ async()=>{
  const h=harness();h.plan();let calls=0;
  /** 依次返回多轮复核窗口及最终放行状态，验证定时推进遵守每轮等待。 */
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
  assert.equal(h.sent.length,1);assert.match(h.sent[0].content[0].text,/三轮自检和等待已完成/);
  await runtime.dispose();
});

test('a pending backend check cannot cause a zero-delay timer spin',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a pending backend check cannot cause a zero-delay timer spin。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create(async()=>({state:'waiting_user',deadline:100,stage:'S1'}));
  await runtime.observe(h.agent);await runtime.refresh(h.agent.id);
  assert.ok(h.timers.at(-1).ms>=1000);assert.equal(h.sent.length,0);
  await runtime.dispose();
});

test('stale tool projections cannot reset a deadline already advanced by the backend',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：stale tool projections cannot reset a deadline already advanced by the backend。 */ async()=>{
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

test('failed artifact checks report the issue once without a production-resume notice',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：failed artifact checks report the issue once without a production-resume notice。 */ async()=>{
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

test('committed release notices refresh the projection and durable observer without advancing stages',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：committed release notices refresh the projection and durable observer without advancing stages。 */ async()=>{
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

test('a newly released review emits one actionable event and updates the projection',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a newly released review emits one actionable event and updates the projection。 */ async()=>{
  const h=harness();h.plan();const runtime=h.create();
  assert.deepEqual((await h.preStep(runtime)).messages,[]);
  h.setReview({review_id:1,revision:8,state:'continued',deadline:400,stage:'S1'});
  const changed=await h.preStep(runtime);
  assert.equal(changed.messages.length,1);
  assert.equal(changed.messages[0].source.kind,'benchforge/production-resume');
  assert.equal(changed.messages[0].source.review.state,'continued');
  assert.doesNotMatch(changed.messages[0].content[0].text,/状态=waiting_user/);
  h.event('user/message',changed.messages[0]);
  assert.equal(h.view().state,'running');assert.equal(h.view().review.revision,8);
  assert.equal((await h.preStep(runtime)).messages.length,0);
  await runtime.dispose();
});

test('unstructured, obsolete and out-of-order notices cannot release a newer review',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：unstructured, obsolete and out-of-order notices cannot release a newer review。 */ ()=>{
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

test('continue recovery carries authoritative release and never mistakes a stale pause for a blocker',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：continue recovery carries authoritative release and never mistakes a stale pause for a blocker。 */ async()=>{
  const h=harness();h.plan();
  h.receipt('benchforge_stage_review',{review_id:1,revision:3,state:'paused',stage:'S1',artifact:'/workspace/plan.json',deadline:400});
  h.setReview({review_id:1,revision:4,state:'continued',deadline:400,stage:'S1'});
  h.event('assistant/message',{message:{content:[{type:'text',text:'准备继续。'}]}});
  const runtime=h.create();await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);assert.equal(h.sent[0].source.kind,'benchforge/production-resume');
  assert.match(h.sent[0].content[0].text,/benchforge_pipeline_run/);
  h.event('user/message',h.sent[0]);assert.equal(h.view().state,'running');
  await runtime.dispose();
});

test('a successful canonical retry clears its own error but unrelated successes do not',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：a successful canonical retry clears its own error but unrelated successes do not。 */ ()=>{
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

test('an earlier concurrent success cannot erase a newer failed invocation',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：an earlier concurrent success cannot erase a newer failed invocation。 */ ()=>{
  const h=harness();h.plan();
  h.event('tool/call',{name:'benchforge_scene_preflight',callId:'older',arguments:'{}'});
  h.event('tool/call',{name:'benchforge_scene_preflight',callId:'newer',arguments:'{}'});
  h.event('tool/result',{message:{toolCallId:'newer',isError:true,content:[{type:'text',text:'Newer input missing'}]}});
  h.event('tool/result',{message:{toolCallId:'older',content:[{type:'text',text:'{"passed":true}'}]}});
  assert.equal(h.view().error,'Newer input missing');
  h.receipt('benchforge_scene_preflight',{passed:true});
  assert.equal(h.view().error,'');
});

test('older tool receipts cannot downgrade a committed review notice or a newer review window',/** 验证生产阶段状态、复核门禁和任务续接在该用例中的具体边界，完成准备、调用和结果断言。用例：older tool receipts cannot downgrade a committed review notice or a newer review window。 */ ()=>{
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
  h.event('assistant/message',{message:{content:[{type:'text',text:'数据集已生成。'}]}});
  await runtime.stopping({agent:h.agent,turn:1});
  assert.match(h.sent.at(-1).content[0].text,/present/);
  h.event('user/message',h.sent.at(-1));h.agent.inbox.nextStep=[];
  h.receipt('benchforge_pipeline_status',{run:'/workspace/pipeline_run',state:'completed',steps});
  h.event('assistant/message',{message:{content:[{type:'text',text:'已复核状态。'}]}});
  const sent=h.sent.length;
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,sent);
  h.event('deliverables/presented',{});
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
      h.event('assistant/message',{message:{content:[{type:'text',text:'继续检查。'}]}});
      if(attempt===2) {
        await assert.rejects(runtime.stopping({agent:h.agent,turn:1}),{
          code:'BENCHFORGE_PRODUCTION_INCOMPLETE',message:/自动续接 2 次/,
        });
      } else {
        await runtime.stopping({agent:h.agent,turn:1});
        h.event('user/message',h.agent.inbox.nextStep.shift());
      }
    }
    assert.equal(h.sent.length,2,stage);
  }
});

/** 构造已通过 S5 审核并由运行回执确认完成的生产会话。 */
function completeRun(h) {
  h.plan();
  h.receipt('benchforge_stage_review',{stage:'S1',review_id:1,state:'elapsed',artifact:'/workspace/plan.json',deadline:400});
  h.receipt('benchforge_stage_review',{stage:'S5',review_id:5,state:'elapsed',artifact:'/workspace/package',deadline:900});
  const steps={package:{state:'completed',result:{}},questions:{state:'completed',result:{}},
    collection:{state:'completed',result:{}},accepted_scenes:{state:'completed',result:{}}};
  h.receipt('benchforge_pipeline_run',{run:'/workspace/pipeline_run',state:'completed',steps,total_steps:4,production_contract:'benchforge.production-stages/v1'});
  assert.equal(h.view().state,'completed');assert.equal(h.view().stage,'S5');
}

test('terminal run and delivery survive late results, review controls, abort and follow-up turns',async()=>{
  const h=harness(),runtime=h.create();completeRun(h);
  h.event('deliverables/presented',{});
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',run:'/workspace/pipeline_run',steps:{}});
  h.receipt('benchforge_stage_review',{state:'check_failed',stage:'S3',review_id:10,artifact:'/workspace/S3.json',deadline:900});
  h.receipt('benchforge_scene_blocker',{state:'blocked',reason:'late scene job'});
  h.receipt('benchforge_pipeline_plan',{state:'needs_execution_repair',run:'/workspace/pipeline_run',stage:'S3'});
  h.receipt('benchforge_pipeline_plan',{state:'planned',production_contract:'benchforge.production-stages/v1',plan:'/workspace/plan.json'});
  h.event('turn/end',{turn:1,reason:{kind:'aborted',reason:{kind:'disposed'}}});
  h.event('turn/start',{turn:2});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:'查看结果'}]});
  assert.deepEqual([h.view().state,h.view().completed,h.view().delivered,h.view().error],['completed',4,true,'']);
  const stale={source:{kind:'benchforge/production-resume'},content:[]};
  const fresh={source:{kind:'user'},content:[{type:'text',text:'查看结果'}]};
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
  h.event('deliverables/presented',{});h.agent.inbox.nextTurn=[];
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
  h.event('deliverables/presented',{});
  const decision=await runtime.preStep({agent:h.agent,signal:new AbortController().signal},
    async()=>({kind:'enter',messages:[staleReminder]}));
  assert.deepEqual(decision.messages,[]);
  await runtime.stopping({agent:h.agent,turn:1});
  assert.equal(h.sent.length,1);
  await runtime.dispose();
});

test('completed run permits a confirmed new batch and ignores a prior in-flight receipt',()=>{
  const h=harness();completeRun(h);h.event('deliverables/presented',{});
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
  assert.doesNotMatch(h.sent.at(-1).content[0].text,/尚未执行的动作/);
  h.event('user/message',h.sent.at(-1));h.agent.inbox.nextStep=[];
  h.event('deliverables/presented',{});
  h.setTime(400000);
  const result=await h.preStep(runtime);
  assert.equal(result.messages.some(message=>message.source?.kind==='benchforge/production-progress'),false);
  await runtime.dispose();
});


test('only the explicit user production event can bind an independent S1 after needs_evidence', () => {
  const h=harness(); enterCollection(h);
  h.receipt('benchforge_pipeline_run',{state:'needs_evidence',stage:'S3',run:'/workspace/run'});
  const text=createWorkbenchState({}).productionRequest({mode:'new', objective:'独立测试',count:10,capability:''});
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
    {...productionRequest,content:[{type:'text',text:'请将以下要求应用于当前会话的生产任务：\n'+request.content[0].text}]}]){
    const id=h.event('user/message',message).seq;
    h.receipt('benchforge_pipeline_plan',{...receipt,review_revision:{...receipt.review_revision,user_request_seq:id}});
    assert.equal(h.view().run,'/workspace/new/run');
  }
});

test('output limit resumes the same S1 draft once at idle and respects the recovery budget',()=>{
  const h=harness(),runtime=h.create();
  h.event('turn/start',{turn:1});
  h.event('user/message',{source:{kind:'user'},content:[{type:'text',text:
    '请实际执行一次 BenchForge 评测数据集生产任务，IMU\nproduction_action=new\nexecution_mode=production;quantity_contract=exact'}]});
  h.receipt('benchforge_pipeline_plan',{state:'needs_plan_revision',issues:['Missing theme IDs']});
  for(let turn=1;turn<=3;turn++){
    h.event('turn/end',{turn,reason:{kind:'max-tokens'}});
    runtime.recoverOutputLimit(h.agent);
    assert.equal(h.sent.length,turn-1);
    h.agent.status='idle';
    runtime.recoverOutputLimit(h.agent);
    runtime.recoverOutputLimit(h.agent);
    assert.equal(h.sent.length,Math.min(turn,2));
    if(turn===3)break;
    assert.match(h.sent.at(-1).content[0].text,/原任务/);
    h.agent.status='running';
    h.event('turn/start',{turn:turn+1});
    h.event('user/message',h.agent.inbox.nextTurn.shift());
    assert.equal(h.view().workflowTurn,turn+1);
  }
});

test('output limit leaves a paused review and queued user turn in control',()=>{
  const h=harness(),runtime=h.create();
  h.plan();
  h.event('turn/end',{turn:1,reason:{kind:'max-tokens'}});
  h.agent.status='idle';
  runtime.recoverOutputLimit(h.agent);
  assert.deepEqual(h.sent,[]);
  const queued=harness(),queuedRuntime=queued.create();
  queued.event('turn/start',{turn:1});
  queued.event('user/message',{source:{kind:'user'},content:[{type:'text',text:
    '请实际执行一次 BenchForge 评测数据集生产任务，IMU\nproduction_action=new\nexecution_mode=production;quantity_contract=exact'}]});
  queued.event('turn/end',{turn:1,reason:{kind:'max-tokens'}});
  queued.agent.status='idle';
  queued.agent.inbox.nextTurn.push({source:{kind:'user'}});
  queuedRuntime.recoverOutputLimit(queued.agent);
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
