import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {createTemplateReview, recoverDeliveryReview, readReviewHandoff} from './template_review.mjs';
import {runWithAccessScope} from '../../access/context.mjs';

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-independent-review-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const evidence = path.join(root, 'evidence.jsonl');
  await fs.writeFile(evidence, '{}');
  const image = path.join(root, 'public.png');
  await fs.writeFile(image, 'frozen public image');
  const data = {};
  const candidateKey = 'revision';
  const design = {title: 'Review fixture'};
  for (const stage of ['blind', 'contract', 'holdout']) {
    const output = path.join(root, 'synthesis', 'assessment-template-' + candidateKey + '-' + stage);
    const child = path.join(root, 'child-' + stage);
    await fs.mkdir(output, {recursive: true});
    await fs.mkdir(child, {recursive: true});
    const itemIds = stage === 'holdout' ? ['control', 'changed', 'invariant'] : ['boundary'];
    const items = itemIds.map(item_id => ({item_id, question: 'Read the public evidence.',
      options: [], attachments: [{label: 'View', file: image}]}));
    const frozenItems = path.join(child, 'items.json');
    const frozenImage = path.join(child, 'public.png');
    await fs.writeFile(frozenItems, JSON.stringify(items));
    await fs.copyFile(image, frozenImage);
    const review = {verdict: 'pass', findings: [],
      answers: itemIds.map(item_id => ({item_id, answer: {value: true}, evidence: 'View: visible target.'}))};
    await fs.writeFile(path.join(child, 'review.json'), JSON.stringify(review));
    await fs.copyFile(path.join(child, 'review.json'), path.join(output, 'review.json'));
    const task = {childId: 'reviewer-' + stage, childOutputDirectory: child,
      handoff: {directory: output, files: [path.join(output, 'review.json')]},
      inputSnapshots: [
        {source: path.join(output, 'items.json'), path: frozenItems},
        {source: image, path: frozenImage},
      ]};
    if (stage === 'contract') {
      const file = path.join(child, 'design.json');
      await fs.writeFile(file, JSON.stringify(design));
      task.inputSnapshots.push({source: path.join(output, 'design.json'), path: file});
    }
    data[stage] = {task, review};
  }
  const preparation = () => ({read: async ({batchKey}) => ({
    tasks: [data[batchKey.split('-').at(-1)].task], state: 'completed',
  })});
  const calls = [];
  const verify = async (action, workspace, request) => {
    calls.push({action, workspace, request});
    return {state: 'approved'};
  };
  const review = createTemplateReview(preparation, verify);
  const invoke = (args, sessionId = 'parent') => runWithAccessScope({session_id: sessionId, root_path: root},
    () => review({candidate_key: candidateKey, evidence, ...args},
      {agent: {id: 'parent', session: {header: {id: 'parent', cwd: path.join(root, 'stale-cwd')}}}}));
  return {root, image, data, calls, invoke, run: () => invoke({action: 'admit'})};
}

test('pending candidate review receipts omit absent optional values', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-pending-candidate-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const image = path.join(root, 'public.png');
  await fs.writeFile(image, 'frozen public image');
  const preparation = () => ({
    read: async () => ({state: 'accepted', tasks: [{}]}),
    start: async () => ({state: 'accepted', tasks: [{}]}),
  });
  const review = createTemplateReview(preparation, async () => ({}));
  const invoke = args => runWithAccessScope({session_id: 'parent', root_path: root},
    () => review({candidate_key: 'pending', round: 'blind', ...args},
      {agent: {id: 'parent', session: {header: {id: 'parent'}}}}));
  const start = await invoke({action: 'start', public_items: [
    {item_id: 'sample', question: 'Read the public evidence.', options: [], attachments: [{label: 'View', file: image}]},
  ]});
  const status = await invoke({action: 'status'});
  for (const result of [start, status]) {
    assert.deepEqual(result, {state: 'accepted', ready: false});
    assert.deepEqual(JSON.parse(JSON.stringify(result)), result);
  }
});

test('candidate admission uses three native review identities and frozen public packets', async t => {
  const f = await fixture(t);
  assert.equal((await f.run()).state, 'approved');
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.calls[0].request.reviewers, ['reviewer-blind', 'reviewer-contract', 'reviewer-holdout']);
});

test('candidate admission reuses a valid versioned native review export', async t => {
  const f = await fixture(t);
  const task = f.data.holdout.task;
  const original = task.handoff.directory;
  const directory = path.join(original, '.handoff-versions', '2-revised');
  const published = path.join(directory, 'review.json');
  await fs.mkdir(directory, {recursive: true});
  await fs.copyFile(path.join(task.childOutputDirectory, 'review.json'), published);
  task.handoff = {directory, files: [published]};
  task.nativeActivity = {idleConfirmed: true};
  assert.equal((await f.run()).state, 'approved');
  assert.deepEqual(f.calls[0].request.reviewers, ['reviewer-blind', 'reviewer-contract', 'reviewer-holdout']);
});

