import test from 'node:test';
import assert from 'node:assert/strict';
import {receiptMessage} from '../context/production_focus.mjs';
import {compactToolSchema} from '../tools/invocation/tool_schemas.mjs';
import {recoveryCorrection, recoveryInput, sourceReplays} from './recovery_input.mjs';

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

test('source replacement remains actionable before item IDs exist', () => {
  const draft = task('custom', 'revise_execution_plan', 'question_evidence_by_step', 'draft');
  draft.completion.source_replacement = {tool:'benchforge_pipeline_run', binding:'replay_deficient_step',
    step:'acquire', requires:['evidence']};
  assert.deepEqual(recoveryInput(draft).alternatives, [{step:'acquire', requires:['evidence'], items:[]}]);
  draft.completion.source_replacement.requires = ['other'];
  assert.deepEqual(sourceReplays(draft.completion), []);
});

test('paused reserve requires one corrected full ledger and keeps other recoveries incremental', () => {
  const paused = structuredClone(view);
  paused.decision.recovery_work.tasks.find(row => row.task_id === 's').completion.submission = 'complete_ledger';
  const args = {plan:'plan.json',run:'run',bindings:{recovery:{...handle('s'),value:'full.jsonl'}}};
  assert.equal(recoveryCorrection(args, paused), undefined);
  assert.match(check(args.bindings), /array/);
  args.bindings.recovery.value = ['more.jsonl'];
  assert.match(recoveryCorrection(args, paused), /complete corrected/);
  assert.equal(check(args.bindings), undefined);
});

test('recovery input matches runner envelopes and leaves decisions with the runner', () => {
  const recovery = {...handle('c'),value:{'item-a':pair}};
  assert.equal(check({recovery}),undefined);
  assert.match(check({recovery,question_quality_controls:{}}),/alone/);
  assert.equal(check({recovery:{...handle('c'),value:pair}}),undefined);
  assert.equal(check({recovery:{...handle('a'),value:['chosen.jsonl']}}),undefined);
  assert.match(check({recovery:{...handle('a'),value:['a.jsonl','b.jsonl']}}),/JSONL/);
  for (const value of [undefined,'pair.json',{draft:pair},{}]) {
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
  assert.match(projection,/task_id,revision,view_index/);
  assert.match(projection,/automatic.*omit value/);
  assert.match(projection,/recovery.*alone/);
});

test('direct replay source fields are explicit while alternate supported binding forms remain available', () => {
  const replay = {step:'draft',question_evidence:'revised.jsonl'};
  assert.match(check({replay_deficient_step:{draft:'revised.jsonl'}}),/step,question_evidence.*draft/);
  assert.match(check({replay_deficient_steps:[replay,{package:'draft'}]}),/source step/);
  assert.equal(check({replay_deficient_step:replay}),undefined);
  assert.equal(check({replay_deficient_steps:[replay,{step:'other'}]}),undefined);
  assert.equal(check({replay_deficient_step:{step:'acquire',evidence:'observations.jsonl'}}),undefined);
  assert.equal(check({question_evidence_by_step:{draft:'revised.jsonl'}}),undefined);
});

test('S5 alternatives retain slot constraints and distinguish direct replay from primary handles', () => {
  const repair = structuredClone(control);
  repair.completion.alternatives = [
    {operation:'revise_question_evidence',step:'draft',requires:['question_evidence']},
    {operation:'replace_collection_evidence',step:'collect',requires:['evidence']},
  ].map(route => ({...route,tool:'benchforge_pipeline_run',binding:'replay_deficient_step',items:['item-a']}));
  const snapshot = {...view, decision:{...view.decision, recovery_work:{tasks:[repair]}}};
  const submit = bindings => recoveryCorrection({plan:view.plan,bindings}, snapshot);
  const question = {step:'draft',question_evidence:'questions.jsonl'};
  const observation = {step:'collect',evidence:'new.jsonl'};
  assert.equal(submit({replay_deficient_step:question}),undefined);
  assert.equal(submit({replay_deficient_step:{...observation,question_evidence:'questions.jsonl'}}),undefined);
  assert.equal(submit({recovery:{...handle('c'),value:{'item-a':pair}}}),undefined);
  assert.match(submit({replay_deficient_step:{...question,step:'collect'}}),/collect with evidence/);
  assert.match(submit({replay_deficient_step:{...observation,step:'draft'}}),/draft with question_evidence/);
  assert.match(submit({replay_deficient_steps:[observation,{step:'draft'}]}),/question_evidence/);
  assert.match(submit({recovery:{...handle('c'),value:observation}}),/directly.*replay_deficient_step/);
  const prompt = receiptMessage(snapshot, msg=>msg, 3).content[0].text;
  assert.match(prompt,/alternatives.*draft.*question_evidence.*collect.*evidence/);
  assert.match(prompt,/replaces_evidence_row_id.*measurement slot.*independent review/);
});

test('reject control self references through either envelope and preserve native variants', () => {
  const same = {changed:{item_id:'item-b'},invariant:{item_id:'item-b'}};
  assert.match(check({question_quality_controls:{'item-a':same}}),/distinct/);
  const recovery = {...handle('c'),value:{'item-a':{...pair,changed:{item_id:'item-a'}}}};
  assert.match(check({recovery}),/distinct/);
  assert.equal(check({question_quality_controls:{'item-a':{changed:{path:'a'}, invariant:{path:'b'}}}}),undefined);
});

test('receipt context carries only the current run quality report for matching work', () => {
  const source = {...control,id:'job',sources:{item_quality:'/work/run/steps/draft/item_quality.json'}};
  const snapshot = {...view,decision:{...view.decision,recovery_tasks:[source],recovery_work:{tasks:[{...control,id:'job'}]}}};
  const render = () => receiptMessage(snapshot, msg=>msg).content[0].text;
  assert.match(render(),/reports_relative_to_run.*steps.*draft.*item_quality.json/);
  source.sources.item_quality = '/work/another/steps/draft/item_quality.json';
  assert.doesNotMatch(render(),/item_quality.json/);
});

test('native variants are judged by their evidence instead of a copied item label', () => {
  const record = {item_id:'item-a', template_id:'template', provenance:{task_id:'scene',revision:2,path:'capture'},
    parameters:{target:'first'}, question_spec:{parameter_bindings:{target:'first'}}};
  const other = {...record, parameters:{target:'second'}, question_spec:{parameter_bindings:{target:'second'}}};
  const value = {'item-a':{changed:other, invariant:record}};
  assert.equal(check({question_quality_controls:value}), undefined);
  assert.equal(check({recovery:{...handle('c'),value}}), undefined);
  const self = {item_id:'item-a',task_id:'scene',kind:'changed',revision:2};
  assert.match(check({question_quality_controls:{'item-a':{changed:self}}}), /distinct/);
  const sameFile = {'item-a':{changed:'record.json',invariant:{path:'record.json'}}};
  assert.match(check({recovery:{...handle('c'),value:sameFile}}), /distinct/);
  assert.match(receiptMessage(view,msg => msg).content[0].text, /question_spec.parameter_bindings/);
});
