import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {createTemplateReview} from './template_review.mjs';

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
    const task = {childId: 'reviewer-' + stage, childOutputDirectory: child,
      handoff: {files: [path.join(output, 'review.json')]},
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
  return {root, image, data, calls, run: () => createTemplateReview(preparation, verify)(
    {action: 'admit', candidate_key: candidateKey, evidence},
    {agent: {id: 'parent', session: {header: {id: 'parent', cwd: root}}}})};
}

test('candidate admission uses three native review identities and frozen public packets', async t => {
  const f = await fixture(t);
  assert.equal((await f.run()).state, 'approved');
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.calls[0].request.reviewers, ['reviewer-blind', 'reviewer-contract', 'reviewer-holdout']);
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
  await assert.rejects(f.run, /independent rounds must pass/);
  assert.equal(f.calls.length, 0);
});

test('changed public bytes invalidate the completed blind review', async t => {
  const f = await fixture(t);
  await fs.writeFile(f.image, 'changed public evidence');
  await assert.rejects(f.run, /Public evidence changed/);
  assert.equal(f.calls.length, 0);
});
