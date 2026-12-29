import test from 'node:test';
import assert from 'node:assert/strict';
import {receiptMessage} from '../context/production_focus.mjs';
import {compactToolSchema} from '../tools/invocation/tool_schemas.mjs';
import {recoveryCorrection} from './recovery_input.mjs';

function task(id, operation, binding, step) {
  return {task_id:id, step, target_step:step, operation, scope:{items:['item-a']},
    completion:{binding, tool:'benchforge_pipeline_run', step}};
}
const control = task('c', 'supply_counterfactuals', 'question_quality_controls', 'draft');
const revise = task('q', 'revise_question_evidence','replay_deficient_step','draft');
const replay = task('r', 'replay_questions','replay_deficient_step','other');
const collect = task('s', 'collect_evidence', 'evidence_by_step', 'acquire');
const choice = task('a', 'repair_questions','question_evidence_by_step','choice');
choice.completion.automatic_bindings = {replay_deficient_step:{step:'choice', question_evidence:'auto:choice'}};
const tasks = [control, revise, collect, replay, choice];
const view = {active:true, workspace:'/work', plan:'/work/plan.json', run:'/work/run',
  decision:{state_rev:13,recovery_work:{revision:2,tasks}}};
const check = (bindings, args = {}) => recoveryCorrection({plan:'plan.json', run:'run', bindings, ...args}, view);
const handle = id => ({task_id:id, state_rev:13});
const pair = {changed:{item_id:'item-b'}, invariant:{path:'trial.json'}};

test('recovery input matches runner envelopes and leaves decisions with the runner', () => {
  const recovery = {...handle('c'),value:{'item-a':pair}};
  assert.equal(check({recovery}),undefined);
  assert.match(check({recovery,question_quality_controls:{}}),/alone/);
  for (const value of [undefined,'pair.json',pair,{draft:pair},{}]) {
    assert.match(check({recovery:{...handle('c'),value}}),/changed,invariant.*item-a/);
  }
  assert.match(check({question_quality_controls:{draft:{'item-a':pair}}}),/directly by item ID/);
  assert.equal(check({question_quality_controls:{'item-a':pair}}),undefined);
  assert.equal(check({question_quality_controls:'controls.json'}),undefined);
  assert.equal(check({recovery:{...handle('c'),state_rev:12}}),undefined);
  assert.equal(check({recovery:handle('c')},{run:'elsewhere'}),undefined);
  assert.equal(check({recovery:handle('c')},{plan:'other.json'}),undefined);
  assert.equal(check({inputs:{recovery}}),undefined);
});

test('batch correction distinguishes explicit payloads, automatic replay and competing targets', () => {
  const ledger = {...handle('q'),value:'ledger.jsonl'};
  assert.equal(check({recovery:[ledger,handle('a'),handle('r')]}),undefined);
  assert.match(check({recovery:[ledger,ledger]}),/distinct targets/);
  assert.match(check({recovery:[ledger,{...handle('s'),value:['new.jsonl']}]}),/one binding/);
  assert.match(check({recovery:handle('q')}),/JSONL path/);
  assert.match(check({recovery:{...handle('s'),value:'x.jsonl'}}),/array/);
  assert.equal(check({recovery:{...handle('s'),value:['one.jsonl','two.jsonl']}}),undefined);
  assert.equal(check({recovery:{...handle('a'),value:'chosen.jsonl'}}),undefined);
  assert.match(check({recovery:{...handle('r'),value:'ledger.jsonl'}}),/omit value/);
});

test('compact schemas and checkpoint receipts preserve value shapes for old and new conversations', () => {
  const schema = {name:'benchforge_pipeline_run', parameters:{properties:{bindings:{type:'object',additionalProperties:true}}}};
  assert.match(compactToolSchema(schema).parameters.properties.bindings.description,/recovery.*changed,invariant/);
  assert.equal(schema.parameters.properties.bindings.description,undefined);
  const projection = receiptMessage(view, msg=>msg).content[0].text;
  assert.match(projection,/value_shape.*item_id:.*changed,invariant/);
  assert.match(projection,/item-a/);
  assert.match(projection,/array of new JSONL/);
  assert.match(projection,/automatic.*omit value/);
  assert.match(projection,/recovery.*alone/);
});
