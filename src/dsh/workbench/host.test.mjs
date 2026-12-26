import assert from 'node:assert/strict';
import {mkdtemp, rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {createWorkbenchHandler} from '../dist/workbench.mjs';

test('scene selection resolves the explicitly requested registered conversation workspace', async t => {
  const parent = await mkdtemp(path.join(os.tmpdir(), 'benchforge-parent-'));
  const child = await mkdtemp(path.join(os.tmpdir(), 'benchforge-child-'));
  t.after(() => Promise.all([rm(parent, {recursive: true}), rm(child, {recursive: true})]));
  const commands = [];
  let familyReads = 0;
  const handler = createWorkbenchHandler({
    productionConfig: '/service.json',
    _executePython: async (_python, args) => {
      commands.push(args);
      const selection = {selected: [], allow_new_scenes: false, version: args.includes('save') ? 1 : 0, sources: []};
      return {stdout: JSON.stringify(args.includes('list') ? {items: [], selection} : selection)};
    },
  }, () => [{id: 'parent', path: parent}, {id: 'child', path: child}], async () => {
    familyReads++;
    return [];
  });
  const url = new URL('http://local/api/benchforge/workbench');
  url.searchParams.set('view', 'scene_selection');
  url.searchParams.set('session_id', 'session-parent');
  url.searchParams.set('workspace_path', parent);

  const response = await handler(new Request(url));
  assert.equal(response.status, 200);
  assert.deepEqual((await response.json()).sources, []);
  assert.ok(commands[0].includes(parent));
  assert.ok(!commands[0].includes(child));
  const list = new URL(url);
  list.searchParams.set('view', 'scene_library');
  const selectedOnly = new URL(list);
  selectedOnly.searchParams.set('origin', 'selected');
  assert.equal((await handler(new Request(list))).status, 200);
  assert.equal((await handler(new Request(selectedOnly))).status, 200);
  const save = await handler(new Request(url, {method: 'POST', body: JSON.stringify({
    version: 0, selected: [], allow_new_scenes: true,
  })}));
  assert.equal(save.status, 200);
  assert.ok(commands[3].includes('save'));
  const cached = await handler(new Request(list));
  assert.equal((await cached.json()).selection.version, 1);
  assert.equal(commands.length, 4);
  assert.equal((await handler(new Request(selectedOnly))).status, 200);
  assert.equal(commands.length, 5);
  assert.equal(familyReads, 0);
});


test('complete pipeline scene membership includes scenes beyond the initial display page', async()=>{
  const {pipelineSceneIds} = await import('./projections/run_queries.mjs');
  const scenes = Array.from({length:21},(_row,index)=>({run_id:'sf_'+index}));
  assert.deepEqual(pipelineSceneIds({steps:{accepted:{result:{scenes}}}}),scenes.map(row=>row.run_id));
});


test('stage release uses the current session binding without choosing from sidebar workspaces', async () => {
  const id = 'session-8c95242a-c17f-4750-8282-3807a9d4afdf';
  const calls = [];
  const handler = createWorkbenchHandler({
    _stageRelease: async (workspace, session, mode) => {
      calls.push([workspace, session, mode]);
      return {mode: mode ?? 'manual'};
    },
  }, () => assert.fail('Stage release does not enumerate workspace paths'));
  const url = new URL('http://local/api/benchforge/workbench');
  url.search = new URLSearchParams({view: 'stage_release', session_id: id});
  const read = await handler(new Request(url));
  assert.equal(read.status, 200);
  assert.deepEqual(await read.json(), {mode: 'manual'});
  const write = await handler(new Request(url, {method: 'POST', body: '{"mode":"automatic"}'}));
  assert.equal(write.status, 200);
  assert.deepEqual(await write.json(), {mode: 'automatic'});
  const crossSite = await handler(new Request(url, {method: 'POST', headers: {'sec-fetch-site': 'cross-site'}}));
  assert.equal(crossSite.status, 403);
  assert.deepEqual(calls, [[null, id, undefined], [null, id, 'automatic']]);
});
