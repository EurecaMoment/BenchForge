import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import {WorkspaceBindings} from './workspaces.mjs';
import {createPreparationHandler} from '../tools/benchmark/preparation.mjs';
import {createSynthesisSessions} from '../workbench/sessions/synthesis.mjs';
import {readCollectionDispatch} from '../workbench/sessions/collection_dispatch.mjs';

async function harness(t, {maxConcurrent=2,activationTarget=2}={}) {
  const cache=path.resolve('.pytest_cache');
  await fs.mkdir(cache,{recursive:true});
  const temporary=await fs.mkdtemp(path.join(cache,'collection-dispatch-'));
  t.after(()=>fs.rm(temporary,{recursive:true,force:true}));
  const records=new Map();
  const access=new WorkspaceBindings({hostId:'host',ownerId:'owner',
    workspaceRoot:path.join(temporary,'workspaces'),resourceRoot:path.join(temporary,'resources'),
    table:{entries:()=>records.entries(),get:id=>records.get(id),
      put:async(id,row)=>records.set(id,structuredClone(row))}});
  await access.initialize();
  const root=(await access.reserve('parent')).rootPath;
  const parent={id:'parent',session:{header:{id:'parent',cwd:root}},options:{provider:'p',model:'m'},
    status:'running',whenIdle:()=>new Promise(()=>{})};
  await access.activate(parent.session.header);
  const plan=path.join(root,'tasks','plan.json');
  const run=path.join(root,'tasks','pipeline_run');
  const report=path.join(run,'steps','collection','collection.json');
  await fs.mkdir(path.dirname(report),{recursive:true});
  await fs.writeFile(path.join(root,'tasks','request.json'),JSON.stringify({context:{session_id:'parent'}}));
  await fs.writeFile(plan,JSON.stringify({production_contract:'benchforge.production-stages/v1',
    template_contracts:['C01-T01','C04-T01','C26-T01'].map(id=>({id,replay_contract:{schema:'fixed'}}))}));
  const evidence=path.join(root,'tasks','rows.jsonl');
  await fs.writeFile(evidence,'');
  const source={task_id:'sf_native.scene0',revision:3};
  await fs.writeFile(report,JSON.stringify({schema:'benchforge.collection-stage/v1',stage:'S3',
    state:'needs_evidence',shortfall:{'C01-T01':1,'C04-T01':2,'C26-T01':3},
    per_template:{'C01-T01':4},scene_sources:[source],evidence,
    issues:[{template_id:'C26-T01',record:7,check:'question_and_answer',issue:'duplicate'}]}));
  const state=path.join(run,'state.json');
  await fs.writeFile(state,JSON.stringify({source_plan:plan,run_path:run,context:{session_ids:['parent']},
    steps:{collection:{result:{schema:'benchforge.collection-stage/v1',collection_path:report}}}}));
  const agents=new Map([['parent',parent]]), starts=[];
  let activating=0,maximumActivating=0;
  let releaseActivations;
  const activationBatch=new Promise(resolve=>{releaseActivations=resolve;});
  const services={agents,benchforgeAccess:access,
    llm:{resolveModelInfo:async()=>({reasoning:{efforts:[{id:'low'}]}})},
    subagents:{startActivation:async spec=>{
      starts.push(spec);activating++;maximumActivating=Math.max(maximumActivating,activating);
      if (starts.length>=activationTarget) releaseActivations();
      await activationBatch;
      activating--;
      const header={id:spec.childId,cwd:spec.cwd,parentSession:'parent',origin:'subagent'};
      await access.activate(header);
      agents.set(spec.childId,{id:spec.childId,session:{header},status:'running',
        whenIdle:()=>new Promise(()=>{})});
      return {childId:spec.childId,messageId:'start-'+starts.length};
    }}};
  const factory=()=>createSynthesisSessions({ctx:{get:name=>services[name]},workspacePath:root,batchSize:Math.min(3,maxConcurrent),maxConcurrent});
  return {root,parent,access,agents,starts,factory,plan,run,report,state,source,
    maxActivating:()=>maximumActivating};
}

