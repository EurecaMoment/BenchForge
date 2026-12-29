import test from 'node:test';
import assert from 'node:assert/strict';
import {selectSegment, readSegment, sealSegment} from './segments.mjs';
import {productionHistory} from './production_history.mjs';

function fixture() {
  const events = [
    {type: 'system/message'}, {type: 'user/message'},
    {type: 'assistant/message', data: {message: {content: [{type: 'tool-call'}]}}},
    {type: 'tool/result'}, {type: 'user/message'},
  ];
  const nodes = [500000, 163840, 1000, 64000, 2000].map((tokens, seq) => ({tokens, seq}));
  const session = {header: {}, surface: {replaceGeneration: 0, nodes: nodes.map(row => row.seq)},
    eventAt: seq => ({...events[seq], seq})};
  const calls = [];
  const view = {active: true, run: 'active-run', plan: 'plan.json', stage: 'S3',
    decision: {state_rev: 12, recovery_work: {revision: 2, tasks: [
      {id: 'work-1', step: 'collect', operation: 'collect_evidence', completion: {binding: 'ledger', tool: 'submit'}},
    ]}}};
  const services = {tokenMeter: {measure: () => ({nodes})}, compaction: {
    summarize: async () => {},
    compactRegion: async (start, end) => {
      calls.push([start, end]);
      view.decision.state_rev++;
      return {summarySeq: 100};
    },
  }};
  const ctx = {get: name => services[name]};
  const checkpoint = productionHistory({ctx, projection: {stateOf: () => ({view})},
    logger: {info() {}, warn() {}}, createMessage: message => message});
  const decision = {kind: 'enter', messages: [{content: 'existing'}]};
  const controller = new AbortController();
  const run = () => checkpoint({agent: {ctx, session}, signal: controller.signal}, decision);
  return {nodes, view, session, events, services, decision, controller, calls, run, checkpoint};
}

test('only balanced history is compacted and the reference uses the latest receipt', async () => {
  const f = fixture();
  const result = await f.run();
  assert.deepEqual(f.calls, [[1, 1]]);
  assert.equal(result.messages[0], f.decision.messages[0]);
  const reference = result.messages[1];
  assert.match(reference.content[0].text, /"state_rev":13/);
  assert.match(reference.content[0].text, /work-1/);
  assert.equal(reference.source.kind, 'benchforge/production-continue');
  await f.run();
  assert.equal(f.calls.length, 1);
});

test('fixed overhead, mismatched surfaces, open tools, children and completed runs do not trigger summaries', async () => {
  for (const change of [
    f => { f.nodes[1].tokens = 100; },
    f => { f.nodes[1].seq = 27; },
    f => { f.events[3].type = 'user/message'; },
    f => { f.session.header.origin = 'subagent'; },
    f => { f.view.state = 'completed'; },
    f => { f.decision.kind = 'reject'; },
    f => { delete f.view.decision; },
  ]) {
    const f = fixture();
    change(f);
    assert.equal(await f.run(), f.decision);
    assert.equal(f.calls.length, 0);
  }
});

test('a changed owner never receives a stale checkpoint and abort propagates', async () => {
  const f = fixture();
  f.services.compaction.compactRegion = async () => {
    f.view.run = 'other';
    return {summarySeq: 100};
  };
  assert.equal(await f.run(), f.decision);
  const aborted = fixture();
  aborted.controller.abort();
  await assert.rejects(aborted.run(), {name: 'AbortError'});
});

test('a failed summary keeps the admission and backs off on the next step', async () => {
  const f = fixture();
  f.services.compaction.compactRegion = async () => {
    f.calls.push('attempt');
    throw Error('provider busy');
  };
  assert.equal(await f.run(), f.decision);
  assert.equal(await f.run(), f.decision);
  assert.deepEqual(f.calls, ['attempt']);
});

test('the active preset supplies its own isolated compaction engine', async () => {
  const f = fixture();
  const engine = f.services.compaction;
  delete f.services.compaction;
  f.services.agentPresets = {
    serviceFor(agent, name) {
      assert.equal(agent.session, f.session);
      if (name === 'compaction') return engine;
    },
  };
  const result = await f.run();
  assert.deepEqual(f.calls, [[1, 1]]);
  assert.equal(result.messages.length, 2);
});

