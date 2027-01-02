import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {attachReviewQueue, loadReviewQueueState, nextReadyQueueRetry, reviewProgress, reviewWork, saveReviewQueueState} from './review_queue.mjs';

test('reviewWork batches full and omitted blind reviews from the current production receipt', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-review-work-'));
  try {
    const run = path.join(root, 'runs', 'run-1');
    const dataset = path.join(root, 'datasets', 'set-1');
    await fs.mkdir(run, {recursive: true});
    await fs.mkdir(dataset, {recursive: true});
    await fs.writeFile(path.join(run, 'state.json'), JSON.stringify({
      state: 'needs_input',
      execution_mode: 'production',
      source_plan: path.join(root, 'plan.json'),
      run_path: run,
      steps: {s5: {state: 'needs_input', result: {
        dataset,
        item_quality: path.join(run, 'quality.json'),
      }}},
    }));
    await fs.writeFile(path.join(run, 'quality.json'), JSON.stringify({
      schema: 'benchforge.delivery-quality/batch-v5',
      issues: [{check: 'independent_review', item_id: 'item_1', required: ['full', 0, 'omit:2', -1, 'bad']}],
    }));
    const jobs = await reviewWork(root, {run, plan: path.join(root, 'plan.json')});
    assert(jobs.every(job => /^\d+:\d+$/.test(job.reportRevision)));
    const target = {run, plan:path.join(root,'plan.json')};
    const key = ({dataset,item_id,omit}) => JSON.stringify({dataset,item_id,omit});
    await saveReviewQueueState(root,target,{jobs:new Map([
      [key(jobs[0]),{state:'accepted',reportRevision:jobs[0].reportRevision}],
      [key(jobs[1]),{state:'failed',reportRevision:'stale'}],
      [key(jobs[2]),{state:'review_retry_exhausted',reportRevision:jobs[2].reportRevision}],
    ])});
    const progress = await reviewProgress(root,target);
    assert.deepEqual(progress.counts,{accepted:1,pending:1,review_retry_exhausted:1});
    assert.equal(progress.attention.length,1);
    assert.equal(progress.attention[0].omit,2);
    assert.equal((await reviewProgress(root,null)).state,'no_active_review');
    assert.deepEqual(jobs.map(({reportRevision, ...job})=>job), [
      {dataset, item_id: 'item_1'},
      {dataset, item_id: 'item_1', omit: 0},
      {dataset, item_id: 'item_1', omit: 2},
    ]);
  } finally {
    await fs.rm(root, {recursive: true, force: true});
  }
});

test('reviewWork rejects a changed plan or a completed run', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-review-scope-'));
  try {
    const run = path.join(root, 'run');
    await fs.mkdir(run, {recursive: true});
    await fs.writeFile(path.join(run, 'state.json'), JSON.stringify({
      state: 'completed',
      execution_mode: 'production',
      source_plan: path.join(root, 'original.json'),
      run_path: run,
      steps: {},
    }));
    assert.deepEqual(await reviewWork(root, {run, plan: path.join(root, 'other.json')}), []);
  } finally {
    await fs.rm(root, {recursive: true, force: true});
  }
});


test('reviewWork follows the committed per-item original or repaired dataset', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-review-routes-'));
  try {
    const run = path.join(root, 'run');
    const repaired = path.join(run, 'steps/package_1/repaired-dataset');
    const original = path.join(run, 'steps/questions_1/dataset');
    await fs.mkdir(repaired, {recursive:true});
    await fs.mkdir(original, {recursive:true});
    const report = path.join(run, 'steps/package_1/item_quality.json');
    const plan = path.join(root, 'plan.json');
    const compact = {dataset:repaired, item_quality:report};
    await fs.writeFile(path.join(run, 'state.json'), JSON.stringify({state:'needs_input', execution_mode:'production',
      source_plan:plan, run_path:run, steps:{package_1:{state:'needs_input', result:compact}}}));
    await fs.writeFile(path.join(run, 'steps/package_1/result.json'), JSON.stringify({...compact,
      item_review_datasets:{item_1:original, item_2:repaired}}));
    await fs.writeFile(report, JSON.stringify({schema:'benchforge.delivery-quality/batch-v5', issues:[
      {check:'independent_review',item_id:'item_1', required:['full']},
      {check:'independent_review',item_id:'item_2', required:['full']},
    ]}));
    const jobs = await reviewWork(root, {run,plan});
    assert.deepEqual(jobs.map(({reportRevision, ...job})=>job), [
      {dataset:original,item_id:'item_1'}, {dataset:repaired,item_id:'item_2'},
    ]);
  } finally {
    await fs.rm(root, {recursive:true,force:true});
  }
});

