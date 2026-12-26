import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {WorkspaceBindings} from './workspaces.mjs';
import {currentAccessScope, runWithAccessScope} from './context.mjs';

/** Create temporary managed root directories and memory binding tables, providing helper entry points for activating real test sessions. */
async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'bf-access-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const rows = new Map(), table = {entries: () => rows.entries(),/** Read in-memory records or mock services by test key. */ get: key => rows.get(key), /** Save copies of test records to simulate persistent writes and prevent reference sharing. */ put: async (key, value) => rows.set(key, structuredClone(value))};
  const options = {table, hostId: 'host', ownerId: 'owner', workspaceRoot: path.join(root, 'workspaces'), resourceRoot: path.join(root, 'resources')};
  const store = new WorkspaceBindings(options);
  await store.initialize();
  /** Reserve and activate independent test workspace with optional parent session binding. */
  const create = async (id, parent) => {
    const binding = await store.reserve(id, parent);
    const session = {header: {id, cwd: binding.rootPath, ...(parent ? {parentSession: parent} : {})}};
    await store.activate(session.header);
    return {binding, session};
  };
  return {root, store, options, create};
}

test('concurrent allocation, restart and multi-turn scope keep one stable independent root', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: concurrent allocation, restart and multi-turn scope keep one stable independent root. */ async t => {
  const {store, options} = await fixture(t);
  const [first, duplicate] = await Promise.all([store.reserve('a'), store.reserve('a')]);
  assert.equal(first.workspaceId, duplicate.workspaceId);
  const b = await store.reserve('b');
  assert.notEqual(first.rootPath, b.rootPath);
  const resumed = new WorkspaceBindings(options);
  await resumed.initialize();
  assert.deepEqual(await resumed.reserve('a'), first);
  const session = {header: {id: 'a', cwd: first.rootPath}};
  await resumed.activate(session.header);
  assert.equal(resumed.scope(session).workspace_id, first.workspaceId);
  assert.equal(resumed.scope(session).policy_epoch, 1);
  assert.throws(() => resumed.get('old-shared'), {code: 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED'});
  await assert.rejects(resumed.activate({id: 'b', cwd: first.rootPath}), {code: 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED'});
});

test('child receives immutable explicit inputs, never parent or sibling roots', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: child receives immutable explicit inputs, never parent or sibling roots. */ async t => {
  const {store, create} = await fixture(t), parent = await create('parent'), other = await create('other');
  const source = path.join(parent.binding.rootPath, 'tasks', 'plan.json');
  await fs.writeFile(source, '{"value":1}');
  const child = await store.reserve('child', 'parent');
  assert.equal(path.dirname(child.rootPath), path.dirname(parent.binding.rootPath));
  const snapshot = await store.snapshotInput('child', 'parent', source);
  const sourceDirectory = path.join(parent.binding.rootPath, 'tasks', 'source');
  await fs.mkdir(path.join(sourceDirectory, 'nested'), {recursive: true});
  await fs.writeFile(path.join(sourceDirectory, 'main.js'), 'import "./nested/part.js"');
  await fs.writeFile(path.join(sourceDirectory, 'nested', 'part.js'), 'export const value = 1');
  const directorySnapshot = await store.snapshotInput('child', 'parent', sourceDirectory);
  assert.equal(await fs.readFile(path.join(directorySnapshot, 'nested', 'part.js'), 'utf8'), 'export const value = 1');
  await fs.writeFile(source, '{"value":2}');
  assert.equal(await fs.readFile(snapshot, 'utf8'), '{"value":1}');
  await assert.rejects(store.snapshotInput('child', 'other', source));
  const privateFile = path.join(other.binding.rootPath, 'tasks', 'private.json');
  await fs.writeFile(privateFile, '{}');
  await assert.rejects(store.snapshotInput('child', 'parent', privateFile));
  await store.activate({id: 'child', cwd: child.rootPath, parentSession: 'parent'});
  assert.equal(await store.snapshotInput('child', 'parent', source), snapshot);
  const newFile = path.join(parent.binding.rootPath, 'tasks', 'new.json');
  await fs.writeFile(newFile, '{}');
  await assert.rejects(store.snapshotInput('child', 'parent', newFile));
  const revised = await store.snapshotInput('child','parent',source,{append:true});
  assert.notEqual(revised,snapshot);
  assert.equal(await fs.readFile(revised,'utf8'),'{"value":2}');
  assert.equal(await fs.readFile(snapshot,'utf8'),'{"value":1}');
  assert.equal(store.get('child').grants.find(row=>row.path===revised).revision,2);
});

test('preparation handoff is bounded to drafts and never replaces parent edits', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: preparation handoff is bounded to drafts and never replaces parent edits. */ async t => {
  const {store, create} = await fixture(t), parent = await create('parent'), child = await create('child', 'parent');
  const output = path.join(child.binding.rootPath, 'tasks', 'module-group', 'work');
  const target = path.join(parent.binding.rootPath, 'tasks', 'module-group', 'work');
  await Promise.all([fs.mkdir(output, {recursive: true}), fs.mkdir(target, {recursive: true})]);
  await fs.writeFile(path.join(output, 'draft.py'), 'print(1)');
  const nested = path.join(output, 'modules');
  await fs.mkdir(nested);
  await fs.writeFile(path.join(nested, 'scene.js'), 'export default 1');
  await fs.writeFile(path.join(nested, 'preview.png'), Buffer.from([1, 2, 3, 4]));
  await fs.writeFile(path.join(output, 'scene.gltf'), '{"asset":{"version":"2.0"}}');
  await fs.writeFile(path.join(output, 'scene.bin'), Buffer.from([5, 6, 7, 8]));
  const [result, retry] = await Promise.all([
    store.exportPreparation('child', 'parent', target),
    store.exportPreparation('child', 'parent', target),
  ]);
  assert.deepEqual(result, retry);
  assert.equal(result.accepted, false);
  assert.equal(await fs.readFile(path.join(target, 'draft.py'), 'utf8'), 'print(1)');
  assert.equal(await fs.readFile(path.join(target, 'modules', 'scene.js'), 'utf8'), 'export default 1');
  assert.deepEqual(await fs.readFile(path.join(target, 'modules', 'preview.png')), Buffer.from([1, 2, 3, 4]));
  assert.equal(await fs.readFile(path.join(target, 'scene.gltf'), 'utf8'), '{"asset":{"version":"2.0"}}');
  assert.deepEqual(await fs.readFile(path.join(target, 'scene.bin')), Buffer.from([5, 6, 7, 8]));
  await store.exportPreparation('child', 'parent', target);
  await fs.mkdir(path.join(output, 'extra'));
  await fs.writeFile(path.join(output, 'extra', 'part.js'), 'export default 2');
  await fs.symlink(parent.binding.rootPath, path.join(target, 'extra'), 'junction');
  const firstRevision = await store.exportPreparation('child', 'parent', target);
  assert.equal(firstRevision.revision, 2);
  await assert.rejects(fs.stat(path.join(parent.binding.rootPath, 'part.js')), {code: 'ENOENT'});
  await fs.unlink(path.join(target, 'extra'));
  await fs.writeFile(path.join(target, 'draft.py'), 'parent edit');
  await fs.writeFile(path.join(output, 'draft.py'), 'worker revision');
  const version = await store.exportPreparation('child', 'parent', target);
  assert.equal(version.revision, 3);
  assert.equal(await fs.readFile(path.join(version.directory,'draft.py'),'utf8'), 'worker revision');
  assert.equal(await fs.readFile(path.join(target,'draft.py'),'utf8'), 'parent edit');
  await assert.rejects(store.exportPreparation('child', 'parent', path.join(parent.binding.rootPath, 'outputs')), /draft/);
});

test('async scopes remain isolated across parallel tools and are absent afterwards', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: async scopes remain isolated across parallel tools and are absent afterwards. */ async () => {
  assert.equal(currentAccessScope(), undefined);
  const results = await Promise.all(['a', 'b'].map(session_id => runWithAccessScope({session_id}, async () => {
    await new Promise(resolve => setTimeout(resolve, 5));
    assert.ok(Object.isFrozen(currentAccessScope()));
    return currentAccessScope().session_id;
  })));
  assert.deepEqual(results, ['a', 'b']);
  assert.equal(currentAccessScope(), undefined);
});

test('separately instantiated plugin modules share the same Host call context', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: separately instantiated plugin modules share the same Host call context. */ async () => {
  const duplicate = await import('./context.mjs?independent-plugin-copy');
  await runWithAccessScope({session_id: 'shared-host'}, async () => {
    assert.equal(duplicate.currentAccessScope().session_id, 'shared-host');
    await duplicate.runWithAccessScope({session_id: 'nested'}, async () => {
      assert.equal(currentAccessScope().session_id, 'nested');
    });
    assert.equal(currentAccessScope().session_id, 'shared-host');
  });
  assert.equal(duplicate.currentAccessScope(), undefined);
});

test('approved legacy migration copies drafts and grants evidence without changing source history', /** Verify specific boundaries of managed workspaces, trusted access, and session ownership in this use case, completing setup, invocation, and result assertions. Use case: approved legacy migration copies drafts and grants evidence without changing source history. */ async t => {
  const {store, root} = await fixture(t), legacy = path.join(root, 'legacy');
  await fs.mkdir(path.join(legacy, 'tasks'), {recursive: true});
  await fs.mkdir(path.join(legacy, 'operations', 'one'), {recursive: true});
  await fs.writeFile(path.join(legacy, 'tasks', 'draft.py'), 'print(1)');
  await fs.writeFile(path.join(legacy, 'operations', 'one', 'image.png'), 'media');
  const header = Object.freeze({id: 'old-session', cwd: legacy});
  await store.reserve('new-session');
  const result = await store.migrateFiles('new-session', header, {cursor: 12}, [
    {relativePath: 'tasks/draft.py', kind: 'draft'},
    {relativePath: 'operations/one/image.png', kind: 'artifact'},
  ]);
  assert.equal(result.productionAuthorityTransferred, false);
  assert.equal(result.migrationFrom.sessionId, 'old-session');
  assert.equal(header.cwd, legacy);
  assert.equal(await fs.readFile(path.join(result.rootPath, 'tasks', 'draft.py'), 'utf8'), 'print(1)');
  assert.equal(result.grants.length, 1);
  await fs.writeFile(path.join(result.rootPath, 'tasks', 'draft.py'), 'new draft');
  assert.equal(await fs.readFile(path.join(legacy, 'tasks', 'draft.py'), 'utf8'), 'print(1)');
  await store.reserve('invalid');
  await assert.rejects(store.migrateFiles('invalid', header, {}, [{relativePath: '../secret', kind: 'artifact'}]));
});

test('streaming grants accept public media bigger than the old buffer limit', async t=>{
  const {store,create}=await fixture(t),parent=await create('parent');
  await store.reserve('child','parent');
  const source=path.join(parent.binding.rootPath,'tasks','video.mp4');
  const size=17*1024*1024;
  const handle=await fs.open(source,'wx');
  try {await handle.truncate(size);await handle.write(Buffer.from('end'),0,3,size-3);} finally {await handle.close();}
  const snapshot=await store.snapshotInput('child','parent',source);
  assert.equal((await fs.stat(snapshot)).size,size);
  const frozen=await fs.open(snapshot,'r');
  try {const final=Buffer.alloc(3);await frozen.read(final,0,3,size-3);assert.equal(final.toString(),'end');} finally {await frozen.close();}
});


test('equivalent plan operations advance only the authorized scene within its original family', async t=>{
  const {store,create}=await fixture(t);
  const parent=await create('parent'), child=await create('child','parent');
  const writePlan=async(name,makeValue)=>{
    const plan=path.join(parent.binding.rootPath,'operations',name,'plan.json');
    await fs.mkdir(path.dirname(plan),{recursive:true});
    await fs.writeFile(plan,JSON.stringify(makeValue(plan)));
    await store.snapshotInput('child','parent',plan,{append:true});
    return plan;
  };
  const family=await writePlan('first',plan=>({stage_review_key:plan}));
  const revised=await writePlan('second',()=>({stage_review_key:family,
    review_revision:{kind:'execution_repair',review_reused:true,changed_fields:[],base_plan:family}}));
  const changed=await writePlan('third',()=>({stage_review_key:family,
    review_revision:{kind:'user_edit',review_reused:true,changed_fields:['assessment.scenes'],base_plan:revised}}));
  assert.equal(await store.assignScene('child','parent',family,'design'),true);
  assert.equal(await store.assignScene('child','parent',revised,'design'),true);
  assert.deepEqual(store.scope(child.session).scene_assignment,{
    parent_session_id:'parent',plan_path:revised,design_id:'design',workspace_id:parent.binding.workspaceId,
    plan_family:family,revision:2,prior_plan_paths:[family],
  });
  await assert.rejects(store.assignScene('child','parent',changed,'design'),/equivalent revision/);
  await assert.rejects(store.assignScene('child','parent',revised,'other'),/different scene/);
});

test('explicit handoff retains valid files, reports unavailable dependencies and honors cancellation', async t => {
  const {store, create} = await fixture(t);
  const parent = await create('parent'), child = await create('child', 'parent');
  const relative = path.join('tasks', 'deliverable');
  const source = path.join(child.binding.rootPath, relative);
  const target = path.join(parent.binding.rootPath, relative);
  await Promise.all([fs.mkdir(source), fs.mkdir(target)]);
  await fs.writeFile(path.join(source, 'manifest.json'), JSON.stringify({
    handoff_files: ['texture.ktx2', 'missing.mdl', 'unsupported.exe'],
  }));
  await fs.writeFile(path.join(source, 'texture.ktx2'), 'texture');
  await fs.writeFile(path.join(source, 'unsupported.exe'), 'skip');
  await fs.writeFile(path.join(source, 'extra.md'), 'outside manifest');
  const signal = AbortSignal.abort(new Error('cancel handoff'));
  await assert.rejects(store.exportPreparation('child', 'parent', target, source, signal), /cancel handoff/);
  assert.deepEqual(await fs.readdir(target), []);

  const result = await store.exportPreparation('child', 'parent', target, source);
  assert.equal(result.partial, true);
  assert.equal(result.accepted, false);
  assert.deepEqual(result.omitted, [
    {file: 'missing.mdl', reason: 'missing or redirected file'},
    {file: 'unsupported.exe', reason: 'unsupported file type'},
  ]);
  assert.deepEqual(await fs.readdir(target), ['manifest.json', 'texture.ktx2']);
});


test('concurrent scene assignment preserves one owner through plan-family reload',async t=>{
  const {store,create,options}=await fixture(t);
  const parent=await create('parent');
  await create('first','parent');
  await create('second','parent');
  const plan=path.join(parent.binding.rootPath,'operations','scene','plan.json');
  await fs.mkdir(path.dirname(plan),{recursive:true});
  await fs.writeFile(plan,JSON.stringify({stage_review_key:plan}));
  for (const child of ['first','second']) await store.snapshotInput(child,'parent',plan,{append:true});
  const results=await Promise.allSettled(['first','second'].map(child=>store.assignScene(child,'parent',plan,'room')));
  assert.equal(results.filter(row=>row.status==='fulfilled').length,1);
  const rejected=results.find(row=>row.status==='rejected').reason;
  assert.equal(rejected.code,'BENCHFORGE_SCENE_OWNER_EXISTS');
  const restored=new WorkspaceBindings(options);
  await restored.initialize();
  assert.equal(restored.sceneOwner('parent',plan,'room').sessionId,rejected.ownerSessionId);
  assert.equal(await restored.assignScene(rejected.ownerSessionId,'parent',plan,'room'),false);
});

test('worker scene selection uses exact frozen plan inputs and preserves a live selection', async t => {
  const {store, create} = await fixture(t);
  const parent = await create('parent');
  const child = await store.reserve('child', 'parent');
  await create('other');
  const plan = path.join(parent.binding.rootPath, 'tasks', 'plan.json');
  await fs.writeFile(plan, JSON.stringify({
    inputs: {scene_sources: [{task_id: 'sf_selected.scene0', revision: 2}]},
    assessment: {scenes: {selected_scenes: [{id: 'sf_selected.scene0', revision: 2}]}},
  }));
  await assert.rejects(store.inheritSceneSelection('child', 'parent', plan), /snapshot/);
  await store.snapshotInput('child', 'parent', plan);
  await fs.writeFile(plan, JSON.stringify({inputs: {scene_sources: [{task_id: 'sf_changed.scene0', revision: 8}]}}));
  await store.inheritSceneSelection('child', 'parent', plan);
  const file = path.join(child.rootPath, 'scene-library', 'selections', 'child.json');
  const selected = JSON.parse(await fs.readFile(file, 'utf8'));
  assert.deepEqual(selected.selected, [{id: 'sf_selected.scene0', revision: 2}]);
  assert.equal(selected.session_id, 'child');
  assert.equal(selected.schema, 'benchforge.scene-selection/v1');
  await fs.writeFile(file, JSON.stringify({...selected, version: 2, selected: []}));
  await store.inheritSceneSelection('child', 'parent', plan);
  assert.deepEqual(JSON.parse(await fs.readFile(file, 'utf8')).selected, []);
  await assert.rejects(store.inheritSceneSelection('child', 'other', plan), /snapshot/);
});
