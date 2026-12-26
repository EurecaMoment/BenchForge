import assert from 'node:assert/strict';
import test from 'node:test';
import {createReviewPolicy, reviewDenial} from './review_policy.mjs';
import {currentAccessScope, runWithAccessScope} from '../access/context.mjs';

const pending = {stage: 'S1', state: 'waiting_user'};
const access = {
  scopeForHeader: async header => ({session_id: header.id, root_path: header.cwd}),
};

test('pending reviews block shell, direct simulation, production and delegation routes', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: pending reviews block shell, direct simulation, production and delegation routes. */ () => {
  for (const name of ['bash', 'run_code', 'shell_write', 'shell_start', 'benchforge_task_code',
    'benchforge_capture', 'benchforge_run', 'benchforge_pipeline_run', 'benchforge_prepare',
    'subagent', 'benchforge_isaac_sim']) {
    assert.equal(reviewDenial({name, arguments: {action: 'invoke'}}, pending, '/workspace')?.info.code, 'STAGE_REVIEW_PENDING', name);
  }
  assert.ok(reviewDenial({name: 'benchforge_stage_review', arguments: {action: 'continue'}}, pending, '/workspace'));
  assert.ok(reviewDenial({name: 'benchforge_stage_review', arguments: {action: 'instruction'}}, pending, '/workspace'));
});

test('reads, status, previews, validated plans and bounded draft edits remain usable', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: reads, status, previews, validated plans and bounded draft edits remain usable. */ () => {
  for (const name of ['read', 'read_image', 'glob', 'grep', 'present', 'timeline_tree', 'timeline_tasks', 'benchforge_pipeline_catalog',
    'benchforge_scene_evidence', 'benchforge_wait', 'benchforge_pipeline_plan']) {
    assert.equal(reviewDenial({name}, pending, '/workspace'), undefined, name);
  }
  assert.equal(reviewDenial({name: 'benchforge_prepare', arguments: {action: 'status'}}, pending, '/workspace'), undefined);
  for (const args of [{}, {action: 'start'}]) {
    assert.ok(reviewDenial({name: 'benchforge_prepare', arguments: args}, pending, '/workspace'));
  }
  for (const action of ['guide', 'capabilities', 'catalog', 'assets', 'status', 'wait', 'download']) {
    assert.equal(reviewDenial({name: 'benchforge_isaac_sim', arguments: {action}}, pending, '/workspace'), undefined);
  }
  for (const action of ['healthz', 'api_catalog', 'get_job', 'watch_job', 'download_artifact']) {
    assert.ok(reviewDenial({name: 'benchforge_isaac_sim', arguments: {action}}, pending, '/workspace'));
  }
  assert.equal(reviewDenial({name: 'write', arguments: {file_path: 'tasks/scene/draft.py'}}, pending, '/workspace'), undefined);
  for (const file of ['config/service.json', 'operations/run/steps/collection/result.json', 'tasks/../../config/service.json']) {
    assert.ok(reviewDenial({name: 'write', arguments: {file_path: file}}, pending, '/workspace'));
  }
});

test('released reviews and ordinary chats do not reduce tool concurrency or capability', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: released reviews and ordinary chats do not reduce tool concurrency or capability. */ () => {
  for (const review of [null, {state: 'elapsed'}, {state: 'continued'}]) {
    assert.equal(reviewDenial({name: 'bash'}, review, '/workspace'), undefined);
  }
  assert.ok(reviewDenial({name: 'bash'}, {stage: 'S2', state: 'paused'}, '/workspace'));
  assert.ok(reviewDenial({name: 'bash'}, {stage: 'S2', state: 'needs_input'}, '/workspace'));
});

test('child operations use the verified parent identity and workspace', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: child operations use the verified parent identity and workspace. */ async () => {
  const observed = [];
  const parent = {id: 'parent', session: {header: {id: 'parent', cwd: '/workspace'}}};
  const guard = createReviewPolicy({access, agents: new Map([['parent', parent]]),
    /** Return audit snapshots controlled by use cases, and record the actual session ownership read when necessary. */
    readReview: (workspace, id) => {observed.push([workspace, id]); return pending;}});
  assert.ok(await guard({name: 'benchforge_pipeline_run', agent: {id: 'child', session: {header: {cwd: '/workspace/synthesis/child', parentSession: 'parent'}}}}));
  assert.deepEqual(observed, [['/workspace', 'parent']]);
});

test('an unloaded parent cannot hide its review behind a child working directory', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: an unloaded parent cannot hide its review behind a child working directory. */ async () => {
  const guard = createReviewPolicy({agents: new Map(), /** Return audit snapshots controlled by use cases, and record the actual session ownership read when necessary. */ readReview: () => null});
  const agent = {id: 'child', session: {header: {cwd: '/workspace/synthesis/child', parentSession: 'parent'}}};
  assert.equal(await guard({name: 'bash', agent}), undefined);
  assert.ok(await guard({name: 'benchforge_pipeline_run', agent}));
  assert.equal(await guard({name: 'read', agent}), undefined);
});