test('S5 review jobs and returned seals survive a Host restart', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-review-queue-'));
  try {
    const run = path.join(root, 'run');
    const plan = path.join(root, 'plan.json');
    await fs.mkdir(run, {recursive:true});
    await fs.writeFile(path.join(run, 'state.json'), '{}');
    const target = {run, plan};
    const record = {seals:2, attempts:1, nextAdvance:1234, advancePending:true, jobs:new Map([['item-key', {state:'waiting', reportRevision:'10:20', child_id:'child-1'}]])};
    await saveReviewQueueState(root, target, record);
    const restored = await loadReviewQueueState(root, target);
    assert.equal(restored.seals, 2);
    assert.equal(restored.attempts, 1);
    assert.equal(restored.nextAdvance, 1234);
    assert.equal(restored.advancePending, true);
    assert.deepEqual(restored.jobs, [['item-key', {state:'waiting', reportRevision:'10:20', child_id:'child-1'}]]);
    assert.deepEqual(await loadReviewQueueState(root, {run, plan:path.join(root, 'other-plan.json')}),
      {jobs:[], seals:0, attempts:0, nextAdvance:0, advancePending:false});
  } finally {
    await fs.rm(root, {recursive:true, force:true});
  }
});


test('automatic review runner wakes only for due bounded shard retries', () => {
  const now = Date.parse('2026-12-24T00:00:30.000Z');
  const queue = {items:{
    exhausted:{state:'failed',retryable:false,retry_at:null},
    waiting:{state:'waiting',retryable:true,retry_at:'2026-12-24T00:00:40.000Z'},
  }};
  assert.deepEqual(nextReadyQueueRetry(queue, now), {
    retryAt:Date.parse('2026-12-24T00:00:40.000Z'), due:false,
  });
  queue.items.waiting.retry_at = '2026-12-24T00:00:20.000Z';
  assert.deepEqual(nextReadyQueueRetry(queue, now), {
    retryAt:Date.parse('2026-12-24T00:00:20.000Z'), due:true,
  });
  assert.deepEqual(nextReadyQueueRetry({items:{}}, now), {retryAt:null,due:false});
});


async function checkS3Retry(t, {retryDelay, timeout, triggerByEvent = false}) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-s3-retry-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const run = path.join(root, 'run');
  const plan = path.join(root, 'plan.json');
  const statePath = path.join(run, 'state.json');
  await fs.mkdir(run);
  await fs.writeFile(plan, '{}');
  await fs.writeFile(statePath, JSON.stringify({
    state: 'waiting',
    execution_mode: 'production',
    source_plan: plan,
    run_path: run,
    ready_queue: {items: {
      collection_1: {state: 'waiting', retryable: true, retry_at: new Date(Date.now() + retryDelay).toISOString()},
    }},
    steps: {collection_1: {state: 'waiting', result: {stage: 'S3'}}},
  }));
  const parent = {id: 'session-parent', status: 'running', session: {header: {id: 'session-parent'}}};
  const handlers = new Map();
  const warnings = [];
  let advances = 0;
  let cleanup;
  try {
    attachReviewQueue({
      agents: {get: id => id === parent.id ? parent : undefined, list: () => [parent]},
      logger: () => ({warn: error => warnings.push(error?.stack || String(error))}),
      on: (name, handler) => handlers.set(name, handler),
      effect: register => { cleanup = register(); },
    }, {
      review: async () => ({state: 'reviewed'}),
      advance: async () => {
        advances++;
        const state = JSON.parse(await fs.readFile(statePath, 'utf8'));
        state.state = 'running';
        state.ready_queue = {items: {}};
        await fs.writeFile(statePath, JSON.stringify(state));
        return {};
      },
      scopeFor: async () => ({session_id: parent.id, root_path: root}),
      targetFor: () => ({run, plan}),
      limit: 2,
    });
    if (triggerByEvent) {
      const notify = () => handlers.get('session/event')(parent.session, {
        type: 'tool/result', data: {message: {toolName: 'benchforge_pipeline_run'}},
      });
      notify();
      await new Promise(resolve => setTimeout(resolve, 850));
      const state = JSON.parse(await fs.readFile(statePath, 'utf8'));
      state.ready_queue.items.collection_1.retry_at = new Date(Date.now() - 1000).toISOString();
      await fs.writeFile(statePath, JSON.stringify(state));
      notify();
    }
    const deadline = Date.now() + timeout;
    while (!advances && Date.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 25));
    assert.equal(advances, 1, warnings.join('\n'));
  } finally {
    await cleanup?.();
  }
}

test('the durable S3 queue auto-resumes a due transient shard without S5 seals', t =>
  checkS3Retry(t, {retryDelay: 60000, timeout: 1000, triggerByEvent: true}));


