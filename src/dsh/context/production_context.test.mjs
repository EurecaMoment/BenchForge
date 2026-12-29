import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, mkdir, writeFile, rm, symlink} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {projectNotices, receiptVersion} from './production_notices.mjs';
import {pruneReceipts} from './production_focus.mjs';
import {readResult, registerHistoryTool, historyTool} from './history_results.mjs';
import {productionCompactor} from './production_checkpoint.mjs';
import {grantedReference} from '../tools/invocation/workspace.mjs';
import {compactToolSchema} from '../tools/invocation/tool_schemas.mjs';
import {reviewAssigned} from '../host/quality_review_play.mjs';

function history() {
  const events = [], nodes = [];
  return {
    header:{id:'session'}, surface:{nodes}, eventAt: seq => events[seq], get seq() { return events.length; },
    deriveEventMessage: event => event.data.message,
    append(type, data, intent = {}) {
      const event = {seq:events.length, type, data, ...intent};
      events.push(event);
      if (type === 'user/message' || type === 'tool/result') {
        if (intent.surfaceOp?.op === 'replace') {
          const index = nodes.indexOf(intent.surfaceOp.startSeq);
          assert.ok(index >= 0);
          nodes[index] = event.seq;
        } else nodes.push(event.seq);
      }
      return event;
    },
  };
}
const text = (value, source) => createUserMessage({source,content:[{type:'text',text:value}]});
const version = {run:'run', plan:'plan',stage:'S4',state:'needs_input',decision:{state_rev:10}};

test('early production notices survive session JSON persistence before a decision exists', () => {
  const early = receiptVersion({state:'active'});
  assert.deepEqual(early, {state:'active'});
  const decided = receiptVersion({state:'active', decision:{state_rev:0, contract_rev:1}});
  assert.deepEqual(decided, {state:'active', rev:0, contract:1});
  assert.deepEqual(JSON.parse(JSON.stringify([early, decided])), [early, decided]);
});

test('stale and repeated wake-ups leave user, receipt and preparation messages intact', () => {
  const session = history();
  const source = {kind:'benchforge/production-continue',noticeKey:'key:recovery:1',receiptVersion:receiptVersion(version)};
  const user = text('Final check for this round: quoted by a human',{kind:'user'});
  const prepared = text('Received file 1',{...source,preparationReady:true});
  const old = text('Final check for this round: authored 0',source);
  for (const msg of [user, prepared, old]) session.append('user/message',msg);
  const view = {...version,decision:{state_rev:11}};
  const decision = projectNotices(session,{messages:[old,old]},view,createUserMessage);
  assert.equal(decision.messages.length,1);
  assert.doesNotMatch(decision.messages[0].content[0].text,/authored 0/);
  assert.equal(session.eventAt(2).data,old);
  assert.deepEqual(session.surface.nodes,[0,1,3]);
  assert.deepEqual(session.eventAt(3).sourceEventSeqs,[2]);
  projectNotices(session,{messages:[]},view,createUserMessage);
  assert.equal(session.seq,4);
});

test('snapshots are idempotent and only replace the same type, keeping changes and real elapsed times', () => {
  const s = history();
  for (const value of ['one','two','two']) s.append('user/message',text(value,{kind:'runtime-context'}));
  const time = text('Now\nElapsed since the preceding model-visible message: unavailable.',{kind:'time-context'});
  const admission = projectNotices(s,{messages:[time]},null,createUserMessage);
  assert.equal(admission.messages[0].content[0].text,'Now');
  assert.equal(s.surface.nodes[0],0);
  assert.equal(s.surface.nodes[2],2);
  const elapsed = text('Now\nElapsed since the preceding step context: 18s.',{kind:'time-context'});
  assert.equal(projectNotices(s,{messages:[elapsed]},null,createUserMessage).messages[0],elapsed);
});