test('S3 deficits enter the existing native preparation queue concurrently and resume the same child identities',async t=>{
  const h=await harness(t);
  const handle=createPreparationHandler(()=>h.factory());
  const args={action:'deficits',plan_path:h.plan,run:h.run};
  const first=await handle(args,{agent:h.parent});
  assert.deepEqual(first.deficits.map(row=>[row.template_id,row.missing]),
    [['C01-T01',1],['C04-T01',2],['C26-T01',3]]);
  assert.equal(h.starts.length,2);
  assert.equal(h.maxActivating(),2);
  assert.equal(first.tasks.filter(row=>row.state==='pending').length,1);
  for (const spec of h.starts) {
    const selected=JSON.parse(await fs.readFile(path.join(spec.cwd,'scene-library','selections',spec.childId+'.json'),'utf8'));
    assert.deepEqual(selected.selected,[{id:h.source.task_id,revision:h.source.revision}]);
    assert.ok(spec.prompt[0].text.includes('action=screen'));
    assert.ok(spec.prompt[0].text.includes('only template'));
  }
  const byReceipt = createPreparationHandler(()=>h.factory(), session => session === h.parent.session ? h.plan : undefined);
  await assert.rejects(handle({action:'deficits',run:h.run},{agent:h.parent}),/copy plan_path/);
  await assert.rejects(byReceipt({...args,plan_path:''},{agent:h.parent}),/copy plan_path/);
  const restarted=await byReceipt({action:'deficits',run:h.run},{agent:h.parent});
  assert.equal(restarted.batchKey,first.batchKey);
  assert.deepEqual(restarted.tasks.map(row=>row.childId),first.tasks.map(row=>row.childId));
  assert.equal(h.starts.length,2);
  const rewritten = JSON.parse(await fs.readFile(h.report));
  rewritten.evidence_version = [510, 301];
  rewritten.issues[0].record = 9;
  await fs.writeFile(h.report, JSON.stringify(rewritten));
  const unchanged=await handle(args,{agent:h.parent});
  assert.equal(unchanged.batchKey,first.batchKey);
  assert.equal(h.starts.length,2);
  const updated=await handle({...args,batch_key:'new-report-round'},{agent:h.parent});
  assert.deepEqual(updated.tasks.map(row=>row.childId),first.tasks.map(row=>row.childId));
  assert.equal(h.starts.length,2);
  const done=first.tasks.find(row=>row.state==='accepted');
  const agent=h.agents.get(done.childId);
  agent.status='idle';agent.whenIdle=()=>Promise.resolve();
  await fs.writeFile(path.join(done.childOutputDirectory,'manifest.json'),
    JSON.stringify({status:'ready',handoff_files:['rows.jsonl']}));
  await fs.writeFile(path.join(done.childOutputDirectory,'rows.jsonl'),'{"template_id":"C01-T01"}\n');
  const refill=await h.factory().refill(h.parent.id,undefined,new Set([done.childId]));
  assert.equal(h.starts.length,3);
  assert.equal(refill.handoffs.length,1);
  const status=await h.factory().read({parentId:h.parent.id,batchKey:first.batchKey,onlyChild:done.childId});
  assert.equal(status.tasks.find(row=>row.childId===done.childId).handoff.collection_shard.template_id,done.key);
  const recovered=await h.factory().refill(h.parent.id);
  assert.equal(h.starts.length,3);
  assert.equal(recovered.handoffs[0].childId,done.childId);
});

test('S3 deficit reads require the original plan and parent scope, and empty deficits create no workers',async t=>{
  const h=await harness(t);
  const state=JSON.parse(await fs.readFile(h.state,'utf8'));
  await fs.writeFile(h.state,JSON.stringify({...state,source_plan:path.join(h.root,'tasks','other.json')}));
  await assert.rejects(readCollectionDispatch(h.root,h.parent,{planPath:h.plan,run:h.run}),/do not match/);
  await fs.writeFile(h.state,JSON.stringify(state));
  await assert.rejects(readCollectionDispatch(h.root,
    {...h.parent,id:'other',session:{header:{id:'other',cwd:h.root}}},
    {planPath:h.plan,run:h.run}),/not associated/);
  await fs.writeFile(h.report,JSON.stringify({schema:'benchforge.collection-stage/v1',shortfall:{},issues:[]}));
  const complete=await h.factory().deficits({parentId:h.parent.id,planPath:h.plan,run:h.run});
  assert.equal(complete.state,'completed');
  assert.equal(h.starts.length,0);
});

