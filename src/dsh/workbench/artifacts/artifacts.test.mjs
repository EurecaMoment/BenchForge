import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {artifactProjection} from './projection.mjs';
import {conversationProducts, openConversationArtifact} from './files.mjs';
import {resolveArtifactRoots} from './scope.mjs';

/** Write a single tool call event with JSON parameters to the real artifact projection. */
function call(state, name, args, seq = 1) {
  return artifactProjection.apply(state, {type: 'tool/call', seq, data: {name, callId: 'c1', arguments: JSON.stringify(args)}});
}

/** Write tool results matching invocations; allow control over error flags, event sequence numbers, and execution metadata. */
function result(state, receipt, {seq = 2, error = false, meta} = {}) {
  return artifactProjection.apply(state, {type: 'tool/result', seq, data: {message: {
    source: {kind: 'tool', callId: 'c1'}, toolCallId: 'c1', isError: error,
    content: [{type: 'text', text: JSON.stringify(receipt)}],
  }, ...(meta ? {meta} : {})}});
}

test('custom collection step IDs retain S3 outputs by receipt schema', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading for this case, completing setup, invocation, and result assertions. Case: custom collection step IDs retain S3 outputs by receipt schema. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'benchforge_pipeline_run', {});
  state = result(state, {state: 'waiting_user', steps: {sensors: {state: 'completed', result: {
    schema: 'benchforge.collection-stage/v1', collection_path: '/tmp/work/collection.json',
    evidence: '/tmp/work/collected.jsonl', annotations: {items: 100},
  }}}});
  assert.deepEqual(state.view.files.map(row => [row.path, row.stage]), [
    ['/tmp/work/collection.json', 'S3'], ['/tmp/work/collected.jsonl', 'S3'],
  ]);
});

test('scene preflight reports and program snapshots belong to S2 without asserting acceptance', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading for this case, completing setup, invocation, and result assertions. Case: scene preflight reports and program snapshots belong to S2 without asserting acceptance. */ () => {
  let state=artifactProjection.init({cwd:'/workspace'});
  state=call(state,'benchforge_scene_preflight',{});
  state=result(state,{schema:'benchforge.scene-diagnostics/v1',status:'blocked',passed:false,
    report_path:'operations/preflight/scene_preflight.json',program_snapshot_path:'operations/preflight/program.json'});
  assert.deepEqual(state.view.files.map(({stage,title})=>[stage,title]),[
    ['S2','Scene pre-check report'],['S2','Scene program snapshot'],
  ]);
  assert.equal(Object.hasOwn(state.view,'state'),false);
  state=call(state,'benchforge_pipeline_status',{});
  state=result(state,{steps:{package:{result:{report_path:'operations/release/report.json'}}}});
  assert.equal(state.view.files.at(-1).stage,'S5');
});

test('declared episode media are displayed in collection while delivery reports stay in S5', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading for this case, completing setup, invocation, and result assertions. Case: declared episode media are displayed in collection while delivery reports stay in S5. */ async t => {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-collection-'));
  t.after(() => fs.rm(folder, {recursive: true, force: true}));
  const names = ['episodes/one/rgb_0.png', 'trajectory.json', 'collection_report.json'];
  for (const name of names) {
    const file = path.join(folder, name);
    await fs.mkdir(path.dirname(file), {recursive: true});
    await fs.writeFile(file, '{}');
  }
  const products = await conversationProducts({sessionId: 'session', roots: [{path: folder, title: 'Workspace'}],
    evidence: [{sessionId: 'session', revision: 1, files: names.map(name => ({path: path.join(folder, name),
      stage: null, title: '', source: 'tool', seq: 1}))}]});
  const byName = Object.fromEntries(products.items.map(row => [row.name, row]));
  assert.equal(byName['rgb_0.png'].stage, 'S3');
  assert.equal(byName['trajectory.json'].stage, 'S3');
  assert.equal(byName['collection_report.json'].stage, 'S5');
  assert.ok(products.items.every(row => row.url));
});