const body = '## Primary Request and Intent\nBuild a benchmark\n## Pending Jobs\nCollect evidence\n## Next Step\nResume route 7';
const write = {type: 'tool-call', name: 'write', arguments: JSON.stringify({path: 'unused', content: body})};
const short = [{type: 'text', text: 'I will save a checkpoint.'}];

test('guard is request-local and preserves summary metadata when recovering a structured write', async () => {
  const f = fixture();
  const engine = f.services.compaction;
  const source = {summary: short, rawOutput: [...short, write], usage: {inputTokens: 90}, llmStreamCall: true};
  const summarize = engine.summarize = async input => {
    assert.deepEqual(input, {messages: ['old']});
    return source;
  };
  let saved;
  engine.compactRegion = async function () {
    saved = await this.summarize({messages: ['old'], tools: ['write']});
    return {summarySeq: 50};
  };
  const result = await f.run();
  assert.equal(result.messages.length, 2);
  assert.deepEqual(saved, {...source, summary: [{type: 'text', text: body}]});
  assert.equal(engine.summarize, summarize);
  assert.equal(source.summary, short);
});

test('preambles, placeholders, invalid or ambiguous calls and obsolete owners cannot replace history', async () => {
  for (const rawOutput of [[], [{...write, arguments: '{'}], [write, write], [{...write, name: 'bash'}],
    [{...write, arguments: {content: body.replace('Collect evidence', '(none)')}}],
    [{...write, arguments: {content: '</compacted-summary>' + body}}], [write]]) {
    const f = fixture();
    let attempts = 0;
    let committed = false;
    const engine = f.services.compaction;
    engine.summarize = async () => {
      attempts++;
      if (rawOutput.length === 1 && rawOutput[0] === write) f.view.plan = 'new-plan';
      return {summary: short, rawOutput};
    };
    engine.compactRegion = async function () {
      await this.summarize({messages: []});
      committed = true;
    };
    assert.equal(await f.run(), f.decision);
    assert.equal(await f.run(), f.decision);
    assert.equal(attempts, 1);
    assert.equal(committed, false);
  }
});

test('old write-only checkpoints are restored once for the matching plan and run, with fresh state', async () => {
  const f = fixture();
  const summary = {type: 'compaction/summary', data: {compactionId: 'c', summary: short, rawOutput: [write]}};
  f.events[1] = summary;
  f.events[2] = {type: 'user/message', sourceEventSeqs: [0, 1],
    data: {source: {kind: 'compact-checkpoint', compactionId: 'c'}}};
  f.events[3] = {type: 'user/message', data: {source: {kind: 'benchforge/production-continue',
    noticeKey: JSON.stringify(['benchforge/checkpoint', 'active-run', 1])},
    content: [{text: 'Production receipt at checkpoint: {"plan":"plan.json","run":"active-run"}'}]}};
  f.session.surface.nodes = [0, 2, 3, 4];
  f.view.plan = 'other.json';
  assert.equal(await f.run(), f.decision);
  f.view.plan = 'plan.json';
  const result = await f.run();
  assert.equal(result.messages.length, 3);
  assert.ok(result.messages[1].content[0].text.endsWith(body));
  assert.match(result.messages[2].content[0].text, /"state_rev":12/);
  f.events[4] = {type: 'user/message', data: result.messages[1]};
  assert.equal(await f.run(), f.decision);
  assert.equal(f.calls.length, 0);
});

test('a single outer summary wrapper is normalized before native framing', async () => {
  const f = fixture();
  const engine = f.services.compaction;
  engine.summarize = async () => ({summary: [{type: 'text', text: '<compacted-summary>'+body+'</compacted-summary>'}]});
  let saved;
  engine.compactRegion = async function () {
    saved = await this.summarize({messages: []});
    return {summarySeq: 20};
  };
  await f.run();
  assert.equal(saved.summary[0].text, body);
});

test('short history requires addressable work and retains at least 32 Ki tokens in complete pairs', async () => {
  for (const eligible of [true, false]) {
    const f = fixture();
    const task = f.view.decision.recovery_work.tasks[0];
    if (eligible) task.task_id = 'work-address';
    f.nodes[1].tokens = 70 * 1024;
    f.nodes[3].tokens = 31 * 1024;
    await f.run();
    assert.deepEqual(f.calls, eligible ? [[1, 1]] : []);
  }
});

