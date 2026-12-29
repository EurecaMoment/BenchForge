import test from 'node:test';
import assert from 'node:assert/strict';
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
  return {nodes, view, session, events, services, decision, controller, calls, run};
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
