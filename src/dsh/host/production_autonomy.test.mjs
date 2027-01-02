
import assert from 'node:assert/strict';
import test from 'node:test';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {autonomousSessions, autonomousToolDecision, dispatchIsPaused, isQuestionTool} from './production_autonomy.mjs';
import {deferRecoveryQuestion} from '../production/lifecycle.mjs';

test('unpublished policy and old roots retain their generation, including later children', async t => {
  const folder = await mkdtemp(path.join(os.tmpdir(),'bf-policy-'));
  t.after(() => rm(folder,{recursive:true,force:true}));
  const manifest = path.join(folder,'activation.json');
  const get = id => ({
    old:{sessionId:'old',createdAt:99}, fresh:{sessionId:'fresh',createdAt:100},
    oldChild:{sessionId:'oldChild',createdAt:101,parentSessionId:'old'},
    newChild:{sessionId:'newChild',createdAt:101,parentSessionId:'fresh'},
  })[id];
  const enabled = autonomousSessions({manifest,version:'current',workspaceRecord:get});
  assert.equal(enabled('fresh'),false);
  await writeFile(manifest,JSON.stringify({followups:[{version:'current',cutoff_ms:100}]}));
  assert.deepEqual(['old','fresh','oldChild','newChild','other'].map(enabled),
    [false,true,false,true,false]);
});

test('a native approval or either danger mode produces a denial before execution', async () => {
  const call = {agent:{id:'fresh',session:{}}};
  const allow = async () => ({kind:'allow'});
  const ask = async () => ({kind:'ask',reason:'permission'});
  assert.equal((await autonomousToolDecision(call,ask,()=>true,()=>({preset:'workspace-write'}))).info.code,
    'BENCHFORGE_ADDITIONAL_ACCESS_DENIED');
  assert.equal((await autonomousToolDecision(call,allow,()=>true,()=>({sandbox:'danger-full-access'}))).info.code,
    'BENCHFORGE_DANGER_ACCESS_DISABLED');
  assert.equal((await autonomousToolDecision(call,allow,()=>true,()=>({preset:'danger-access'}))).kind,'deny');
  assert.equal((await autonomousToolDecision(call,allow,()=>true,()=>({preset:'workspace-write'}))).kind,'allow');
  assert.equal((await autonomousToolDecision(call,ask,()=>false,()=>({preset:'workspace-write'}))).kind,'ask');
});

test('model questions are returned as work guidance even before S1', () => {
  assert.equal(isQuestionTool('tool-ask-user:ask_user_question'),true);
  assert.equal(isQuestionTool('benchforge_pipeline_status'),false);
  const result = deferRecoveryQuestion();
  assert.match(result.content[0].text,/Resolve this question yourself/);
  assert.equal(result.isError,true);
  assert.equal(result.meta.state,'continue_production');
  assert.equal('value' in result,false);
});

test('dispatch pause is read at the admission boundary and survives a host restart', async t => {
  const folder = await mkdtemp(path.join(os.tmpdir(), 'bf-pause-'));
  t.after(() => rm(folder, {recursive: true, force: true}));
  const marker = path.join(folder, 'dispatch.paused');
  assert.equal(dispatchIsPaused(marker), false);
  await writeFile(marker, 'paused');
  assert.equal(dispatchIsPaused(marker), true);
  await rm(marker);
  assert.equal(dispatchIsPaused(marker), false);
});

test('production denies per-call escalation before a native tool can open an approval', async () => {
  let calls = 0;
  const next = async () => { calls++; return {kind:'allow'}; };
  const run = (requested, sandbox='workspace-write', managed=true) => autonomousToolDecision(
    {name:'bash',agent:{id:'worker',session:{}},arguments:{sandbox_permissions:requested}},
    next, () => managed, () => ({sandbox}));
  for (const mode of ['danger-access','danger-full-access']) {
    const result = await run(mode);
    assert.equal(result.kind,'deny');
    assert.equal(result.info.code,'BENCHFORGE_DANGER_ACCESS_DISABLED');
    assert.match(result.reason,/benchforge_scene_evidence.*task_id.*revision/);
  }
  assert.equal((await run('workspace-write','read-only')).kind,'deny');
  assert.equal(calls,0);
  assert.equal((await run('workspace-write')).kind,'allow');
  assert.equal((await run(undefined)).kind,'allow');
  assert.equal((await run('danger-full-access','workspace-write',false)).kind,'allow');
  assert.equal(calls,3);
});
