import test from 'node:test';
import assert from 'node:assert/strict';
import {workProgress,ProgressState} from './work_progress.mjs';

function harness() {
  let state = {}, seq = 0;
  return {
    receipt(name,value,args = {},meta) {
      const callId = 'progress-' + seq;
      state = workProgress(state,{seq:++seq,type:'tool/call',data:{name,callId,arguments:JSON.stringify(args)}});
      state = workProgress(state,{seq:++seq,type:'tool/result',data:{meta,message:{toolCallId:callId,
        content:[{type:'text',text:JSON.stringify(value)}]}}});
      ProgressState.parse(state);
      return state;
    },
  };
}

test('middle-only source edits and late batch updates advance bounded progress identities',()=>{
  const h = harness(), source = 'a'.repeat(100000);
  const first = h.receipt('write',{}, {path:'tasks/scene.js',content:source});
  const edited = h.receipt('write',{}, {path:'tasks/scene.js',content:source.slice(0,50000)+'b'+source.slice(50001)});
  assert.ok(edited.progressSeq > first.progressSeq);
  assert.ok(edited.progressKeys.every(key=>key.length < 100));
  const repeated = h.receipt('write',{}, {path:'tasks/scene.js',content:source.slice(0,50000)+'b'+source.slice(50001)});
  assert.equal(repeated.progressSeq,edited.progressSeq);
  const tasks = Array.from({length:1000},(_,index)=>({id:'task-'+index,state:'RUNNING'}));
  const baseline = h.receipt('benchforge_scene_status',{run_id:'sf_many',tasks});
  tasks[550].state = 'SUCCEEDED';
  const completed = h.receipt('benchforge_scene_status',{run_id:'sf_many',tasks});
  assert.ok(completed.progressSeq > baseline.progressSeq);
  const artifacts = Array.from({length:1000},(_,index)=>({file:'frame-'+index,bytes:100,mtime_ns:1}));
  const before = h.receipt('benchforge_scene_evidence',{run_id:'sf_many',artifacts});
  artifacts[550].bytes = 101;
  assert.ok(h.receipt('benchforge_scene_evidence',{run_id:'sf_many',artifacts}).progressSeq > before.progressSeq);
});

test('native checkpoint progress uses validated high-water counters and canonical metadata',()=>{
  const h = harness();
  const receipt = {action:'collect_trajectories',request_id:'route-a',state:'RUNNING',samples_completed:1,episodes_completed:0};
  const first = h.receipt('benchforge_isaac_sim',receipt);
  const sampled = h.receipt('benchforge_isaac_sim',{...receipt,samples_completed:2});
  assert.ok(sampled.progressSeq > first.progressSeq);
  assert.equal(h.receipt('benchforge_isaac_sim',receipt).progressSeq,sampled.progressSeq);
  const registered = h.receipt('benchforge_isaac_sim',{}, {},
    {benchforgeReceipt:{...receipt,samples_completed:2,episodes_completed:1}});
  assert.ok(registered.progressSeq > sampled.progressSeq);
  assert.deepEqual(registered.progressTrajectories['trajectory:route-a'],{samples:2,episodes:1});
  for (const invalid of [{samples_completed:-1},{samples_completed:65},{episodes_completed:33},{request_id:123}]) {
    const rejected = h.receipt('benchforge_isaac_sim',{...receipt,...invalid});
    assert.equal(rejected.progressTrajectories['trajectory:route-a'].samples,2);
    assert.equal(rejected.progressSeq,registered.progressSeq);
  }
  assert.deepEqual(h.receipt('benchforge_isaac_sim',{...receipt,request_id:'constructor'}).progressTrajectories['trajectory:constructor'],
    {samples:1,episodes:0});
});

test('unchanged failed and preflight receipts never count as new work',()=>{
  const h = harness();
  const before = h.receipt('benchforge_capture',{run_id:'sf_a',state:'submitted'});
  for (let index = 0; index < 100; index++)
    assert.equal(h.receipt('benchforge_capture',{run_id:'sf_a',state:'submitted'}).progressSeq,before.progressSeq);
  assert.equal(h.receipt('benchforge_pipeline_run',{run:'r',state:'completed',preflight_only:true}).progressSeq,before.progressSeq);
  assert.equal(h.receipt('benchforge_task_code',{exit_code:1,artifacts:[{file:'bad.js',bytes:1}]}).progressSeq,before.progressSeq);
});

test('historical string and object replacements preserve the live pending call and its progress',()=>{
  for (const surfaceOp of ['replace',{op:'replace',startSeq:1,endSeq:2}]) {
    const pending = workProgress({}, {seq:1,type:'tool/call',
      data:{name:'benchforge_isaac_sim',callId:'native',arguments:'{}'}});
    const result = {seq:2,type:'tool/result',data:{message:{toolCallId:'native',
      content:[{type:'text',text:JSON.stringify({job:{job_id:'job-a',state:'SUCCEEDED'}})}]}}};
    assert.equal(workProgress(pending,{...result,surfaceOp}),pending);
    const completed = workProgress(pending,result);
    assert.ok(completed.receiptProgressSeq);
    assert.equal(completed.progressCalls.native,undefined);
  }
});

test('distinct native jobs advance progress while old receipts remain deduplicated beyond the recent window',()=>{
  const h = harness();
  const receipt = job_id => ({job:{job_id,request_id:'request-'+job_id,state:'SUCCEEDED'}});
  const first = h.receipt('benchforge_isaac_sim',receipt('first'));
  const second = h.receipt('benchforge_isaac_sim',receipt('second'));
  assert.ok(second.progressSeq > first.progressSeq);
  assert.ok(second.receiptProgressSeq > first.receiptProgressSeq);
  let latest = second;
  for (let index=0;index<110;index++)
    latest=h.receipt('benchforge_isaac_sim',receipt('other-'+index));
  const repeated=h.receipt('benchforge_isaac_sim',receipt('first'));
  assert.equal(repeated.progressSeq,latest.progressSeq);
  assert.equal(repeated.receiptProgressSeq,latest.receiptProgressSeq);
  const old=h.receipt('benchforge_scene_status',{run_id:'sf_old',state:'RUNNING'});
  for(let index=0;index<110;index++)
    latest=h.receipt('benchforge_scene_status',{run_id:'sf_other_'+index,state:'RUNNING'});
  assert.equal(h.receipt('benchforge_scene_status',{run_id:'sf_old',state:'RUNNING'}).progressSeq,latest.progressSeq);
  assert.ok(old.receiptProgressSeq);
});

test('shell command text alone cannot establish production or repair progress',()=>{
  const h=harness();
  for (const command of ['python3 -c "print(1)"','node -e "console.log(1)"','mkdir -p empty-draft']) {
    const state=h.receipt('bash',{stdout:'1',exit_code:0},{command});
    assert.equal(state.progressSeq,undefined);
    assert.equal(state.receiptProgressSeq,undefined);
  }
  const printed=h.receipt('benchforge_task_code',{stdout:'1',exit_code:0},{code:'print(1)'});
  assert.equal(printed.progressSeq,undefined);
  const artifact=h.receipt('benchforge_task_code',
    {exit_code:0,artifacts:[{file:'scene.js',bytes:21,mtime_ns:1}]},{code:'save_scene()'});
  assert.ok(artifact.progressSeq);
  assert.ok(h.receipt('write',{}, {path:'tasks/scene.js',content:'export default 1'}).progressSeq);
});
