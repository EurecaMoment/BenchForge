import assert from 'node:assert/strict';
import test from 'node:test';
import {receiptMessage} from '../context/production_focus.mjs';
import {compactReceipt} from '../host/python_tools.mjs';
import {createProductionLifecycle, recoveryInstruction} from './lifecycle.mjs';
import {productionProjection} from './projection.mjs';
import {recoveryCorrection} from './recovery_input.mjs';

// Replay native batch dispatches, persisting exactly the state the host can restore.
function stream() {
  const session = {header:{cwd:'/workspace',agentPreset:'benchforge'}};
  const agent = {id:'parent',status:'running',session};
  let state = productionProjection.init(session.header);
  let seq = 0;
  function emit(type, data) {
    state = productionProjection.apply(state, {type, data, seq:++seq, time:seq});
  }
  function invoke(name, args = {}, receipt) {
    emit('tool/ptc-dispatch', {
      name, arguments:args, subCallId:'call-'+seq,
      content:[{type:'text',text:receipt ? 'Result shortened' : '{}'}],
      meta:receipt && {benchforgeReceipt:compactReceipt(receipt)},
    });
  }
  emit('turn/start',{turn:1});
  emit('user/message',{source:{kind:'user'},content:[{type:'text',text:[
    'Please run a BenchForge dataset production task, using approved scenes.',
    'production_action=new','execution_mode=production;quantity_contract=exact.',
  ].join('\n')}]});
  function restore() {
    state = productionProjection.stateSchema.parse(JSON.parse(JSON.stringify(state)));
    return state.view;
  }
  return {agent, emit, invoke, restore, stateOf:() => state};
}

test('mixed timeline operations prompt during a turn, defer to actual work, and back off across restarts', async t => {
  const session = stream();
  let pending = true;
  const table = new Map();
  const lifecycle = createProductionLifecycle({
    projection:session, agents:{get:() => session.agent}, table:{get:key=>table.get(key),put:(key,value)=>table.set(key,value)},
    hasPendingWait:() => pending, createMessage:message => message,
  });
  t.after(() => lifecycle.dispose());
  const enter = async (messages = []) => {
    const result = await lifecycle.preStep({agent:session.agent}, async () => ({kind:'enter', messages}));
    assert.equal(result.kind, 'enter');
    return result.messages;
  };
  const edit = i => {
    session.invoke(i % 2 ? 'timeline_tasks' : 'timeline_tree',{note:'revision '+i});
    session.invoke('timeline_read');
  };
  for (let i = 0; i < 8; i++) edit(i);
  assert.deepEqual(await enter(), []);
  pending = false;
  const [first] = await enter();
  assert.match(first.content[0].text, /benchforge_pipeline_plan/);
  session.emit('user/message', first);
  session.restore();
  assert.deepEqual(await enter(), []);
  for (let i = 8; i < 12; i++) edit(i);
  const [second] = await enter();
  assert.notEqual(first.source.noticeKey, second.source.noticeKey);
  assert.equal(session.stateOf().recoveryRounds, undefined);
  assert.equal(session.stateOf().receiptProgressSeq, undefined);
  session.invoke('benchforge_pipeline_catalog', {section:'templates'});
  assert.deepEqual(await enter(), []);
  for (let i = 0; i < 30; i++) {
    edit(i);
    if (i % 4 === 3) session.invoke('write', {path:'draft.json',content:JSON.stringify({revision:i})});
    assert.deepEqual(await enter(), []);
  }
  assert.ok(session.stateOf().progressSeq > 0);
});

function repair(id, size) {
  const items = Array.from({length:size}, (_, i) => id+'-item-'+i);
  const slots = items.map((_, i) => id+'-slot-'+i);
  const roles = role => Object.fromEntries(items.map(item => [item, [role]]));
  const alternatives = [
    {operation:'revise_question_evidence', step:id+'-draft', requires:['question_evidence']},
    {operation:'replace_collection_evidence', step:id+'-source', requires:['evidence']},
  ].map(route => ({...route, items, binding:'replay_deficient_step', tool:'benchforge_pipeline_run'}));
  return {
    id, task_id:'handle-'+id, operation:'supply_counterfactuals', step:'package', target_step:id+'-draft',
    scope:{items, write_set:{objective:slots}, recheck_set:{objective:[...slots,'dependent']},
      required_controls:roles('changed'), verified_controls:roles('invariant')},
    repair_stalled:{without_gain:2, repeated:3, reroute_available:true},
    checks:['template_controls'],
    corrections:[{check:'template_controls',item_id:items[0],reason:'Recheck lineage for '+id}],
    completion:{tool:'benchforge_pipeline_run',binding:'question_quality_controls',step:id+'-draft',alternatives},
  };
}