test('large read and bash pages round-trip exactly, without rerunning tools or losing error and recent results', () => {
  const s = history();
  const meter = {estimateMessage:m=>m.content[0].text.length};
  const body = 'x'.repeat(8191) + '\u{1F642}' + 'z'.repeat(16000);
  const tools = ['read','bash','read','benchforge_isaac_sim','unknown',...Array(6).fill('bash')];
  for (const [step,name] of tools.entries()) {
    const callId = 'call'+step;
    s.append('tool/call',{name,turn:1,step,callId});
    s.append('tool/result',{turn:1,step,message:{role:'tool',id:'msg'+step,toolCallId:callId,
      content:[{type:'text', text:body}],isError:step===2,source:{kind:'tool',callId}}});
  }
  assert.equal(pruneReceipts(s,null,meter),0);
  assert.ok(pruneReceipts(s,null,meter,true)>43000);
  assert.equal(pruneReceipts(s,null,meter,true),0);
  for (const [i,seq] of s.surface.nodes.entries()) {
    const msg=s.eventAt(seq).data.message;
    assert.equal(msg.toolCallId,'call'+i);
    if (i>1) { assert.equal(msg.content[0].text,body); continue; }
    const ref=JSON.parse(msg.content[0].text).retrieve;
    let offset=0, recovered='';
    do {
      const page=readResult(s,{...ref,offset});
      recovered+=page.text;
      offset=page.next_offset;
    } while(offset!==null);
    assert.equal(recovered,body);
    assert.throws(()=>readResult(s,{...ref,call_id:'other'}));
    assert.throws(()=>readResult(history(),ref));
  }
  s.surface.nodes.shift();
  assert.throws(()=>readResult(s,{seq:1,call_id:'call0'}));
});

test('retained agents get the Host reader only after actual scoped tool admission', async t => {
  const {Context} = await import('@deepseek-ai/cordis');
  const {default: Tools} = await import('@deepseek-ai/dsh-tools');
  const {default: SystemPrompt} = await import('@deepseek-ai/dsh-system-prompt');
  const {createScope} = await import('@deepseek-ai/dsh-scope');
  const ctx = new Context();
  t.after(() => ctx.fiber.dispose());
  await ctx.plugin(SystemPrompt,{});
  await ctx.plugin(Tools);
  const agent = {id:'resident'}, other = {id:'unrelated'};
  agent.ctx = createScope(ctx,agent).ctx;
  other.ctx = createScope(ctx,other).ctx;
  const signal = new AbortController().signal;
  const canRead = registerHistoryTool(ctx.tools, owner => owner === agent);
  assert.equal(canRead(agent,signal),false);
  const step = await ctx.tools.resolve({agent,signal});
  assert.ok(ctx.tools.executable(historyTool,agent,step));
  assert.equal(canRead(agent,signal),true);
  const foreign = await ctx.tools.resolve({agent:other,signal});
  assert.equal(ctx.tools.executable(historyTool,other,foreign),undefined);
  assert.equal(canRead(other,signal),false);
  assert.equal(canRead(agent,new AbortController().signal),false);
  const lift = agent.ctx.get('tools').restrict({deny:[historyTool]});
  assert.equal(canRead(agent,signal),false);
  lift();
  step.dispose();
  foreign.dispose();
});

test('checkpoint wrappers and numbered headings preserve intent, ongoing work and next actions', async () => {
  const body = '## 1. Primary Request and Intent\nProduce 21 items\n## 2. Current Work\nVerify scene 17\n## 3. Next Steps\nCheck its review receipt';
  for (const value of ['<checkpoint>\n'+body+'\n</checkpoint>', '# Compaction Checkpoint\n'+body, '\x60\x60\x60md\n'+body+'\n\x60\x60\x60']) {
    const engine = productionCompactor({summarize:async()=>({summary:[{type:'text',text:value}]})},()=>true);
    const result=await engine.summarize({messages:[]});
    assert.ok(result.summary[0].text.includes(body));
  }
  const empty = productionCompactor({summarize:async()=>({summary:[{type:'text',text:"I'll create a structured checkpoint directly."}]})},()=>true);
  await assert.rejects(empty.summarize({messages:[]}), {code:'checkpoint_incomplete'});
});