async function checkReviewDispatch(result, restore = false) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-s5-dispatch-journal-'));
  let cleanup;
  try {
    const run = path.join(root, 'run');
    const plan = path.join(root, 'plan.json');
    const dataset = path.join(root, 'dataset');
    const report = path.join(run, 'quality.json');
    await fs.mkdir(run, {recursive:true});
    await fs.mkdir(dataset, {recursive:true});
    await fs.writeFile(plan, '{}');
    await fs.writeFile(report, JSON.stringify({
      schema:'benchforge.delivery-quality/batch-v5',
      issues:[{check:'independent_review',item_id:'item_1',required:['full']}],
    }));
    await fs.writeFile(path.join(run, 'state.json'), JSON.stringify({
      state:'needs_input',
      execution_mode:'production',
      source_plan:plan,
      run_path:run,
      steps:{package_1:{state:'needs_input',result:{dataset,item_quality:report}}},
    }));
    const work = await reviewWork(root,{run,plan});
    assert.equal(work.length,1);
    if (restore) {
      const {reportRevision, ...packet} = work[0];
      await saveReviewQueueState(root,{run,plan},{
        jobs:new Map([[JSON.stringify(packet), {...result, reportRevision}]]),advancePending:true,
      });
    }
    const parent = {id:'session-parent',status:'running',session:{header:{id:'session-parent'}}};
    const handlers = new Map();
    let dispatchState;
    let committed;
    let advances = 0;
    const warnings = [];
    const ctx = {
      agents:{get:id=>id===parent.id?parent:undefined,list:()=>[parent]},
      logger:()=>({warn(error){warnings.push(error?.stack || String(error));}}),
      on:(name,handler)=>handlers.set(name,handler),
      effect:register=>{cleanup=register();},
    };
    attachReviewQueue(ctx, {
      review:async()=>{
        const saved=JSON.parse(await fs.readFile(path.join(run,'.benchforge-s5-review-queue.json'),'utf8'));
        dispatchState=saved.jobs.find(([,job])=>job.state==='dispatching')?.[1]?.state;
        return result;
      },
      advance:async()=>{
        committed=await loadReviewQueueState(root,{run,plan});
        const state=JSON.parse(await fs.readFile(path.join(run,'state.json'),'utf8'));
        if (result.state === 'reviewed') state.state='completed';
        await fs.writeFile(path.join(run,'state.json'),JSON.stringify(state));
        advances++;
        return {};
      },
      scopeFor:async()=>({session_id:parent.id,root_path:root}),
      targetFor:()=>({run,plan}),
      limit:2,
    });
    handlers.get('session/event')(parent.session,{
      type:'tool/result',
      data:{message:{toolName:'benchforge_pipeline_run'}},
    });
    const deadline=Date.now()+2500;
    while(!advances && Date.now()<deadline)
      await new Promise(resolve=>setTimeout(resolve,25));
    assert.equal(dispatchState,restore ? undefined : 'dispatching',warnings.join('\n'));
    assert.equal(advances,1,warnings.join('\n'));
    assert.equal(committed.seals,result.state === 'reviewed' ? 1 : 0);
    assert.equal(committed.jobs[0][1].state,result.state);
    assert.equal(committed.jobs[0][1].exhausted,result.exhausted);
    if (result.state !== 'reviewed') {
      let saved=await loadReviewQueueState(root,{run,plan});
      while (saved.advancePending && Date.now() < deadline) {
        await new Promise(resolve=>setTimeout(resolve,25));
        saved=await loadReviewQueueState(root,{run,plan});
      }
      assert.equal(saved.jobs[0][1].exhaustionReported,true);
      assert.equal(saved.advancePending,false);
      handlers.get('session/event')(parent.session,{type:'tool/result',data:{message:{toolName:'benchforge_pipeline_run'}}});
      await new Promise(resolve=>setTimeout(resolve,80));
      assert.equal(advances,1);
    }
  } finally {
    await cleanup?.();
    await fs.rm(root,{recursive:true,force:true});
  }
}

test('S5 review queue commits dispatch state before starting blind reviewers',
  () => checkReviewDispatch({state:'reviewed'}));
test('an exhausted independent answer wakes the runner once without counting a seal',
  () => checkReviewDispatch({state:'review_retry_exhausted'}));
test('a missing independent handoff can trigger repair after all three attempts',
  () => checkReviewDispatch({state:'review_missing',attempts:3,exhausted:true}));
test('restored exhaustion reconciles once without relaunching the reviewer or inventing a seal',
  () => checkReviewDispatch({state:'review_format_invalid',attempts:3,exhausted:true}, true));


test('the durable S3 queue arms a timer before its transient retry deadline', t =>
  checkS3Retry(t, {retryDelay: 1200, timeout: 2500}));

test('review scheduling survives a temporarily unmounted session service and ignores stale callbacks', () => {
  const parent = {id: 'parent', session: {header: {id: 'parent'}}};
  let dispose;
  let reads = 0;
  let sessions;
  const ctx = {
    agents: {list: () => []},
    effect: register => { dispose = register(); },
    get(name) {
      assert.equal(name, 'benchforgeSessions');
      reads++;
      return sessions;
    },
    get benchforgeSessions() {
      throw new Error('cannot get required service "benchforgeSessions" in inactive context');
    },
    logger: () => ({warn: assert.fail}),
    on() {},
  };
  const schedule = attachReviewQueue(ctx, {});
  assert.doesNotThrow(() => schedule(parent));
  sessions = {qualityTarget: () => ({run: 'run', plan: 'plan'})};
  schedule(parent);
  dispose();
  assert.doesNotThrow(() => schedule(parent));
  assert.equal(reads, 2);
});