test('large reordered repairs show the same item, slot and roles in both handoffs', () => {
  const task = repair('reordered', 200);
  const {scope} = task;
  const [first] = scope.items;
  const [slot] = scope.write_set.objective;
  scope.item_slots = Object.fromEntries(scope.items.map((item, i) => [item, scope.write_set.objective[i]]).reverse());
  scope.required_controls = Object.fromEntries(Object.entries(scope.required_controls).reverse());
  scope.verified_controls = Object.fromEntries(Object.entries(scope.verified_controls).reverse());
  scope.write_set.objective.reverse();
  const work = {revision:3, tasks:[task]};
  const view = {run:'/workspace/run', decision:{state_rev:5, recovery_work:work}};
  const instruction = recoveryInstruction(work, view, 1);
  assert.ok(instruction.includes('write slots '+slot+','));
  assert.ok(instruction.includes('item to slot '+JSON.stringify({[first]:slot}).slice(0, -1)+','));
  assert.ok(instruction.includes('Outstanding roles: '+first+'=changed,'));
  assert.ok(instruction.includes('Verified: '+first+'=invariant,'));
  const text = receiptMessage(view, message => message, 1).content[0].text;
  const [shown] = JSON.parse(text.slice(text.indexOf('{'), text.indexOf('. Use the latest decision.'))).outstanding;
  assert.equal(shown.item_slots[first], slot);
  assert.ok(shown.write_set.objective.includes(slot));
  assert.deepEqual(shown.required_controls[first], ['changed']);
  assert.deepEqual(shown.verified_controls[first], ['invariant']);
  assert.equal(shown.scope_partial, true);
  assert.equal(scope.items.length, 200);
});

for (const [width, size] of [[1,1],[8,40],[9,200]]) {
  test('shortened receipts keep distinct authorized repairs across reload for '+width+' tasks of '+size, () => {
    const session = stream();
    const tasks = Array.from({length:width}, (_, i) => repair('shard-'+i,size));
    const result = {
      state:'needs_input', stage:'S5', run:'/workspace/run', plan:'/workspace/plan.json',
      repair_actions:[{step:'package',operation:'supply_counterfactuals',examples:tasks[0].corrections}],
      decision:{schema:'benchforge.decision/v2', state_rev:5, next_action:'repair', due_at:null,
        certified:10, authored:10, delivered:0, target:10, quantity_status:'unmet', issues:{},
        recovery_work:{revision:4, progress:[10,10,0], tasks}},
    };
    session.invoke('benchforge_pipeline_run', {plan:result.plan}, result);
    session.invoke('benchforge_pipeline_run', {plan:result.plan}, {...result,decision:{
      ...result.decision,state_rev:4,recovery_work:{revision:3,progress:[10,10,0],tasks:[]}}});
    const view = session.restore();
    const instruction = recoveryInstruction(view.decision.recovery_work, view, 2);
    assert.match(instruction, /without gain/);
    assert.match(instruction, /Verified: shard-0-item-0=invariant/);
    const text = receiptMessage(view, message => message, 99).content[0].text;
    const focus = JSON.parse(text.slice(text.indexOf('{'), text.indexOf('. Use the latest decision.')));
    assert.equal(focus.state_rev, 5);
    assert.equal(focus.task_count, width);
    assert.equal(focus.outstanding.length, Math.min(8,width));
    for (const [index, entry] of focus.outstanding.entries()) {
      const task = tasks[index];
      const item = task.scope.items[0];
      assert.equal(entry.write_set.objective[0], task.scope.write_set.objective[0]);
      assert.ok(!entry.write_set.objective.includes('dependent'));
      assert.deepEqual(entry.required_controls[item], ['changed']);
      assert.deepEqual(entry.verified_controls[item], ['invariant']);
      assert.deepEqual(entry.repair_stalled, task.repair_stalled);
      assert.equal(entry.finding.item_id, item);
      if (size > 1) assert.equal(entry.scope_partial, true);
      else assert.ok(entry.recheck_set.objective.includes('dependent'));
      assert.equal(entry.alternatives.length, 2);
      for (const alternative of entry.alternatives) {
        const replay = {step:alternative.step,[alternative.requires[0]]:'new.jsonl'};
        assert.equal(recoveryCorrection({plan:view.plan, run:view.run,
          bindings:{replay_deficient_step:replay}}, view), undefined);
      }
    }
  });
}