test('read binding uses only an existing unambiguous grant, never another child, link, or local edit', async t => {
  const root=await mkdtemp(path.join(os.tmpdir(),'grant-test-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const cwd=path.join(root,'child'), parent=path.join(root,'parent'), grant=path.join(root,'snap');
  await Promise.all([mkdir(cwd),mkdir(grant)]);
  const source=path.join(parent,'plan.json'), snapshot=path.join(grant,'plan.json');
  await writeFile(snapshot,'{}');
  const agent={session:{header:{id:'c',parentSession:'p',origin:'subagent',cwd}}};
  const row={state:'active',parentSessionId:'p',rootPath:cwd,grants:[{kind:'input',parentSessionId:'p',revision:1,source,path:snapshot}]};
  const access={get:id=>id==='p'?{rootPath:parent}:row};
  const resolve=file=>grantedReference(file,agent,access);
  assert.equal(await resolve(source),snapshot);
  assert.equal(await resolve('plan.json'),snapshot);
  assert.equal(await resolve('private.json'),undefined);
  await writeFile(path.join(cwd,'plan.json'),'local');
  assert.equal(await resolve('plan.json'),undefined);
  row.grants[0].parentSessionId='other';
  assert.equal(await resolve(source),undefined);
  row.grants[0].parentSessionId='p';
  await rm(snapshot);
  await symlink(path.join(cwd,'plan.json'),snapshot);
  assert.equal(await resolve(source),undefined);
});

test('role and schema bounds come from actual grants and are isolated per tool', () => {
  const header={origin:'subagent',id:'r',parentSession:'p',cwd:'/child'};
  const grant={kind:'input',parentSessionId:'p',source:'/parent/synthesis/item-quality-'+'a'.repeat(32)+'/item.json'};
  const row={rootPath:'/child',parentSessionId:'p',grants:[grant]};
  const access={get:id=>id==='p'?{rootPath:'/parent'}:row};
  assert.equal(reviewAssigned(access,header,new Set(['p'])),true);
  assert.equal(reviewAssigned(access,header,new Set(['other'])),false);
  row.grants=[];
  assert.equal(reviewAssigned(access,header,new Set(['p'])),false);
  const schema={name:'timeline_tasks',description:'Edit',parameters:{properties:{tasks:{items:{properties:{note:{type:'string'}}}}}}};
  const result=compactToolSchema(schema);
  assert.equal(result.parameters.properties.tasks.items.properties.note.maxLength,400);
  assert.equal(schema.parameters.properties.tasks.items.properties.note.maxLength,undefined);
});

test('native DSH surface accepts archive replacement with only the result content changed', async () => {
  const {Session} = await import('@deepseek-ai/dsh-session');
  const session = Session.create('native-history');
  const body = 'x'.repeat(17000);
  for (let step = 1; step <= 7; step++) {
    const callId = 'tool-' + step;
    session.append('tool/call',{turn:1,step,callId,name:'read',arguments:'{}'});
    session.append('tool/result',{turn:1,step,message:{role:'tool',id:'r' + step, toolCallId:callId,
      source:{kind:'tool',callId},isError:false,content:[{type:'text',text:body}]}},{surfaceOp:'append'});
  }
  const meter = {estimateMessage:m=>m.content[0].text.length};
  assert.ok(pruneReceipts(session,null,meter,true) > 16000);
  const page=readResult(session,{seq:1,call_id:'tool-1'});
  assert.equal(page.text.length,8192);
  assert.equal(session.deriveMessages().length,7);
});

test('the current notice wins over stale copies in either queue order', () => {
  const view = {...version, decision:{state_rev:11}};
  const source = {kind:'benchforge/production-continue',noticeKey:'refresh:recovery:1'};
  const stale = text('Outdated assignment',{...source,receiptVersion:receiptVersion(version)});
  const current = text('Current assignment',{...source,receiptVersion:receiptVersion(view)});
  const user = text('User request',{kind:'user'});
  for (const messages of [[stale,user,current],[current,user,stale]]) {
    const result = projectNotices(history(),{messages},view,createUserMessage);
    assert.deepEqual(result.messages,messages.filter(message=>message!==stale));
  }
  const time = text('Now\nElapsed since preceding model-visible message: unavailable',{kind:'time-context'});
  assert.equal(projectNotices(history(),{messages:[time]},null,createUserMessage).messages[0].content[0].text,'Now');
});

test('delegation shows required input and output fields in the actual compact schema', () => {
  const task = {type:'object',required:['prompt','outputDirectory'],properties:{
    prompt:{type:'string'}, outputDirectory:{type:'string'}, inputFiles:{type:'array',items:{type:'string'}},
  }};
  const schema = {name:'benchforge_prepare',description:'full',parameters:{properties:{
    tasks:{type:'array',items:task}, action:{type:'string',enum:['start','status']},
  }}};
  const projected = compactToolSchema(schema);
  assert.deepEqual(projected.parameters,schema.parameters);
  const native = {name:'subagent',description:'Delegate',parameters:{properties:{cwd:{type:'string',description:'Inherit workspace'}}}};
  assert.match(compactToolSchema(native).parameters.properties.cwd.description,/isolated workspace/);
  assert.equal(native.parameters.properties.cwd.description,'Inherit workspace');
});

test('queued reminders coalesce across attempts only for equivalent recovery notices', () => {
  const source = {kind:'benchforge/production-continue',receiptVersion:receiptVersion(version)};
  const old = text('Check gaps',{...source,noticeKey:'run:recovery:1'});
  const newer = text('Check gaps',{...source,noticeKey:'run:recovery:2'});
  const review = text('Check gaps',{...source,noticeKey:'review',review:{state:'elapsed'}});
  const user = text('Check gaps',{kind:'user'});
  const waiting = text('Wait for evidence',{...source,noticeKey:'other:recovery:1'});
  const messages = [old, user, review, waiting, newer];
  const result = projectNotices(history(), {messages}, version, createUserMessage);
  assert.deepEqual(result.messages,[user, review, waiting, newer]);
});

test('repeated successes share one visible body while distinct long arguments, errors and later revisions survive', () => {
  const s = history();
  const meter = {estimateMessage:m=>m.content[0].text.length};
  const value = 'measured view '.repeat(110);
  const fullPath = 'tasks/' + 'd'.repeat(180);
  function add(id, suffix, content, isError=false) {
    const args = {file_path:fullPath+suffix};
    s.append('tool/call',{name:'read',turn:2,step:id,callId:String(id),arguments:JSON.stringify(args)});
    s.append('tool/result',{turn:2,step:id,message:{role:'tool',id:'m'+id,toolCallId:String(id),
      content:[{type:'text',text:content}],source:{kind:'tool',callId:String(id)},isError}});
  }
  add(1,'a',value);
  add(2,'b',value);
  add(3,'a',value,true);
  add(4,'a',value+' new');
  add(5,'a',value);
  assert.equal(pruneReceipts(s,null,meter,false),0);
  const metrics={repeated_results:0};
  assert.ok(pruneReceipts(s,null,meter,true,metrics)>800);
  assert.equal(metrics.repeated_results,1);
  const texts=s.surface.nodes.map(seq=>s.eventAt(seq).data.message.content[0].text);
  assert.deepEqual(texts.slice(1),[value,value,value+' new',value]);
  assert.equal(readResult(s,JSON.parse(texts[0]).retrieve).text,value);
  assert.equal(pruneReceipts(s,null,meter,true,metrics),0);
  assert.equal(metrics.repeated_results,1);
});

test('only identical earlier errors become recoverable, with status and call pairing intact', () => {
  const s = history();
  const meter = {estimateMessage: m => m.content[0].text.length};
  const body = 'rejected row '.repeat(95);
  const samples = [[true,body],[false,body],[true,body+' changed'],[true,body]];
  for (const [step,[isError,text]] of samples.entries()) {
    const callId = 'read-' + step;
    s.append('tool/call',{name:'read',turn:2,step,callId,arguments:'{"file_path":"notes"}'});
    s.append('tool/result',{turn:2,step,message:{role:'tool',id:'m'+step,toolCallId:callId,isError,
      content:[{type:'text',text}],source:{kind:'tool',callId}}});
  }
  assert.ok(pruneReceipts(s,null,meter,true)>0);
  const [first,...rest] = s.surface.nodes.map(seq => s.eventAt(seq).data.message);
  assert.equal(first.toolCallId,'read-0');
  assert.equal(first.isError,true);
  assert.equal(readResult(s,JSON.parse(first.content[0].text).retrieve).text,body);
  assert.deepEqual(rest.map(m=>[m.isError,m.content[0].text]),samples.slice(1));
  assert.equal(pruneReceipts(s,null,meter,true),0);
});

test('native recovery distinguishes an interrupted call from an undispatched call and a settled result', async () => {
  const {ToolCallRecovery, TOOL_OUTCOME_UNKNOWN, TOOL_NOT_STARTED} = await import('@deepseek-ai/dsh-session');
  const recovery = new ToolCallRecovery();
  const turn=7, step=3;
  let seq=0;
  const event=(type,data,surfaceOp)=>recovery.observe({seq:seq++,time:300,type,data:{turn,step,...data},surfaceOp});
  event('assistant/message',{message:{content:['ok','pending','skipped'].map(id=>({type:'tool-call',id,name:'read',arguments:'{}'}))}},'append');
  event('tool/call',{callId:'ok'});
  event('tool/result',{message:{source:{callId:'ok'},toolCallId:'ok'}},'append');
  event('tool/call',{callId:'pending'});
  const recovered=recovery.results();
  assert.deepEqual(recovered.map(e=>[e.data.message.toolCallId,e.data.error.code]),
    [['pending',TOOL_OUTCOME_UNKNOWN],['skipped',TOOL_NOT_STARTED]]);
  for (const e of recovered) recovery.observe(e);
  assert.deepEqual(recovery.results(),[]);
});
