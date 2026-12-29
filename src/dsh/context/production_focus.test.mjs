import assert from 'node:assert/strict';
import test from 'node:test';
import {mkdtemp, mkdir, writeFile, rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {delegatedFocus, pruneReceipts, withReceipt} from './production_focus.mjs';
import {productionHistory} from './production_history.mjs';

test('the latest visible target survives replay without accumulating repeated notices', () => {
  const events = [];
  const session = {surface:{nodes:[]}, eventAt: index => events[index]};
  const decision = {state_rev:7,contract_rev:2,recovery_work:{revision:3,tasks:[{
    id:'questions/repair',task_id:'work-7',step:'questions',operation:'repair_questions',
    scope:{items:['item_012'], rows:[12], missing:{template:1}},checks:['visibility'],
    completion:{tool:'benchforge_pipeline_run',binding:'question_evidence_by_step'},
  }]}};
  const admission = {messages:[]};
  const current = () => withReceipt(session, admission, {run:'r',plan:'p',decision}, msg => msg);
  const reference = current().messages[0];
  assert.match(reference.content[0].text, /item_012/);
  assert.match(reference.content[0].text, /"task_id":"work-7"/);
  events.push({type:'user/message',data:reference});
  session.surface.nodes.push(0);
  assert.equal(current(),admission);
  session.surface.nodes = [];
  assert.deepEqual(current().messages[0],reference);
  session.surface.nodes.push(0);
  decision.state_rev++;
  assert.match(current().messages[0].content[0].text, /"state_rev":8/);
});

test('only earlier recoverable successes from this run shrink and remain parseable', async t => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'production-focus-'));
  t.after(() => rm(cwd, {recursive:true,force:true}));
  const file = path.join(cwd,'operations','a','result.json');
  await mkdir(path.dirname(file),{recursive:true});
  await writeFile(file,'{"state_rev":3}');
  const events = [];
  const nodes = [];
  const session = {header:{cwd},surface:{nodes},eventAt: i=>events[i],deriveEventMessage:e=>e.data.message,
    append(type,data,intent) {
      const seq = events.length;
      events.push({seq,type,data,...intent});
      if (intent) nodes[nodes.indexOf(intent.surfaceOp.startSeq)] = seq;
    }};
  const meter = {estimateMessage: m => m.content[0].text.length};
  const receipt = {operation_id:'a',run:'run',state_rev:3,full_receipt_in:file};
  const append = (overrides, other = {}) => {
    nodes.push(events.length);
    session.append('tool/result', {message:{role:'tool',source:{kind:'tool',callId:'abc'},
      toolCallId:'abc',content:[{type:'text',text:'A'.repeat(9000)}], ...other},
      meta:{benchforgeReceipt:{...receipt,...overrides},
        benchforgeInvocation:{resolved:{name:'benchforge_pipeline_run'}}}});
  };
  append({});
  append({run:'other'});
  append({state_rev:4});
  append({full_receipt_in:path.join(cwd,'missing')});
  append({},{isError:true});
  append({},{content:[{type:'image'}]});
  const apply = () => pruneReceipts(session,{run:'run',decision:{state_rev:4}},meter);
  assert.ok(apply() > 8000);
  assert.deepEqual(nodes,[7,1,2,3,4,5]);
  assert.equal(events[6].type,'compaction/prune');
  assert.equal(JSON.parse(events[7].data.message.content[0].text).full_receipt_in,file);
  assert.equal(events[0].data.message.content[0].text.length,9000);
  assert.equal(apply(),0);
});

test('a scoped worker gets only its local assignment at compaction and blind sessions stay isolated', async () => {
  const grant = {kind:'input',source:'/parent/collection-assignment.json',path:'/child/a.json',parentSessionId:'p'};
  const row = {state:'active',parentSessionId:'p',grants:[grant]};
  const session = {header:{origin:'subagent',parentSession:'p',id:'worker'},
    surface:{nodes:[0,1,2]},eventAt:seq=>({seq,type:'user/message'})};
  const services = {benchforgeAccess:{get:()=>row},tokenMeter:{measure:()=>({
    nodes:[150000,30000,40000].map((tokens,seq)=>({tokens,seq}))})},
    compaction:{summarize(){},compactRegion:async()=>({summarySeq:4})}};
  const ctx = {get:key=>services[key]};
  const checkpoint = productionHistory({ctx, projection:{stateOf:()=>assert.fail('read parent')},
    logger:{info(){},warn:assert.fail},createMessage:msg=>msg});
  const result = await checkpoint({agent:{ctx,session},signal:new AbortController().signal},{kind:'enter',messages:[]});
  assert.match(result.messages[0].content[0].text,/\/child\/a.json/);
  assert.doesNotMatch(result.messages[0].content[0].text,/parent/);
  row.grants.push({...grant,source:'/synthesis/item-quality-x/item.json'});
  assert.equal(delegatedFocus(ctx,session),undefined);
  row.grants = [grant];
  row.parentSessionId = 'other';
  assert.equal(delegatedFocus(ctx,session),undefined);
});

test('archived simulator results retain the S3 candidate in a scoped child and protect current work', async t => {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'receipt-archive-'));
  t.after(() => rm(cwd, {recursive:true,force:true}));
  const artifact_dir = path.join(cwd, 'operations', 'sim');
  await mkdir(artifact_dir, {recursive:true});
  const receipt = {operation_id:'sim', artifact_dir, action:'collect_trajectories',
    request_id:'route', state:'SUCCEEDED'};
  const file = path.join(artifact_dir, 'result.json');
  const candidate = {state:'candidate', evidence:'s3.jsonl', template_id:'T', candidates:1};
  const events = [];
  const nodes = [];
  const session = {header:{cwd}, surface:{nodes}, eventAt: i => events[i], deriveEventMessage:e => e.data.message,
    append(type,data,intent) {
      const seq = events.length;
      events.push({seq,type,data,...intent});
      if (intent) nodes[nodes.indexOf(intent.surfaceOp.startSeq)] = seq;
    }};
  const add = (changes, isError = false) => {
    nodes.push(events.length);
    session.append('tool/result', {message:{role:'tool', source:{kind:'tool',callId:'route'}, isError,
      toolCallId:'route', content:[{type:'text',text:'Z'.repeat(9000)}]},
      meta:{benchforgeReceipt:{...receipt,...changes},
        benchforgeInvocation:{resolved:{name:'benchforge_isaac_sim'}}}});
  };
  const prune = () => pruneReceipts(session, null, {estimateMessage: m => m.content[0].text.length});
  add({});
  add({state:'RUNNING'});
  add({request_id:'other'});
  add({}, true);
  for (let i = 0; i < 4; i++) add({});
  assert.equal(prune(),0);
  await writeFile(file, JSON.stringify({...receipt, s3_collection:candidate}));
  assert.ok(prune() > 8000);
  assert.deepEqual(nodes,[9,1,2,3,4,5,6,7]);
  const record = JSON.parse(events[9].data.message.content[0].text);
  assert.deepEqual(record.s3_collection, candidate);
  assert.equal(record.full_receipt_in, file);
  assert.equal(prune(),0);
});