test('missing candidate handoff retries the exact frozen case with a fresh child', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-candidate-retry-'));
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const image = path.join(root, 'public.png');
  await fs.writeFile(image, 'frozen public evidence');
  const items = [{item_id:'sample',question:'Read the public evidence.',options:[],
    attachments:[{label:'View',file:image}]}];
  const directory = path.join(root,'synthesis','assessment-template-retry-blind');
  const child = path.join(root,'child');
  await fs.mkdir(directory,{recursive:true});
  await fs.mkdir(child,{recursive:true});
  const snapshot = path.join(child,'items.json');
  const imageSnapshot = path.join(child,'public.png');
  await fs.writeFile(snapshot,JSON.stringify(items));
  await fs.copyFile(image,imageSnapshot);
  const old = {state:'completed',tasks:[{childId:'reviewer-old',childOutputDirectory:child,
    nativeActivity:{idleConfirmed:true},inputSnapshots:[
      {source:path.join(directory,'items.json'),path:snapshot},{source:image,path:imageSnapshot}]}]};
  const calls=[];
  const preparation=()=>({
    read:async ({batchKey})=>batchKey.endsWith('-retry-1') ? {state:'not_started',tasks:[]} : old,
    start:async args=>{calls.push(args);return {state:'accepted',tasks:[{childId:'reviewer-fresh'}]};},
  });
  const review=createTemplateReview(preparation,async()=>({}));
  const invoke=args=>runWithAccessScope({session_id:'parent',root_path:root},
    ()=>review({candidate_key:'retry',round:'blind',...args},
      {agent:{id:'parent',session:{header:{id:'parent'}}}}));
  const unchanged=await invoke({action:'start',public_items:items});
  assert.equal(unchanged.child_id,'reviewer-fresh');
  assert.equal(calls[0].batchKey,'assessment-template-retry-blind-retry-1');
  await assert.rejects(()=>invoke({action:'start',public_items:[{...items[0],question:'Changed prompt.'}]}),
    /preserve the frozen public item list/);
  assert.equal(calls.length,1);
});

test('candidate admission rejects a reused native reviewer', async t => {
  const f = await fixture(t);
  f.data.holdout.task.childId = f.data.blind.task.childId;
  await assert.rejects(f.run, /fresh native child session/);
  assert.equal(f.calls.length, 0);
});

test('unanswerable public evidence finding prevents candidate admission', async t => {
  const f = await fixture(t);
  const review = {verdict: 'revise', answers: f.data.blind.review.answers, findings: [{
    item_id: 'boundary', criterion: 'evidence', evidence: 'View: target is fully occluded.',
    impact: 'Two answers remain possible.', fix: 'Provide the required observation.',
    recheck: 'Blind-answer the repaired packet.',
  }]};
  await fs.writeFile(path.join(f.data.blind.task.childOutputDirectory, 'review.json'), JSON.stringify(review));
  await fs.writeFile(path.join(f.data.blind.task.handoff.directory, 'review.json'), JSON.stringify(review));
  await assert.rejects(f.run, /independent rounds must pass/);
  assert.equal(f.calls.length, 0);
});

test('changed public bytes invalidate the completed blind review', async t => {
  const f = await fixture(t);
  await fs.writeFile(f.image, 'changed public evidence');
  await assert.rejects(f.run, /Public evidence changed/);
  assert.equal(f.calls.length, 0);
});

test('numeric preview forwards the production tolerance for omission checks', async t => {
  const f = await fixture(t);
  const tolerance = {absolute: 0.02, relative: 0.01};
  const design = path.join(f.root, 'numeric-design.json');
  await fs.writeFile(design, JSON.stringify({title: 'Numeric fixture'}));
  await f.invoke({action: 'preview', design, tolerance});
  assert.equal(f.calls[0].action, 'preview');
  assert.deepEqual(f.calls[0].request.tolerance, tolerance);
});


test('template review rejects a different workspace session', async t => {
  const f = await fixture(t);
  await assert.rejects(f.invoke({action: 'admit'}, 'other-parent'), /current parent conversation/);
  assert.equal(f.calls.length, 0);
});


test('delivery review starts new independent packets when a child produces no handoff', async () => {
  const states = new Map([['packet', {state:'review_missing', child_id:'old'}]]);
  const submit = async key => states.get(key) || {state:'not_started'};
  const launched = [];
  const start = async key => {
    launched.push(key);
    return {state:'running', child_id:key};
  };
  assert.deepEqual(await recoverDeliveryReview(['packet'], submit, start, 'packet'), {state:'running', child_id:'packet-retry-1'});
  states.set('packet-retry-1', {state:'reviewed'});
  assert.equal((await recoverDeliveryReview(['packet'], submit, start, 'packet')).state, 'reviewed');
  states.set('packet-retry-1', {state:'review_missing'});
  states.set('packet-retry-2', {state:'review_missing'});
  assert.equal((await recoverDeliveryReview(['packet'], submit, start, 'packet')).state, 'review_missing');
  assert.deepEqual(launched, ['packet-retry-1']);
});


test('delivery review reclaims the current versioned native handoff without changing history', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-versioned-review-'));
  t.after(() => fs.rm(root,{recursive:true,force:true}));
  const batch = path.join(root, 'synthesis/item-quality-packet');
  const version = path.join(batch, '.handoff-versions/2-abc');
  const child = path.join(root,'child');
  await Promise.all([fs.mkdir(version,{recursive:true}),fs.mkdir(child,{recursive:true})]);
  const review = {status:'answerable',answer:{value:12},evidence:`Read ${child}/depth.png`,findings:[]};
  const original = JSON.stringify(review);
  const current = path.join(version,'review.json');
  await fs.writeFile(path.join(child,'review.json'),original);
  await fs.writeFile(current,original.replaceAll(child,version));
  const task = {childOutputDirectory:child, nativeActivity:{idleConfirmed:true},
    handoff:{directory:version,files:[current]}};
  assert.deepEqual(await readReviewHandoff(root,batch,task),review);
  assert.equal(await readReviewHandoff(root,batch,{...task,nativeActivity:{idleConfirmed:false}}),null);
  await fs.writeFile(current,'{}');
  await assert.rejects(() => readReviewHandoff(root,batch,task),/changed after its Host handoff/);
  await assert.rejects(() => readReviewHandoff(root,batch,{...task,handoff:{directory:child,files:[path.join(child,'review.json')]}}),/different batch/);
});
