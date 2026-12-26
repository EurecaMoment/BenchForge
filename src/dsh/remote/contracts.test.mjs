import assert from 'node:assert/strict';
import test from 'node:test';
import {WorkbenchRemote} from './lib/types/index.js';
import {TYPERT_REMOTE} from './lib/typert.remote-client.js';

/** Create a native remote service instance with the specified caller identity to test owner access restrictions. */
function service(dispatch, kind = 'owner') {
  const remote = new WorkbenchRemote(dispatch);
  remote.ctx = {invocation: {peer: {principal: {kind}}}};
  return remote;
}

test('typed workbench routes retain session identity, cancellation and backend state', /** Verify specific boundaries for native remote interface identity and response contracts in this case; complete preparation, invocation, and result assertions. Case: typed workbench routes retain session identity, cancellation and backend state. */ async () => {
  const signal = new AbortController().signal;
  const review = {state: 'check_failed', can_continue: false, wait_seconds: 300,
    checks_completed: 1, check_failure: {error: 'Missing real evidence'}};
  const remote = service(async (url, request) => {
    assert.equal(url.searchParams.get('view'), 'stage_review');
    assert.equal(url.searchParams.get('session_id'), 'session-owner');
    assert.equal(request.signal, signal);
    return review;
  });
  assert.deepEqual(await remote.stageReview({session_id: 'session-owner', workspace_path: '/workspace'}, signal), review);
});

test('typed artifact and progress routes reject missing projections and require the owner', /** Verify specific boundaries for native remote interface identity and response contracts in this case; complete preparation, invocation, and result assertions. Case: typed artifact and progress routes reject missing projections and require the owner. */ async () => {
  const query = {session_id: 'session-owner', workspace_path: '/workspace'};
  const remote = service(async () => ({state: 'completed'}));
  await assert.rejects(remote.sceneArtifacts({...query, scene: 'sf_one'}, undefined), /Invalid scene artifact/);
  await assert.rejects(remote.progress(query, undefined), /Invalid progress/);
  let called = false;
  const forbidden = service(async () => {called = true; return {};}, 'guest');
  await assert.rejects(forbidden.stageReview(query, undefined), /requires the host owner/);
  assert.equal(called, false);
});

test('workspace migration is owner-only for both preview and explicit selection', /** Verify specific boundaries for native remote interface identity and response contracts in this case; complete preparation, invocation, and result assertions. Case: workspace migration is owner-only for both preview and explicit selection. */ async () => {
  const query = {view: 'workspace_migration', session_id: 'session-legacy'};
  let calls = 0;
  /** Assert session query parameter retention, record remote dispatch counts, and echo the request method. */
  const dispatch = async (url, request) => {
    calls++;
    assert.equal(url.searchParams.get('session_id'), 'session-legacy');
    return {method: request.method};
  };
  const forbidden = service(dispatch, 'guest');
  await assert.rejects(forbidden.read(query), /requires the host owner/);
  await assert.rejects(forbidden.write(query, {selected: []}), /requires the host owner/);
  assert.equal(calls, 0);
  const owner = service(dispatch);
  assert.deepEqual(await owner.read(query), {method: 'GET'});
  assert.deepEqual(await owner.write(query, {source_revision: {cursor: 3}, selected: []}), {method: 'POST'});
  assert.equal(calls, 2);
});

test('all workbench routes project strict JSON input and output schemas', () => {
  for (const descriptor of TYPERT_REMOTE.descriptors) {
    assert.ok(descriptor.result.jsonSchema, descriptor.method);
    for (const parameter of descriptor.parameters) {
      assert.ok(parameter.codec.jsonSchema, descriptor.method + ': ' + parameter.name);
    }
  }

  const read = TYPERT_REMOTE.descriptors.find(descriptor => descriptor.method === 'read');
  const query = read.parameters[0].codec.create();
  const sceneLibrary = {view: 'scene_library', session_id: 'session-owner', workspace_path: '/workspace',
    origin: 'selected', q: 'kitchen', page: '1', page_size: '12'};
  assert.deepEqual(query.parse(sceneLibrary), sceneLibrary);
  const result = {items: [{revision: 0, metadata: {colors: ['blue', null]}}], total: 1};
  assert.deepEqual(read.result.create().parse(result), result);
});
