import assert from 'node:assert/strict';
import test from 'node:test';
import {createWorkbenchRequest, createApiHooks} from './api.js';

test('workbench queries use typed Remote methods; mutations retain the write contract', async () => {
  const calls = [], signal = new AbortController().signal;
  const remote = {benchforgeWorkbench: Object.fromEntries(
    ['stageReview', 'progress', 'sceneArtifacts', 'write'].map(method => [method, async (...args) => {
      calls.push({method, args}); return {ok: true, value: {state: 'waiting_user'}};
    }]))};
  const request = createWorkbenchRequest(remote);
  for (const view of ['stage_review', 'progress', 'stage_artifacts']) {
    const result = await request({view, session_id: 'session-owner', workspace_path: '/workspace'}, {signal});
    assert.equal(result.state, 'waiting_user');
  }
  await request({view: 'stage_review', session_id: 'session-owner'}, {body: {action: 'pause'}, signal});
  assert.deepEqual(calls.map(row => row.method), ['stageReview', 'progress', 'sceneArtifacts', 'write']);
  for (const row of calls.slice(0, 3)) {
    assert.equal(row.args[0].session_id, 'session-owner');
    assert.equal(row.args[0].view, undefined);
    assert.equal(row.args[1], signal);
  }
  assert.equal(calls[3].args[1].action, 'pause');
});

async function pollProgress(t, request) {
  const effects = [], timers = [];
  let record;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => {const row = {fn, ms}; timers.push(row); return row;});
  t.mock.method(globalThis, 'clearTimeout', timer => {if (timer) timer.cleared = true;});
  const priorDocument = globalThis.document;
  globalThis.document = {visibilityState: 'visible', addEventListener() {}, removeEventListener() {}};
  let dispose;
  t.after(() => {dispose?.(); globalThis.document = priorDocument;});
  const React = {
    useState: initial => {record = initial; return [record, value => {record = typeof value === 'function' ? value(record) : value;}];},
    useRef: value => ({current: value}), useEffect: effect => effects.push(effect),
  };
  createApiHooks({React}).useRecord(request, {view: 'progress'}, 0, 3000, true);
  dispose = effects[0]();
  await new Promise(resolve => setImmediate(resolve));
  const tick = async () => {
    timers.findLast(row => row.ms === 3000 && !row.cleared).fn();
    await new Promise(resolve => setImmediate(resolve));
    return record;
  };
  return {initial: record, tick};
}

test('an unchanged progress snapshot preserves its record through polling', async t => {
  let revision = 0, changed = false;
  const {initial, tick} = await pollProgress(t, async () => ({
    operations: [{id: 'one', state: changed ? 'completed' : 'running'}],
    snapshot_at: String(++revision),
  }));
  assert.equal(await tick(), initial);
  changed = true;
  const record = await tick();
  assert.notEqual(record, initial);
  assert.equal(record.value.operations[0].state, 'completed');
});

test('partial progress retains verified scene data and current diagnostic fields', async t => {
  let failed = false;
  const verified = {run_id: 'sf_one', tasks: [{task_id: 'one', accepted: true}]};
  const failure = {run_id: 'sf_one', tasks: [], error: 'Could not refresh scene', diagnostic_id: 'diag-one',
    code: 'SCENE_READ_FAILED', error_type: 'PermissionError', status: 'partial', partial: true, stale: true};
  const {tick} = await pollProgress(t, async () => ({
    scenes: {status: failed ? 'partial' : 'available', runs: [failed ? failure : verified]},
  }));
  failed = true;
  const record = await tick();
  const scene = record.value.scenes.runs[0];
  assert.deepEqual(scene.tasks, verified.tasks);
  for (const field of ['diagnostic_id', 'code', 'error_type', 'status', 'partial', 'stale'])
    assert.equal(scene[field], failure[field]);
});