test('production receipts and capture ids are scoped to successful calls', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: production receipts and capture ids are scoped to successful calls. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'benchforge_pipeline_plan', {workspace: '/tmp/work'}, 1);
  state = artifactProjection.apply(state, {type: 'turn/end', seq: 2, data: {}});
  state = result(state, {state: 'planned', artifact_dir: '/tmp/work/operations/one', plan: 'operations/one/plan.json'}, {seq: 3});
  assert.deepEqual(state.view.files.map((file) => [file.path, file.stage]), [['/tmp/work/operations/one/plan.json', 'S1']]);
  assert.equal(state.view.primaryWorkspace, '/tmp/work');

  state = call(state, 'benchforge_scene_status', {workspace: '/tmp/work'}, 4);
  state = result(state, {run_id: 'sf_capture_1', state: 'RUNNING'}, {seq: 5});
  assert.deepEqual(state.view.captureIds, ['sf_capture_1']);

  state = call(state, 'benchforge_pipeline_plan', {workspace: '/tmp/work'}, 6);
  const failed = result(state, {plan: '/tmp/work/failed.json'}, {seq: 7, error: true});
  assert.equal(failed.view.files.some((file) => file.path.endsWith('failed.json')), false);
});

test('resolved invocation metadata preserves canonical artifact scope after a typo', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: resolved invocation metadata preserves canonical artifact scope after a typo. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'benchmarkforge_pipeline_plan', {workspace: '/tmp/wrok'});
  state = result(state, {state: 'planned', plan: 'operations/one/plan.json'}, {meta: {
    benchforgeInvocation: {requested: {name: 'benchmarkforge_pipeline_plan', arguments: {workspace: '/tmp/wrok'}},
      resolved: {name: 'benchforge_pipeline_plan', arguments: {workspace: '/tmp/work'}}},
  }});
  assert.equal(state.view.primaryWorkspace, '/tmp/work');
  assert.deepEqual(state.view.files.map(file => file.path), ['/tmp/work/operations/one/plan.json']);
});

test('waiting pipeline receipts expose step outputs without inventing missing stages', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: waiting pipeline receipts expose step outputs without inventing missing stages. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'benchforge_pipeline_run', {workspace: '/tmp/work'}, 1);
  state = result(state, {state: 'waiting_user', steps: {
    questions: {state: 'completed', result: {
      dataset: '/tmp/work/run/dataset', report: '/tmp/work/run/dataset/quality_report.json',
    }, artifact: {status: 'candidate', result_path: '/tmp/work/run/steps/questions/result.json'}},
    package: {state: 'completed', result: {
      public_bundle: '/tmp/work/run/steps/package/public_bundle.zip',
      authority_bundle: '/tmp/work/run/steps/package/authority_bundle.zip',
    }, artifact: {status: 'candidate', result_path: '/tmp/work/run/steps/package/result.json'}},
  }}, {seq: 2});
  assert.deepEqual(state.view.files.map(({path: file, stage, title}) => [file, stage, title]), [
    ['/tmp/work/run/dataset/quality_report.json', 'S4', 'Question quality report'],
    ['/tmp/work/run/steps/questions/result.json', 'S4', 'Execution result'],
    ['/tmp/work/run/steps/package/public_bundle.zip', 'S5', 'Public data package'],
    ['/tmp/work/run/steps/package/authority_bundle.zip', 'S5', 'Ground truth data package'],
    ['/tmp/work/run/steps/package/result.json', 'S5', 'Execution result'],
  ]);
  assert.equal(state.view.files.some((file) => ['S2', 'S3'].includes(file.stage)), false);
  assert.equal(Object.hasOwn(state.view, 'state'), false);
});

