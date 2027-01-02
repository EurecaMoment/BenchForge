import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductionControl} from './production_control.mjs';

test('a signed run retires only its own remaining workers and preserves presentation', async () => {
  const calls = [];
  const root = {id:'root',session:{header:{}}};
  const agents = new Map([[root.id,root]]);
  const grants = new Map();
  for (const [id,createdAt] of [['older',9],['owned',12],['later',25]]) {
    agents.set(id,{id,status:'running',session:{header:{origin:'subagent',parentSession:'root'}},
      cancel(){calls.push(id);}});
    grants.set(id,{createdAt,parentSessionId:'root'});
  }
  const view = {active:true,state:'completed',run:'run',productionStartedAt:10,releasedAt:20,
    decision:{release_status:'pending'}};
  const manager = createProductionControl({
    ctx:{agents:{get:id=>agents.get(id),list:()=>agents.values()},get:()=>grants},
    projection:{stateOf:()=>({view})}, closures:new Map(), onError:error=>{throw error;},
  });
  manager.arm(root);
  assert.deepEqual(calls,[]);
  view.decision.release_status='released';
  manager.arm(root);
  manager.arm(root);
  assert.deepEqual(calls,['owned']);
  assert.equal(manager.isClosedId('owned'),true);
  assert.equal(manager.isClosed(root),false);
  await manager.dispose();
});

test('close parent, child and grandchild work, then admit a new request in the same conversation', async () => {
  const records = new Map(), agents = new Map(), calls = [];
  const parentage = new Map([['child','parent'],['grandchild','child']]);
  for (const id of ['parent','child','grandchild','other']) {
    const session = {header:{id,parentSession:parentage.get(id)}, view:{
      active:true, state:'needs_evidence', productionStartedAt:10, startedAt:10, stage:'S4',
      run:'expected-run', plan:'expected-plan',
    }};
    agents.set(id,{id,session,cancel(cause,options){calls.push([id,cause.kind,options.keepInbox]);}});
  }
  const manager = createProductionControl({
    ctx:{agents:{get:id=>agents.get(id),list:()=>[...agents.values()]},get:()=>undefined},
    projection:{stateOf:session=>session.view ? {view:session.view} : {}},
    closures:{get:id=>records.get(id),put:async(id,row)=>records.set(id,row)},
    cancelSceneWork:async(root,cutoff)=>{calls.push([root.id,cutoff]);return {canceled_runs:2};},
    now:()=>20, timeoutMs:10000, onError(error){throw error;},
  });
  const root = agents.get('parent'), child = agents.get('child');
  const inFlight = manager.signal(root.id, new AbortController().signal);
  await manager.stop(root,'user_cancelled');
  assert.equal(inFlight.aborted,true);
  assert.equal(manager.isClosed(child),true);
  assert.equal(manager.isClosed(agents.get('other')),false);
  assert.deepEqual(calls,[
    ['parent','user',false],['child','user',false],['grandchild','user',false],['parent',20],
  ]);
  assert.deepEqual(manager.receipt(root.id).receipt,{canceled_runs:2});
  root.session.view.productionStartedAt=21;
  manager.arm(root);
  assert.equal(manager.isClosed(root),false);
  assert.equal(manager.receipt(root.id),undefined);
  assert.equal(manager.signal(root.id,new AbortController().signal).aborted,false);
  await manager.dispose();
});

test('cold parent deadline closes descendants before admission and retries exactly the original cutoff', async t => {
  const records = new Map(), calls = [];
  const child = {id:'child',session:{header:{parentSession:'middle'}},cancel(){calls.push('child');}};
  const agents = {get:id=>id==='child'?child:undefined,list:()=>[child]};
  const owner = {active:true,state:'waiting',stage:'S3',run:'run',plan:'plan',productionStartedAt:10};
  const workspace = {get:id=>({parentSessionId:id==='middle'?'root':undefined,createdAt:11})};
  let disposed = 0, time = 110;
  const query = {observeSession:async id=>({
    header:{id},projections:{values:{benchforgeProduction:owner}},[Symbol.dispose](){disposed++;},
  })};
  const manager = createProductionControl({
    ctx:{agents,get:key=>key==='sessionQuery'?query:workspace},projection:{},
    closures:{get:id=>records.get(id),put:async(id,row)=>records.set(id,row)},
    cancelSceneWork:async(root,cutoff)=>{
      calls.push([root.id,cutoff]);
      time++;
      return {task_code_pending_cancel:time===111?1:0};
    },
    now:()=>time, timeoutMs:100,retryDelays:[0,0],onError:error=>assert.fail(error),
  });
  t.after(()=>manager.dispose());
  const inFlight=manager.signal('child',new AbortController().signal);
  await manager.ensure('child');
  assert.equal(inFlight.aborted,true);
  assert.equal(manager.isClosed(child),true);
  assert.equal(manager.signal('middle',new AbortController().signal).aborted,true);
  assert.equal(disposed,1);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(manager.receipt('child').cleanup,'settled');
  assert.deepEqual(calls,['child',['root',110],['root',110]]);
});

test('persistent pending cancellation remains unconfirmed after bounded retries', async t => {
  const agent={id:'root',session:{header:{}},cancel(){}};
  const state={view:{active:true,state:'running',productionStartedAt:1}};
  const closures=new Map(),cutoffs=[];
  const manager=createProductionControl({
    ctx:{agents:{get:()=>agent,list:()=>[agent]},get:()=>undefined},
    projection:{stateOf:()=>state},
    closures:{get:id=>closures.get(id),put:async(id,row)=>closures.set(id,row)},
    cancelSceneWork:async(root,cutoff)=>{cutoffs.push(cutoff);return {task_code_pending_cancel:2};},
    now:()=>50,timeoutMs:100,retryDelays:[0,0],onError:error=>assert.fail(error),
  });
  t.after(()=>manager.dispose());
  await manager.stop(agent,'user_cancelled');
  manager.arm(agent);
  assert.deepEqual(cutoffs,[50,50]);
  assert.equal(manager.receipt('root').cleanup,'unconfirmed');
  assert.equal(manager.receipt('root').receipt.task_code_pending_cancel,2);
});

test('receipt gains extend idle time through reload but never extend the hard deadline', async t => {
  let clock = 125;
  const view = {active:true, state:'needs_evidence', productionStartedAt:10,
    productionProgress:{at:100,counts:[1,0,0,0,0]}};
  const agent = {id:'root',session:{header:{}},cancel(){}};
  const closures = new Map();
  const manager = createProductionControl({
    ctx:{agents:{get:()=>agent,list:()=>[agent]},get:()=>undefined},
    projection:{stateOf:()=>({view})},
    closures:{get:id=>closures.get(id),put:async(id,row)=>closures.set(id,row)},
    cancelSceneWork:async()=>({}), now:()=>clock, timeoutMs:250, idleTimeoutMs:100,
    onError:error=>assert.fail(error),
  });
  t.after(()=>manager.dispose());
  manager.arm(agent);
  assert.equal(manager.isClosed(agent),false);
  clock = 200;
  manager.arm(agent);
  assert.equal(manager.isClosed(agent),true);
  view.productionStartedAt = 210;
  view.productionProgress = {at:450,counts:[4,3,1,0,0]};
  clock = 460;
  manager.arm(agent);
  assert.equal(manager.isClosed(agent),true);
  assert.equal(manager.receipt(agent.id).startedAt,210);
});