test('collection selection only accepts the same child granted report and exact parent plan',async t=>{
  const h=await harness(t);
  const child=(await h.access.reserve('child',h.parent.id));
  await h.access.snapshotInput('child',h.parent.id,h.plan);
  await assert.rejects(h.access.inheritSceneSelection('child',h.parent.id,h.plan,
    {sourceSnapshot:h.report}),/granted report snapshot/);
  const invalid=path.join(h.root,'tasks','invalid-report.json');
  await fs.writeFile(invalid,JSON.stringify({schema:'benchforge.collection-shard-handoff/v1',
    plan:'other-plan',scene_sources:[h.source]}));
  const snapshot=await h.access.snapshotInput('child',h.parent.id,invalid);
  await assert.rejects(h.access.inheritSceneSelection('child',h.parent.id,h.plan,
    {sourceSnapshot:snapshot}),/another plan/);
  await assert.rejects(h.access.inheritSceneSelection('child','different-parent',h.plan),/managed workspace|snapshot/);
});

test('all frozen collection shards contribute deficits while completed shards stay reusable',async t=>{
  const h=await harness(t);
  const plan=JSON.parse(await fs.readFile(h.plan,'utf8'));
  plan.steps=[{id:'scenes',uses:'scene.acceptance'}];
  const resultSteps={scenes:{state:'completed',result:{
    schema:'benchforge.scene-stage/v1',state:'completed',scenes:[]}}};
  for (const [index,template,count,accepted] of [
    [1,'C04-T01',2,1],[2,'C04-T01',3,1],[3,'C26-T01',4,4],[4,'C01-T01',4,0]]) {
    const id='collection_'+index;
    plan.steps.push({id,uses:'collection.validate',question_group_count:count,
      question_group_ids:['group_'+index],arguments:{evidence_template:template}});
    plan.steps.push({id:'questions_'+index,uses:'templates.produce',
      arguments:{evidence:'$'+id+'.evidence',selections:[{template_ids:[template],count}]}});
    if (index===4) continue;
    const report=path.join(h.root,'tasks',id+'.json');
    await fs.writeFile(report,JSON.stringify({schema:'benchforge.collection-stage/v1',
      shortfall:count>accepted?{[template]:count-accepted}:{},per_template:{[template]:accepted},
      evidence:path.join(h.root,'tasks','rows.jsonl'),question_authoring_required:true,scene_sources:[h.source]}));
    resultSteps[id]={result:{schema:'benchforge.collection-stage/v1',collection_path:report}};
  }
  await fs.writeFile(h.plan,JSON.stringify(plan));
  await fs.writeFile(h.state,JSON.stringify({source_plan:h.plan,run_path:h.run,steps:resultSteps}));
  const dispatch=await readCollectionDispatch(h.root,h.parent,{planPath:h.plan,run:h.run});
  assert.equal(dispatch.reports.length,4);
  assert.deepEqual(dispatch.deficits.map(row=>[row.template_id,row.missing,row.accepted]),
    [['C01-T01',4,0],['C04-T01',3,2]]);
  assert.deepEqual(dispatch.deficits[1].shards.map(row=>row.question_group_ids),[['group_1'],['group_2']]);
  assert.equal(dispatch.report.question_authoring_required,true);
});

test('a failed S4 answer replay cannot reopen a completed S3 collection', async t => {
  const h = await harness(t);
  const plan = JSON.parse(await fs.readFile(h.plan));
  plan.steps = [
    {id:'collection', uses:'collection.validate', arguments:{evidence_template:'C01-T01'}, question_group_count:10},
    {id:'questions', uses:'templates.produce', arguments:{evidence:'$collection.evidence'}},
  ];
  const state = JSON.parse(await fs.readFile(h.state));
  const schema = 'benchforge.collection-stage/v1';
  state.steps.collection = {state:'completed', result:{schema, stage:'S3', state:'completed', per_template:{'C01-T01':10}}};
  state.steps.questions = {state:'needs_input', result:{schema, stage:'S4', shortfall:{'C01-T01':10},
    issues:[{template_id:'C01-T01', check:'oracle_replay', issue:'Answer differs from fixed replay'}]}};
  await fs.writeFile(h.plan, JSON.stringify(plan));
  await fs.writeFile(h.state, JSON.stringify(state));
  const dispatch = await readCollectionDispatch(h.root, h.parent, {planPath:h.plan,run:h.run,automatic:true});
  assert.deepEqual(dispatch.reports.map(report => report.step), ['collection']);
  assert.deepEqual(dispatch.deficits, []);
});

