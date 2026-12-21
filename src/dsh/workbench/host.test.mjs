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
  const handler = createWorkbenchHandler({
    productionConfig: '/service.json',
    _executePython: async (_python, args) => {
      commands.push(args);
      return {stdout: JSON.stringify({selected: [], allow_new_scenes: false, version: 0, sources: []})};
    },
  }, () => [{id: 'parent', path: parent}, {id: 'child', path: child}]);
  const url = new URL('http://local/api/benchforge/workbench');
  url.searchParams.set('view', 'scene_selection');
  url.searchParams.set('session_id', 'session-parent');
  url.searchParams.set('workspace_path', parent);

  const response = await handler(new Request(url));
  assert.equal(response.status, 200);
  assert.deepEqual((await response.json()).sources, []);
  assert.ok(commands[0].includes(parent));
  assert.ok(!commands[0].includes(child));
});


test('complete pipeline scene membership includes scenes beyond the initial display page', async()=>{
  const {pipelineSceneIds} = await import('./projections/run_queries.mjs');
  const scenes = Array.from({length:21},(_row,index)=>({run_id:'sf_'+index}));
  assert.deepEqual(pipelineSceneIds({steps:{accepted:{result:{scenes}}}}),scenes.map(row=>row.run_id));
});