test('formal bundle links appear after the batch is signed', () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  const steps = {package: {result: {public_bundle: '/tmp/work/run/public.zip'}}};
  state = call(state, 'benchforge_pipeline_run', {workspace: '/tmp/work'}, 1);
  state = result(state, {state: 'waiting_user', steps,
    decision: {schema: 'benchforge.decision/v2', release_status: 'pending'}}, {seq: 2});
  assert.deepEqual(state.view.files, []);
  state = call(state, 'benchforge_pipeline_run', {workspace: '/tmp/work'}, 3);
  state = result(state, {state: 'completed', steps,
    decision: {schema: 'benchforge.decision/v2', release_status: 'released'}}, {seq: 4});
  assert.deepEqual(state.view.files.map(row => row.path), ['/tmp/work/run/public.zip']);
});

test('nested task and watch receipts ignore input paths and prose', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: nested task and watch receipts ignore input paths and prose. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'benchforge_pipeline_status', {workspace: '/tmp/work'});
  state = result(state, {
    state: 'running',
    context: {image_path: 'input.png'},
    tasks: [{inputs: {image_path: 'source.png'}, result: {output_path: ['outputs/one.json', 'outputs/two.json']}}],
    watch: {outputs: {receipt_path: 'outputs/watch.json'}, message: 'See /tmp/private.txt'},
    catalog: {steps: {questions: {result: {report: 'Example report with exact counts'}}}},
    contracts: {authority_bundle: 'path'},
    steps: {scene: {inputs: {usd_path: 'source.usd'}, result: {request: {image_path: 'requested.png'}}}},
  });
  assert.deepEqual(state.view.files.map((file) => file.path), [
    '/tmp/work/outputs/one.json', '/tmp/work/outputs/two.json', '/tmp/work/outputs/watch.json',
  ]);
});

test('native Isaac Sim downloads use the ordinary artifact projection without a UI protocol client', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: native Isaac Sim downloads use the ordinary artifact projection without a UI protocol client. */ () => {
  let state = call(artifactProjection.init({cwd: '/tmp/work'}), 'benchforge_isaac_sim', {action: 'download'});
  state = result(state, {action: 'download', job: {job_id: 'native', state: 'SUCCEEDED', operation: 'extension.world.collect'},
    artifacts: [{path: '/tmp/work/artifacts/isaac_sim/native/image/render.png', title: 'Isaac Sim · render.png', stage: 'S3'},
      {path: '/tmp/work/artifacts/isaac_sim/native/depth/depth.npy', title: 'Isaac Sim · depth.npy', stage: 'S3'},
      {path: '/tmp/work/artifacts/isaac_sim/native/archive/dataset.zip', title: 'Isaac Sim · dataset.zip', stage: 'S3'}],
    receipt_path: '/tmp/work/operations/download/job.json'});
  assert.deepEqual(state.view.files.map(row => row.path), [
    '/tmp/work/artifacts/isaac_sim/native/image/render.png',
    '/tmp/work/artifacts/isaac_sim/native/depth/depth.npy',
    '/tmp/work/artifacts/isaac_sim/native/archive/dataset.zip',
    '/tmp/work/operations/download/job.json']);
  assert.deepEqual(state.view.files.map(row => row.stage), ['S3', 'S3', 'S3', null]);
  assert.deepEqual(state.view.captureIds, []);
});

test('failed pipeline calls do not authorize nested output references', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: failed pipeline calls do not authorize nested output references. */ () => {
  const state = call(artifactProjection.init({cwd: '/tmp/work'}), 'benchforge_pipeline_run', {workspace: '/tmp/work'});
  const receipt = {state: 'failed', steps: {questions: {result: {report: 'untrusted.json'}}}};
  assert.deepEqual(result(state, receipt).view.files, []);
  assert.deepEqual(result(state, {...receipt, state: 'completed'}, {error: true}).view.files, []);
});