test('independent child drafts use the child root while production reads the parent review', /** Verify the specific boundaries of production stage status, review gates, and task continuation in this use case, completing setup, invocation, and result assertions. Use case: independent child drafts use the child root while production reads the parent review. */ async () => {
  const observed = [], parent = {id: 'parent', session: {header: {id: 'parent', cwd: '/managed/parent'}}};
  const guard = createReviewPolicy({access, agents: new Map([['parent', parent]]),
    /** Return audit snapshots controlled by use cases, and record the actual session ownership read when necessary. */
    readReview: (workspace, id) => {observed.push([workspace, id]); return pending;}});
  const agent = {id: 'child', session: {header: {cwd: '/managed/child', parentSession: 'parent'}}};
  assert.equal(await guard({name: 'write', arguments: {file_path: '/managed/child/tasks/draft.py'}, agent}), undefined);
  assert.ok(await guard({name: 'write', arguments: {file_path: '/managed/parent/tasks/plan.py'}, agent}));
  assert.ok(await guard({name: 'benchforge_capture', agent}));
  assert.deepEqual(observed, [['/managed/parent', 'parent'], ['/managed/parent', 'parent']]);
});

test('parent credentials apply only to the stage review request', async () => {
  const parent = {id: 'parent', session: {header: {id: 'parent', cwd: '/managed/parent'}}};
  const child = {id: 'child', session: {header: {id: 'child', cwd: '/managed/child', parentSession: 'parent'}}};
  const policy = createReviewPolicy({
    access, agents: new Map([['parent', parent]]),
    readReview: async (workspace, id) => {
      await Promise.resolve();
      assert.deepEqual(currentAccessScope(), {session_id: id, root_path: workspace});
      return {state: 'continued'};
    },
  });
  const childScope = await access.scopeForHeader(child.session.header);
  await runWithAccessScope(childScope, async () => {
    assert.equal(await policy({name: 'bash', agent: child}), undefined);
    assert.deepEqual(currentAccessScope(), childScope);
  });
});

test('a child cannot run general task code during stage review', () => {
  const agent = {session: {header: {origin: 'subagent'}}};
  const review = {stage: 'S2', state: 'waiting_user'};
  assert.ok(reviewDenial({agent, name: 'benchforge_task_code', arguments: {workspace_id: 'scene-preview'}},
    review, '/child'));
  assert.ok(reviewDenial({agent, name: 'benchforge_task_code', arguments: {workspace_id: 'different'}},
    review, '/child'));
  assert.ok(reviewDenial({agent, name: 'benchforge_capture', arguments: {workspace_id: 'scene-preview'}},
    review, '/child'));
});


test('dedicated child scene preview remains available behind the parent stage gate', () => {
  const review = {stage: 'S2', state: 'waiting_user'};
  const child = {session: {header: {origin: 'subagent'}}};
  assert.equal(reviewDenial({agent: child, name: 'benchforge_scene_preview', arguments: {}}, review, '/child'), undefined);
  assert.ok(reviewDenial({name: 'benchforge_scene_preview', arguments: {}}, review, '/workspace'));
});

test('local drafts survive review service outages while a verified pause and formal review still gate work', async () => {
  const notices = [];
  const parent = {id: 'parent', cwd: '/managed/parent'};
  const child = {id: 'child', session: {header: {id: 'child', cwd: '/managed/child',
    parentSession: parent.id, origin: 'subagent'}}};
  const assignment = {parent_session_id: parent.id, design_id: 'scene'};
  let review = {stage: 'S2', state: 'waiting_user'};
  let pause;
  const policy = createReviewPolicy({
    access: {...access, get: () => ({rootPath: child.session.header.cwd,
      parentSessionId: parent.id, sceneAssignment: assignment}), storedHeader: () => parent},
    localReview: () => pause,
    readReview: async (workspace, id) => {
      notices.push([workspace, id, currentAccessScope()?.session_id]);
      if (!review) throw new Error('unavailable');
      return review;
    },
  });
  const call = (name, args) => policy({agent: child, name, arguments: args});
  assert.equal(await call('benchforge_capture'), undefined);
  assert.deepEqual(notices, [[parent.cwd, parent.id, parent.id]]);
  review = pending;
  assert.equal((await call('benchforge_capture')).info.code, 'STAGE_REVIEW_PENDING');
  review = null;
  assert.equal(await call('benchforge_task_code'), undefined);
  assert.equal(await call('benchforge_prepare', {action: 'append_inputs'}), undefined);
  assert.equal(notices.length, 2);
  assert.equal((await call('benchforge_capture')).info.code, 'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE');
  pause = {stage: 'S2', state: 'paused'};
  assert.equal((await call('benchforge_task_code')).info.code, 'STAGE_REVIEW_PENDING');
  assert.equal(await call('write', {file_path: 'tasks/scene/draft.py'}), undefined);
  assert.equal(notices.length, 3);
});


test('paused production retains task-code status, artifact and candidate reads', () => {
  const review = {state:'paused', stage:'S2'};
  for (const action of ['status','artifacts','screen']) {
    assert.equal(reviewDenial({name:'benchforge_task_code',arguments:{action}},review,'/workspace'), undefined);
  }
  assert.ok(reviewDenial({name:'benchforge_task_code',arguments:{action:'submit'}},review,'/workspace'));
});