test('short windows carry all handles and use the original budget when references do not fit', async () => {
  const f = fixture();
  const work = f.view.decision.recovery_work;
  work.tasks = Array.from({length:9}, (_, i) => ({...work.tasks[0],
    task_id:'ref-'+i, scope:{items:['x'.repeat(950)]}}));
  f.nodes[1].tokens = 80 * 1024;
  work.tasks[8].task_id = 'x'.repeat(2100);
  await f.run();
  assert.equal(f.calls.length,0);
  work.tasks[8].task_id = 'ref-8';
  const reply = await f.run();
  assert.equal(f.calls.length,1);
  for (const task of work.tasks) assert.ok(reply.messages.at(-1).content[0].text.includes(task.task_id));
});

test('a verified stage boundary segments long work once, without reopening previous stages', async () => {
  const f=fixture();
  f.view.decision.recovery_work.tasks[0].task_id='repair';
  Object.assign(f.view.decision,{target:200, certified_coverage:199, authored:166});
  f.nodes[1].tokens=39*1024;
  f.nodes[3].tokens=32*1024;
  await f.run();
  assert.equal(f.calls.length,0);
  f.view.stage='S4';
  f.view.decision.certified_coverage=200;
  await f.run();
  assert.deepEqual(f.calls,[[1,1]]);
  assert.equal(f.checkpoint.metrics().stage_checkpoints,1);
  f.view.stage='S3';
  f.view.decision.certified_coverage=198;
  await f.run();
  assert.equal(f.calls.length,1);
});

test('checkpoint failure counters survive admission backoff without exposing any request data', async () => {
  const f=fixture();
  f.services.compaction.compactRegion=async()=>{throw Object.assign(Error('private'),{code:'checkpoint_incomplete'});};
  await f.run();
  await f.run();
  const report=f.checkpoint.metrics();
  assert.equal(report.attempts,1);
  assert.equal(report.deferred,1);
  assert.equal(report.incomplete,1);
  assert.ok(!JSON.stringify(report).includes('private'));
  report.deferred=0;
  assert.equal(f.checkpoint.metrics().deferred,1);
});

test('segments retain instructions, recent exchanges and unresolved work, with exact paginated reads', async () => {
  const f = fixture();
  const text = 'a'.repeat(8191)+'😀'+'b'.repeat(8000);
  const events = [{type:'user/message',data:{source:{kind:'user'}}}];
  for (let i=0;i<6;i++) {
    events.push({type:'assistant/message',data:{message:{content:[{type:'tool-call',id:'call'+i}]}}});
    events.push({type:'tool/result',data:{message:{toolCallId:'call'+i,content:[{type:'text',text}]}}});
  }
  const nodes = events.map((_,seq)=>seq);
  const session = {header:{},surface:{nodes, replaceGeneration:0},eventAt:seq=>({...events[seq],seq})};
  const meter = {nodes:nodes.map(seq=>({seq,tokens:8000}))};
  const span = selectSegment(session,meter,f.view,false);
  assert.equal(span.start,1);
  assert.equal(span.end,6);
  const signal = new AbortController().signal;
  const engine = {compactRegion() {return this.summarize();}};
  await assert.rejects(sealSegment(engine,{session},signal,span,f.view,()=>false),/receipt changed/);
  const summary = await sealSegment(engine,{session},signal,span,f.view,()=>true);
  f.view.decision.in_flight = ['capture'];
  assert.equal(selectSegment(session,meter,f.view,false),undefined);
  events.push({type:'compaction/summary',data:{...summary,shadowedRange:span,compactionId:'test',shadowedSeqs:nodes.slice(1,7)}});
  events.push({type:'user/message',data:{source:{kind:'compact-checkpoint',compactionId:'test'}},sourceEventSeqs:[0,13]});
  session.surface.nodes=[0,14,...nodes.slice(7)];
  assert.equal(readSegment(session,{segment:1}).results.length,3);
  const page = readSegment(session,{segment:1,seq:2});
  assert.equal(page.next_offset,8191);
  assert.equal(page.text+readSegment(session,{segment:1,seq:2,offset:page.next_offset}).text,text);
  assert.throws(()=>readSegment(session,{segment:1,seq:8}));
  assert.throws(()=>readSegment(session,{segment:2}));
});