test('S3 preflight dispatch works before formal S3 and retains completed shard receipts',async t=>{
  const h=await harness(t);
  const template='C04-T01';
  const evidence=path.join(h.root,'tasks','rows.jsonl');
  const plan=JSON.parse(await fs.readFile(h.plan,'utf8'));
  plan.steps=[1,2].map(index=>({id:'collection_'+index,uses:'collection.validate',
    arguments:{evidence_template:template},question_group_ids:['group_'+index],question_group_count:2}));
  await fs.writeFile(h.plan,JSON.stringify(plan));
  const state={source_plan:h.plan,run_path:h.run,steps:{}};
  await fs.writeFile(h.state,JSON.stringify(state));
  const preflightPath=path.join(h.run,'s3-preflight.json');
  await fs.writeFile(preflightPath,JSON.stringify({
    schema:'benchforge.s3-preflight-dispatch/v1',source_plan:h.plan,run_path:h.run,scene_sources:[h.source],
    report:{shortfall:{[template]:2},per_template:{[template]:2},evidence},
    shards:{
      collection_1:{shortfall:{[template]:2},evidence},
      collection_2:{shortfall:{},per_template:{[template]:2},evidence},
    },
  }));
  let dispatch=await readCollectionDispatch(h.root,h.parent,{planPath:h.plan,run:h.run});
  assert.equal(dispatch.reportPath,preflightPath);
  assert.deepEqual(dispatch.report.scene_sources,[h.source]);
  assert.deepEqual(dispatch.deficits.map(row=>[row.template_id,row.missing,row.accepted]),[[template,2,2]]);
  assert.deepEqual(dispatch.deficits[0].shards.map(row=>row.missing),[2,0]);
  assert.equal(dispatch.deficits[0].candidate_work[1].target_new_candidates, 0);
  await fs.writeFile(h.report,JSON.stringify({schema:'benchforge.collection-stage/v1',
    state:'completed',per_template:{[template]:2},evidence}));
  state.steps.collection_1={state:'completed',result:{schema:'benchforge.collection-stage/v1',collection_path:h.report}};
  await fs.writeFile(h.state,JSON.stringify(state));
  // A completed formal shard is authoritative even if the preflight ledger omitted it.
  dispatch=await readCollectionDispatch(h.root,h.parent,{planPath:h.plan,run:h.run});
  assert.deepEqual(dispatch.deficits,[]);
});

test('automatic refill adds new deficits and replaces only the changed idle template',async t=>{
  const h=await harness(t,{maxConcurrent:4});
  const plan=JSON.parse(await fs.readFile(h.plan,'utf8'));
  plan.collection_dispatch='template-deficits/v1';
  await fs.writeFile(h.plan,JSON.stringify(plan));
  const report=JSON.parse(await fs.readFile(h.report,'utf8'));
  report.shortfall={'C01-T01':1,'C04-T01':2};
  report.issues=[];
  await fs.writeFile(h.report,JSON.stringify(report));
  const refill=()=>h.factory().refill(h.parent.id,undefined,new Set(),undefined,{plan:h.plan,run:h.run});
  await refill();
  assert.equal(h.starts.length,2);
  report.shortfall['C26-T01']=3;
  await fs.writeFile(h.report,JSON.stringify(report));
  await refill();
  assert.equal(h.starts.length,3);
  assert.equal(h.starts[2].label,'S3 C26-T01');
  for (const agent of h.agents.values()) if (agent.id!==h.parent.id) agent.status='idle';
  await refill();
  assert.equal(h.starts.length,3);
  report.shortfall['C04-T01']=1;
  await fs.writeFile(h.report,JSON.stringify(report));
  await refill();
  assert.equal(h.starts.length,4);
  assert.equal(h.starts[3].label,'S3 C04-T01');
});

