// Feed actual DSH projection and lifecycle hooks. No model, socket, or wall-clock waits.
import path from 'node:path';
import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import {productionProjection} from '../src/dsh/production/projection.mjs';
import {createProductionLifecycle, recoveryInstruction} from '../src/dsh/production/lifecycle.mjs';
import {receiptMessage, withReceipt} from '../src/dsh/context/production_focus.mjs';
import {productionHistory} from '../src/dsh/context/production_history.mjs';
import {projectNotices, receiptVersion} from '../src/dsh/context/production_notices.mjs';
import {recoveryCorrection} from '../src/dsh/production/recovery_input.mjs';

function sessionFor(id) {
  const session = {header: {cwd: '/workspace', agentPreset:'benchforge'}, surface:{nodes:[]}};
  let state = productionProjection.init(session.header);
  const log = [], sent = [], records = new Map();
  const agent = {id, status:'running', session, inbox:{nextTurn:[],nextStep:[]},
    steer: msg => sent.push(msg), followup: msg => sent.push(msg)};
  const projection = {stateOf: () => state};
  const checkpoint = productionHistory({ctx:{get:()=>undefined}, projection,
    logger:{warn:info=>{ throw Error(JSON.stringify(info)); }},createMessage:msg=>msg});
  const lifecycle = createProductionLifecycle({
    projection, agents:{get: () => agent},
    table:{get:key => records.get(key), put:async(key,value) => records.set(key,value),
      entries:()=>records.entries()},
    readReview:async()=>undefined, createMessage:msg=>msg,
    now:()=>100000+log.length*100, schedule:()=>1, unschedule:()=>{}
  });
  function emit(type,data) {
    const event = {seq:log.length+1,time:100000+log.length*100,type,data};
    log.push(event);
    state = productionProjection.apply(state,event);
    productionProjection.stateSchema.parse(state);
  }
  function invoke(name,args,value) {
    const callId = 'c'+log.length;
    emit('tool/call',{name,callId,arguments:JSON.stringify(args)});
    emit('tool/result',{message:{toolCallId:callId,source:{callId},toolName:name,isError:false,
      content:[{type:'text',text:JSON.stringify(value)}]}});
  }
  emit('turn/start',{turn:1});
  emit('user/message',{source:{kind:'user'},content:[{type:'text',text:[
    'Please run a BenchForge dataset production task, using selected scenes.',
    'production_action=new','execution_mode=production;quantity_contract=exact.',
    'Make 10 questions about what lies between two landmarks.',
    'target_items=10 This is the request target; handle shortages according to the quantity contract, exact.'
  ].join('\n')}]});
  assert.equal(state.view.active,true);
  assert.equal(state.view.stage,'S1');
  return {agent,lifecycle,sent,invoke,emit,checkpoint,view:()=>state.view,
    progress:()=>state.receiptProgressSeq, localProgress:()=>state.progressSeq};
}

async function timeline({length,period,stop,progress}) {
  const h=sessionFor('offline-1');
  let detectedAt=null;
  try {
    for (let i=0;i<length;i++) {
      const status = i%period === 0?'pending':'active';
      h.emit('step/start',{turn:1,step:i+1});
      h.invoke('timeline_tasks',{tasks:[{id:'s1',status,note:'Planning update '+i}]},
        {tree:'tree-1',progress:{progress:0,status},priorities:[]});
      if (progress && i===2) {
        h.invoke('benchforge_pipeline_plan',{workspace:'/workspace'},
          {state:'planned',production_contract:'benchforge.production-stages/v1',
           plan:'/workspace/plan.json',total_steps:5});
      }
      h.emit('step/end',{turn:1,step:i+1});
      const payload = {agent:h.agent,signal:new AbortController().signal};
      const pre = await h.lifecycle.preStep(payload,async()=>({kind:'enter',messages:[]}));
      const admission = await h.checkpoint(payload,pre);
      h.sent.push(...(admission.messages ?? []));
      if (admission.kind!=='enter' || h.sent.some(x=>/plan|progress|repeat|loop/i.test(JSON.stringify(x)))) {
        detectedAt=i+1;
        break;
      }
    }
    if (stop) {
      h.emit('assistant/message',{message:{content:[{type:'text',text:'Planning.'}]}});
      await h.lifecycle.stopping({agent:h.agent,turn:1});
    }
    return {detectedAt,notices:h.sent.map(x=>x.content[0].text),plan:h.view().plan,
      completed:h.view().completed,progress:h.progress(),localProgress:h.localProgress()};
  } finally {
    await h.lifecycle.dispose();
  }
}

function focus(view) {
  const session={surface:{nodes:[]},eventAt:i=>events[i]};
  const events=[];
  const admission={messages:[]};
  const first=withReceipt(session,admission,view,m=>m).messages[0];
  assert.ok(first);
  events.push({type:'user/message',data:first});
  session.surface.nodes.push(0);
  assert.equal(withReceipt(session,admission,view,m=>m),admission);
  session.surface.nodes.length=0;
  const after=receiptMessage(view,m=>m,42);
  const next=structuredClone(view);
  next.decision.state_rev++;
  session.surface.nodes.push(0);
  const updated=withReceipt(session,admission,next,m=>m).messages[0];
  return {first:first.content[0].text, checkpoint:after.content[0].text,
    newFocus:updated.content[0].text, instruction:recoveryInstruction(view.decision.recovery_work,view,0)};
}

function validateInputs({view, proposals}) {
  const current={...view,active:true,workspace:path.dirname(view.run)};
  return proposals.map(bindings=>recoveryCorrection({bindings,plan:view.plan,run:view.run},current) ?? null);
}

function notices({view, order}) {
  const session={surface:{nodes:[]},append() { throw Error('Unexpected historical write'); }};
  const messages=order.map(label=>{
    const version=receiptVersion(view);
    if (label==='expired') version.rev--;
    return {source:{kind:'benchforge/production-continue',noticeKey:'resume:recovery:1',receiptVersion:version},
      content:[{type:'text',text:label}]};
  });
  return projectNotices(session,{messages},view,m=>m).messages.map(m=>m.content[0].text);
}

const requests=JSON.parse(readFileSync(0,'utf8'));
const results=[];
for (const request of requests) {
  if (request.mode==='timeline') results.push(await timeline(request));
  else if (request.mode==='focus') results.push(focus(request.view));
  else if (request.mode==='inputs') results.push(validateInputs(request));
  else if (request.mode==='notices') results.push(notices(request));
  else throw Error('Unknown scenario');
}
process.stdout.write(JSON.stringify(results));
