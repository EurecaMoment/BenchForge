import test from 'node:test';
import assert from 'node:assert/strict';
import {createReleaseBoundary} from './release_runtime.mjs';

test('a release drains current tools and queues successor tools until adoption completes', async () => {
  let execute;
  const cleanups = [];
  const boundary = createReleaseBoundary({
    on: (_name, middleware) => { execute = middleware; },
    effect: callback => cleanups.push(callback()),
  }, {backendActive: async () => false});
  const firstDone = Promise.withResolvers();
  const first = execute({name: 'benchforge_pipeline_run'}, () => firstDone.promise);
  await Promise.resolve();
  let adopting = false, secondStarted = false;
  const adopted = Promise.withResolvers();
  const release = boundary(async () => { adopting = true; await adopted.promise; });
  const second = execute({name: 'benchforge_scene_evidence'}, () => { secondStarted = true; });
  firstDone.resolve();
  await first;
  assert.equal(secondStarted, false);
  while (!adopting) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(secondStarted, false);
  adopted.resolve();
  await release;
  await second;
  assert.equal(secondStarted, true);
  cleanups.forEach(cleanup => cleanup());
});

test('failed adoption releases queued tools and retains the original error', async () => {
  let execute;
  const boundary = createReleaseBoundary({on: (_name, middleware) => { execute = middleware; }, effect() {}},
    {backendActive: async () => false});
  await assert.rejects(boundary(async () => { throw new Error('adoption failed'); }), /adoption failed/);
  let ran = false;
  await execute({name: 'benchforge_scene_evidence'}, () => { ran = true; });
  assert.equal(ran, true);
});

test('Host replacement closes retired domains and ignores Loader mutations of prior declarations', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const profile = {overlays: []}, order = [];
  const overlays = [{insert: [{id: 'benchforge-access', name: 'access-new'},
    {id: 'benchforge-workbench-ui', name: 'ui-new'}]}];
  await publishHostGeneration({
    ctx: {loader: {entries: () => []}, get: () => ({get: () => ({close: async () => order.push('close')})})},
    root: {}, profile, overlays,
    domainOwners: [{id: 'benchforge-access', storage_domain: 'benchforge_access'}],
    requiredIds: ['benchforge-access', 'benchforge-workbench-ui'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async (_root, patches, _name, required) => {
      if (!required.length) {
        order.push('retire');
        assert.equal(patches[0].insert.some(row => row.id === 'benchforge-access'), false);
        profile.overlays[0].insert.forEach(row => { row.disabled = true; });
      } else {
        order.push('adopt');
        assert.equal(patches[0].insert.length, 2);
        assert.equal(patches[0].insert.some(row => row.disabled), false);
      }
    },
  });
  assert.deepEqual(order, ['retire', 'close', 'adopt']);
  assert.equal(overlays[0].insert.some(row => row.disabled), false);
});

test('settled required entries recover disposal tombstones without changing an explicit disabled target', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const entry = {options: {id: 'query'}, disabled: true, fiber: {state: 4},
    async update(options) { assert.equal(options.disabled, false); this.disabled = false; this.fiber.state = 2; }};
  const profile = {overlays: []};
  await publishHostGeneration({
    ctx: {loader: {entries: () => [entry], await: async () => {}}, get() {}},
    root: {}, profile, overlays: [{insert: [{id: 'query', name: 'query-new'}]}],
    domainOwners: [], requiredIds: ['query'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async () => { throw new Error('required dependent pending'); },
  });
  assert.equal(entry.fiber.state, 2);
});

test('Host replacement retires nested preset plugins before loading their next generation', async () => {
  const {publishHostGeneration} = await import('./release_runtime.mjs');
  const profile = {overlays: []}, order = [];
  const overlays = [{insert: [{id: 'preset-benchforge', config: {
    plugins: [{id: 'benchforge-tools', name: 'tools-new'}, {id: 'other', name: 'other-old'}],
  }}]}];
  await publishHostGeneration({
    ctx: {loader: {entries: () => []}, get() {}},
    root: {}, profile, overlays, domainOwners: [],
    requiredIds: ['preset-benchforge', 'benchforge-tools'],
    retiredIds: ['benchforge-tools'],
    readPatches: (_name, value) => value.overlays,
    reconcile: async (_root, patches, _name, required) => {
      const plugins = patches[0].insert[0].config.plugins;
      if (!required.length) {
        order.push('retire');
        assert.deepEqual(plugins, [{id: 'other', name: 'other-old'}]);
      } else {
        order.push('adopt');
        assert.deepEqual(plugins, [{id: 'benchforge-tools', name: 'tools-new'}, {id: 'other', name: 'other-old'}]);
      }
    },
  });
  assert.deepEqual(order, ['retire', 'adopt']);
});