test('automatic S3 retries require new work, even after restart and a rewritten ledger', async t => {
  const h = await harness(t, {activationTarget: 1});
  const plan = JSON.parse(await fs.readFile(h.plan));
  plan.collection_dispatch = 'template-deficits/v1';
  plan.inputs = {split: 'test'};
  await fs.writeFile(h.plan, JSON.stringify(plan));
  const report = JSON.parse(await fs.readFile(h.report));
  const id = 'C01-T01';
  report.shortfall = {[id]: 2};
  report.issues = [{template_id: id, check: 'source', record: 1, issue: 'bad row 1'}];
  const refill = () => h.factory().refill(h.parent.id, undefined, new Set(), undefined, {plan:h.plan, run:h.run});
  const update = async () => {
    for (const agent of h.agents.values()) if (agent !== h.parent) agent.status = 'idle';
    await fs.writeFile(h.report, JSON.stringify(report));
    await refill();
  };
  await update();
  assert.equal(h.starts.length, 1);
  report.evidence_version = [500, 12];
  report.submitted_evidence = path.join(h.root, 'tasks', 'replacement.jsonl');
  await fs.writeFile(report.submitted_evidence, '');
  report.issues[0].record++;
  report.issues[0].issue = 'same check at row 2';
  await update();
  assert.equal(h.starts.length, 1);
  report.instance_coverage = {[id]: {missing_layouts: 2}};
  await update();
  report.instance_coverage[id].missing_layouts = 1;
  await update();
  assert.equal(h.starts.length, 3);
  report.scene_sources[0].revision++;
  await update();
  assert.equal(h.starts.length, 4);
});

test('collection reads the dataset split from the plan despite an obsolete S2 label', async t => {
  const h = await harness(t);
  const plan = JSON.parse(await fs.readFile(h.plan));
  const state = JSON.parse(await fs.readFile(h.state));
  plan.inputs = {split:'test'};
  state.steps.scene = {state:'completed', result:{schema:'benchforge.scene-stage/v1', state:'completed',
    scenes:[{...h.source, state:'accepted', authority:'production-service-task-record', split:'dev'}]}};
  await fs.writeFile(h.plan, JSON.stringify(plan));
  await fs.writeFile(h.state, JSON.stringify(state));
  const dispatch = await readCollectionDispatch(h.root, h.parent, {planPath:h.plan, run:h.run});
  assert.equal(dispatch.report.split, 'test');
  assert.ok(dispatch.report.scene_sources.some(row => row.task_id === h.source.task_id));
  assert.ok(dispatch.report.scene_sources.every(row => !('split' in row)));
});

test('a simultaneous automatic refill has a single template owner', async t => {
  const h = await harness(t, {activationTarget: 1});
  const plan = JSON.parse(await fs.readFile(h.plan));
  await fs.writeFile(h.plan, JSON.stringify({...plan, collection_dispatch:'template-deficits/v1'}));
  const report = JSON.parse(await fs.readFile(h.report));
  await fs.writeFile(h.report, JSON.stringify({...report, issues:[], shortfall:{'C01-T01':1}}));
  const production = {plan:h.plan, run:h.run};
  const refill = () => h.factory().refill(h.parent.id, undefined, new Set(), undefined, production);
  await Promise.all([refill(), refill()]);
  assert.equal(h.starts.length, 1);
});

test('18 template deficits fill eight slots and keep the remaining ten queued',async t=>{
  const h=await harness(t,{maxConcurrent:8,activationTarget:8});
  const plan=JSON.parse(await fs.readFile(h.plan,'utf8'));
  const templates=Array.from({length:18},(_,index)=>'C'+String(index+1).padStart(2,'0')+'-T01');
  plan.template_contracts=templates.map(id=>({id}));
  plan.collection_dispatch='template-deficits/v1';
  await fs.writeFile(h.plan,JSON.stringify(plan));
  const report=JSON.parse(await fs.readFile(h.report,'utf8'));
  report.shortfall=Object.fromEntries(templates.map(id=>[id,1]));
  report.issues=[];
  await fs.writeFile(h.report,JSON.stringify(report));
  const production={plan:h.plan,run:h.run};
  await h.factory().refill(h.parent.id,undefined,new Set(),undefined,production);
  assert.equal(h.starts.length,8);
  assert.equal(h.maxActivating(),8);
  for (const spec of h.starts.slice(0,3)) h.agents.get(spec.childId).status='idle';
  await h.factory().refill(h.parent.id,undefined,new Set(),undefined,production);
  assert.equal(h.starts.length,11);
  assert.equal(new Set(h.starts.map(spec=>spec.label)).size,11);
});
