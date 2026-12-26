import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductionInput, PRODUCTION_SOURCE} from './production-input.js';

/** Construct native input and session fixtures with specified permissions, recording queries initiated during production configuration serialization. */
function composer(permission) {
  const sessionId = 'production-session';
  const demand = {mode: 'new', count: 10, capability: 'spatial', executionMode: 'production', quantityContract: 'exact'};
  const ref = JSON.stringify({version: 1, sessionId, demand});
  const queries = [];
  const state = {draft: '\uFFFCCollect indoor observations', attachmentIds: [],
    occurrences: [{source: PRODUCTION_SOURCE, ref, offset: 0, length: 1}]};
  const session = {projections: {/** Provide a projection reader for current presets and permissions, verifying that production entry points comply with native permissions. */ faceOf: (key) => ({/** Return permission values specified by BenchForge presets or use cases based on projection keys. */ getSnapshot: () =>
    key === 'agentPreset' ? 'benchforge' : {currentValue: permission}})}};
  const ctx = {sessions: {/** Return the native binding of the current test session. */ binding: () => ({session}),
    list: {/** Return a session storage snapshot containing the test working directory. */ getSnapshot: () => ({byId: {[sessionId]: {cwd: '/workspace'}}})}},
    conversation: {input: {/** Provide a snapshot reader for the current session’s native input state. */ for: () => ({state: {/** Return the current draft and configuration block state of the test input box. */ getSnapshot: () => state}})}}};
  const {source} = createProductionInput({ctx, /** Retain or query test localization keys to facilitate assertion of status text. */ t: (key) => key,
    /** Return fixed production instructions to facilitate assertions on configuration block serialization results. */
    productionRequest: () => 'Production request', /** Return fixed scenario context to check if serialization supplements constraints. */ productionContext: () => ' with scene policy',
    /** Record queries required for configuration serialization, returning corresponding scenario selections, plan templates, or review statuses. */
    requestWorkbench: async (query) => {
      queries.push(query);
      return {scene_selection: {allow_new_scenes: true},
        plan_template: {schema: 'benchforge.assessment-template/v1', assessment: {}},
        stage_review: {state: 'idle'}}[query.view];
    }});
  return {/** Invoke the real production configuration encoder to validate permissions and request content validation. */ serialize: () => source.codec.serialize(ref, new AbortController().signal), queries, state};
}

test('workspace write submits configured production without changing the ordinary draft or permissions', /** Verify specific boundaries of workspace data reading, production configuration, and stage display in this use case, completing preparation, invocation, and result assertions. Use case: workspace write submits configured production without changing the ordinary draft or permissions. */ async () => {
  const input = composer('workspace-write');
  const before = structuredClone(input.state);
  assert.equal(await input.serialize(), 'Production request with scene policy\n\n');
  assert.deepEqual(input.state, before);
  assert.equal(input.queries.length, 3);
  assert.ok(input.queries.every((query) => query.workspace_path === '/workspace'));
});

test('explicit full access remains usable, while read-only and unresolved permissions cannot submit', /** Verify specific boundaries of workspace data reading, production configuration, and stage display in this use case, completing preparation, invocation, and result assertions. Use case: explicit full access remains usable, while read-only and unresolved permissions cannot submit. */ async () => {
  await composer('danger-full-access').serialize();
  for (const mode of ['read-only', 'custom', undefined]) {
    const input = composer(mode);
    await assert.rejects(input.serialize(), /permissionsPending/);
    assert.deepEqual(input.queries, []);
  }
});


test('Host Auto production modes keep the configured composer usable', async () => {
  for (const mode of ['auto', 'auto-review']) {
    const input = composer(mode);
    assert.equal(await input.serialize(), 'Production request with scene policy\n\n');
    assert.equal(input.queries.length, 3);
  }
});