test('successful direct writes and DSH deliveries become file references', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: successful direct writes and DSH deliveries become file references. */ () => {
  let state = artifactProjection.init({cwd: '/tmp/work'});
  state = call(state, 'write', {file_path: 'outputs/questions.json', content: '[]'}, 1);
  state = result(state, {ok: true}, {seq: 2, meta: {path: '/tmp/work/outputs/questions.json'}});
  assert.deepEqual(state.view.files.map((file) => [file.path, file.stage, file.source]),
    [['/tmp/work/outputs/questions.json', null, 'mutation']]);
  state = artifactProjection.apply(state, {type: 'deliverables/presented', seq: 3, data: {
    turn: 1, callId: 'p1', files: [{path: 'outputs/report.md', description: 'Evaluation Report'}],
  }});
  assert.deepEqual(state.view.files.at(-1), {
    path: '/tmp/work/outputs/report.md', title: 'Evaluation Report', stage: null, source: 'present', seq: 3,
  });
});

test('workspace resolution accepts registered roots and rejects unrelated paths', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: workspace resolution accepts registered roots and rejects unrelated paths. */ async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-products-'));
  t.after(() => fs.rm(directory, {recursive: true, force: true}));
  const registered = path.join(directory, 'registered');
  const production = path.join(registered, 'workspace');
  const unrelated = path.join(directory, 'unrelated');
  await Promise.all([fs.mkdir(production, {recursive: true}), fs.mkdir(unrelated)]);
  const roots = await resolveArtifactRoots({}, [{id: 'registered', path: registered}], unrelated, [{
    sessionId: 'session-parent', cwd: unrelated, primaryWorkspace: production, workspaces: [production], captureIds: [],
  }]);
  assert.deepEqual(roots.map((root) => root.path), [await fs.realpath(registered)]);
});

test('artifact reads expose only declared files contained by authorized workspaces', /** Verify the specific boundaries of native artifact evidence, file ownership, and resource reading in this use case; complete setup, invocation, and result assertions. Use case: artifact reads expose only declared files contained by authorized workspaces. */ async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-products-'));
  t.after(() => fs.rm(directory, {recursive: true, force: true}));
  const rootPath = path.join(directory, 'workspace');
  await fs.mkdir(rootPath);
  const output = path.join(rootPath, 'questions.json');
  await fs.writeFile(output, '{"items":[]}');
  const privateFile = path.join(directory, 'private.txt');
  await fs.writeFile(privateFile, 'private');
  const roots = [{id: 'workspace', path: rootPath, title: 'workspace'}];
  const evidence = [{sessionId: 'session-parent', revision: 8, files: [
    {path: output, title: 'Problem Data', stage: 'S4', source: 'tool', seq: 5},
    {path: privateFile, title: 'Out-of-Bounds Files', stage: null, source: 'present', seq: 6},
  ]}];
  const products = await conversationProducts({sessionId: 'session-parent', evidence, roots});
  assert.equal(products.total, 2);
  assert.equal(products.items[0].status, 'unavailable');
  assert.equal(products.items[1].status, 'available');
  assert.ok(products.items[1].url);
  const request = new Request('http://host/api/artifact');
  const response = await openConversationArtifact(products.items[1].id, {evidence, roots, request});
  assert.equal(response.status, 200);
  assert.equal(await response.text(), '{"items":[]}');
  await assert.rejects(() => openConversationArtifact('arbitrary-path', {evidence, roots, request}), {status: 404});
});

test('replaced historical output cannot consume the live artifact call or publish stale files',()=>{
  for(const surfaceOp of ['replace',{op:'replace',startSeq:1,endSeq:2}]) {
    const state=call(artifactProjection.init({cwd:'/workspace'}),'benchforge_pipeline_run',{});
    const event={seq:2,type:'tool/result',data:{message:{toolCallId:'c1',
      content:[{type:'text',text:JSON.stringify({report_path:'report.json'})}]}}};
    assert.equal(artifactProjection.apply(state,{...event,surfaceOp}),state);
    assert.equal(artifactProjection.apply(state,event).view.files[0].path,'/workspace/report.json');
  }
});
