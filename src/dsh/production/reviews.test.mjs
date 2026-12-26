import assert from 'node:assert/strict';
import test from 'node:test';
import {setImmediate as nextTick} from 'node:timers/promises';
import {createStageReviewReader} from './reviews.mjs';
import {createReviewPolicy} from './review_policy.mjs';
import {reviewSnapshot} from './review_snapshot.mjs';

test('a refused review connection recovers and a newly paused review still blocks production',async()=>{
  let calls=0;
  const reader=createStageReviewReader({service:async()=>{
    if(++calls===1)throw new TypeError('fetch failed',{cause:Object.assign(new Error(),{code:'ECONNREFUSED'})});
    return {review_id:3,state:'paused',stage:'S2'};
  }});
  const policy=createReviewPolicy({readReview:reader.latest});
  const denial=await policy({name:'benchforge_pipeline_run',agent:{id:'s',session:{header:{cwd:'/workspace'}}}});
  assert.equal(calls,2);
  assert.equal(denial.info.code,'STAGE_REVIEW_PENDING');
});

test('each dispatch sees committed backend state, without caching prior approval',/** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: each dispatch sees committed backend state, without caching prior approval. */ async()=>{
  const requests=[];let state='continued';
  const reader=createStageReviewReader({/** Provide service responses for use case control, covering normal returns, timeouts, and cancellation read boundaries. */ service:async(route,args)=>{
    requests.push({route,args});return {review_id:12,state,deadline:0};
  }});
  assert.equal((await reader.byId('/workspace','session-test',1)).review_id,12);
  state='paused';
  const policy=createReviewPolicy({readReview:reader.latest});
  assert.ok(await policy({name:'benchforge_pipeline_run',agent:{id:'session-test',session:{header:{cwd:'/workspace'}}}}));
  assert.deepEqual(requests.map(value=>value.route),['/stage-review/read','/stage-review/read']);
  assert.deepEqual(requests[0].args,{workspace:'/workspace',session:'session-test',review_id:1});
});

test('one stalled reader can be stopped without delaying an independent conversation',/** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: one stalled reader can be stopped without delaying an independent conversation. */ async()=>{
  const reader=createStageReviewReader({/** Provide service responses for use case control, covering normal returns, timeouts, and cancellation read boundaries. */ service:async(_route,args)=>args.session==='blocked'
    ? new Promise(()=>{}) : {state:'none'}}),controller=new AbortController();
  const reading=reader.latest('/workspace','blocked',0,controller.signal);
  const rejected=assert.rejects(reading,{name:'AbortError'});
  assert.equal(await reader.latest('/workspace','other'),null);
  await nextTick();controller.abort();await rejected;
});

test('unavailable or invalid backend state fails closed but inspection remains available',/** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: unavailable or invalid backend state fails closed but inspection remains available. */ async()=>{
  for(const [service,code] of [[async()=>{throw Error('offline');},'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'],
    [async()=>null,'BENCHFORGE_REVIEW_INVALID_RESPONSE']]){
    const reader=createStageReviewReader({service}),policy=createReviewPolicy({readReview:reader.latest});
    const agent={id:'session-test',session:{header:{cwd:'/workspace'}}};
    const denial=await policy({name:'benchforge_pipeline_run',agent});
    assert.equal(denial.info.code,code);
    assert.equal(await policy({name:'read',agent}),undefined);
    assert.equal(await policy({name:'bash',agent}),undefined);
  }
});

test('the reader never turns an expired deadline into approval and enforces its timeout',/** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: the reader never turns an expired deadline into approval and enforces its timeout. */ async()=>{
  const reader=createStageReviewReader({/** Provide service responses for use case control, covering normal returns, timeouts, and cancellation read boundaries. */ service:async()=>({review_id:1,state:'waiting_user',deadline:0})});
  assert.equal((await reader.latest('/workspace','session',9999999)).state,'waiting_user');
  const blocked=createStageReviewReader({/** Provide service responses for use case control, covering normal returns, timeouts, and cancellation read boundaries. */ service:()=>new Promise(()=>{}),reviewReadTimeoutMs:10});
  const keepAlive=setTimeout(()=>{},1000);
  try{await assert.rejects(blocked.latest('/workspace','session'),{name:'TimeoutError'});}
  finally{clearTimeout(keepAlive);}
});


test('legacy review snapshots omit absent optional revision for lossless JSON',()=>{
  const previous={review_id:50,state:'waiting_user',stage:'S1',artifact:'/workspace/plan.json',deadline:400,revision:9};
  const snapshot=reviewSnapshot({state:'elapsed'},previous);
  assert.equal(Object.hasOwn(snapshot,'revision'),false);
  assert.deepEqual(snapshot,JSON.parse(JSON.stringify(snapshot)));
  assert.equal(reviewSnapshot({state:'elapsed',revision:10},previous).revision,10);
});

test('permanent review failures preserve their category and actionable cause', async () => {
  for (const status of [400, 401, 403, 404, 409, 422]) {
    let requests = 0;
    const reader = createStageReviewReader({service: async () => {
      requests++;
      throw Object.assign(new Error('workspace does not match the owner'), {status});
    }});
    await assert.rejects(reader.latest('/workspace', 'session-test'), error =>
      error.code === 'BENCHFORGE_REVIEW_REQUEST_REJECTED' && error.status === status);
    assert.equal(requests, 1);
    const denied = await createReviewPolicy({readReview: reader.latest})({
      name: 'benchforge_pipeline_run', agent: {id: 'session-test', session: {header: {cwd: '/workspace'}}},
    });
    assert.equal(denied.info.code, 'BENCHFORGE_REVIEW_REQUEST_REJECTED');
    assert.match(denied.reason, /workspace does not match/);
    assert.doesNotMatch(denied.reason, /temporarily unavailable/);
  }
});
