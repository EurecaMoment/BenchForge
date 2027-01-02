import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {readFile, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';
import {setTimeout as delay,setImmediate as nextTick} from 'node:timers/promises';
import {createServer} from 'node:http';
import * as reviewPolicy from '../../src/dsh/production/review_policy.mjs';
import * as accessHost from '../../src/dsh/access/host.mjs';
import * as examples from '../../src/dsh/examples/host.mjs';
import {createWorkbenchHandler} from '../../src/dsh/dist/workbench.mjs';
import {invoke} from '../../src/dsh/host/python_tools.mjs';
import {productionProjection} from '../../src/dsh/production/projection.mjs';
import {waitWithSignal} from '../../src/dsh/runtime/cancellation.mjs';

const require=createRequire(path.join(process.env.BENCHFORGE_SMOKE_DSH_ROOT,'apps/cli/package.json'));
const {LlmAdapter,createUserMessage}=await import(require.resolve('@deepseek-ai/dsh-llm'));
const {defineTool}=await import(require.resolve('@deepseek-ai/dsh-tools'));
const request='Please run a BenchForge dataset production task, completing all five stages.\nexecution_mode=production;quantity_contract=minimum.\nGenerate test data.';

class Adapter extends LlmAdapter {
  calls=0;
  requests=new Map();
  /** Return a reproducible model identity for this lifecycle test. */
  async resolveModel(provider,model){return {provider,id:model,name:model};}
  /** Simulate tool calls and message streams for each model and attempt. */
  async *stream(options){
    this.calls++;
    const attempt=(this.requests.get(options.model)||0)+1;this.requests.set(options.model,attempt);
    if(options.model==='cancel'||options.model.startsWith('review-')&&attempt===1){
      const id='fixture-call',name=options.model==='cancel'?'benchforge_fixture_wait':'benchforge_fixture_reviewed',argumentsJson='{}';
      yield {type:'block-start',index:0,blockType:'tool-call'};
      yield {type:'tool-call-delta',index:0,id,name,argumentsDelta:argumentsJson};
      yield {type:'block-end',index:0,block:{type:'tool-call',id,name,arguments:argumentsJson}};
      yield {type:'finish',reason:{kind:'tool-calls'}};
      return;
    }
    if(options.model==='chat'||options.model.startsWith('review-')){
      yield {type:'block-start',index:0,blockType:'text'};
      yield {type:'text-delta',index:0,text:'Normal reply'};
      yield {type:'block-end',index:0,block:{type:'text',text:'Normal reply'}};
    }else{
      yield {type:'block-start',index:0,blockType:'reasoning'};
      yield {type:'reasoning-delta',index:0,text:'fixture'};
      yield {type:'block-end',index:0,block:{type:'reasoning',text:'fixture'}};
    }
    yield {type:'finish',reason:{kind:'stop'}};
  }
}

export const name='benchforge-lifecycle-smoke';
export const inject=['llm','agents','tools','subprocess','sessionQuery','sessionController','sessionProjections','sessionProjectionCache','benchforgeSessions','workspaceRegistry','sessionPersistence','storageDomain','sandboxPolicy','appReady','appExit'];

/** Register the fixture model, tools, and optional example resources. */
export async function apply(ctx){
  const reviewStates=new Map();
  const server=createServer(async(req,res)=>{
    try {
      let body='';for await(const chunk of req)body+=chunk;
      const {session}=JSON.parse(body);
      const state=await (reviewStates.get(session) || {state:'none'});
      res.setHeader('content-type','application/json');res.end(JSON.stringify(state));
    } catch(error){res.writeHead(500);res.end(JSON.stringify({error:error.message}));}
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const configFile=path.join(process.cwd(),'service.json');
  await writeFile(configFile,JSON.stringify({execution_mode:'exploration',operator_token:'fixture-only',
    service_url:`http://127.0.0.1:${server.address().port}`}));
  ctx.effect(()=>()=>{server.closeAllConnections();server.close();});
  await ctx.plugin(accessHost,{workspaceRoot:path.join(process.cwd(),'workspaces'),
    resourceRoot:path.join(process.cwd(),'resources')});
  if(process.env.BENCHFORGE_SMOKE_EXAMPLES)
    await ctx.plugin(examples,{enabled:true,sourceDirectory:process.env.BENCHFORGE_SMOKE_EXAMPLES});
  await ctx.plugin(reviewPolicy,{productionConfig:configFile});
  const adapter=new Adapter();
  ctx.llm.registerAdapter(['lifecycle-fixture'],adapter);
  const active=new Set(),ready=path.join(process.cwd(),'backend-ready.json');
  const reviewCalls=new Map(),reviewEntered=new Map();
  ctx.tools.register(defineTool({name:'benchforge_fixture_reviewed',description:'Record an authorized fixture dispatch.',parameters:{},
    output:{schema:{type:'object',properties:{},additionalProperties:true},/** The wait tool has no visible output. */ render:()=>[]},
    /** Propagate cancellation to the test operation. */
    execute:(_args,exec)=>{reviewCalls.set(exec.agent.id,(reviewCalls.get(exec.agent.id)||0)+1);return {accepted:true};}}));
  ctx.on('tools/pre-execute',async(exec,next)=>{
    if(exec.name==='benchforge_fixture_reviewed')reviewEntered.get(exec.agent.id)?.resolve();
    return next();
  });
  ctx.tools.register(defineTool({name:'benchforge_fixture_wait',description:'Wait in the isolated fixture backend.',parameters:{},
    output:{schema:{type:'object',properties:{},additionalProperties:true},/** The wait tool has no visible output. */ render:()=>[]},
    /** Run the operation with the original cancellation signal. */
    execute:(_args,exec)=>invoke(ctx.subprocess,process.env.BENCHFORGE_SMOKE_PYTHON||'python3',process.cwd(),'',
      'wait',{},exec.signal,{module:'backend',active,environment:{PYTHONPATH:import.meta.dirname,BENCHFORGE_SMOKE_READY:ready}})}));
  const exit=ctx.appExit;
  ctx.effect(()=>ctx.appReady.onReady(()=>{
    void run(ctx,adapter,active,ready,reviewCalls,reviewEntered,reviewStates).then(()=>exit(0),error=>{console.error(error);exit(1);});
  }));
}

/** Exercise cancellation, review, reload and resource access in an isolated host. */
async function run(ctx,adapter,active,ready,reviewCalls,reviewEntered,reviewStates){
  const handles=[],result={};
  /** Keep each native agent handle for cleanup. */
  const create=async model=>{
    const handle=await ctx.agents.create({sessionId:'session-'+randomUUID(),
      agentOptions:{provider:'lifecycle-fixture',model},meta:{cwd:process.cwd()}});
    handles.push(handle);return handle.agent;
  };
  /** Start a turn with a follow-up user message. */
  const send=(agent,text)=>agent.followup(createUserMessage({source:{kind:'user'},content:[{type:'text',text}]}));
  /** Bound the time spent waiting for an idle agent. */
  const idle=agent=>waitWithSignal(agent.whenIdle(),AbortSignal.timeout(15000));
  /** Read the latest native stop reason. */
  const ending=agent=>agent.session.snapshotEvents().findLast(event=>event.type==='turn/end')?.data.reason;
  try{
    if(process.env.BENCHFORGE_SMOKE_EXAMPLES){
      const example=await ctx.sessionPersistence.stat('session-13742859-5f94-4ca8-ab53-2ffc86ae2e12');
      assert.ok(example);assert.equal(example.header.agentPreset,'benchforge');
      assert.ok(ctx.workspaceRegistry.list().some(workspace=>workspace.path===example.header.cwd));
      const reader=await ctx.sessionPersistence.open(example.header.id,'read');
      try{result.example={events:(await reader.read()).events.length,workspaceRegistered:true};}
      finally{await reader.close();}
      assert.ok(result.example.events>10);
      // A cold sidebar listing must show the title before the user opens the example.
      for(let attempt=0;attempt<100;attempt++){
        const snapshot=ctx.sessionProjectionCache.cachedSnapshot(example.header,['title','sessionListMetadata']);
        if(snapshot?.values.title==='Sample · SpatialForge'){
          assert.equal(snapshot.values.sessionListMetadata.blank,false);
          result.example.sidebarTitle=snapshot.values.title;break;
        }
        await delay(20);
      }
      assert.equal(result.example.sidebarTitle,'Sample · SpatialForge');
      assert.equal(ctx.agents.get(example.header.id),undefined);
      const handler=createWorkbenchHandler({},()=>[{id:'fixture-example',path:example.header.cwd}]);
      /** Check the workbench response before reading the example session. */
      const get=async parameters=>{
        const response=await handler(new Request('http://fixture/api/benchforge/workbench?'+new URLSearchParams({
          session_id:example.header.id,workspace_path:example.header.cwd,...parameters})));
        assert.equal(response.status,200,await response.clone().text());return response;
      };
      const summary=await (await get({view:'summary'})).json();
      assert.deepEqual(Object.keys(summary.example.stages),['S1','S2','S3','S4','S5']);
      const run=await (await get({view:'run',run:'bundled-example'})).json();
      assert.equal(run.stage_artifacts.filter(row=>row.kind==='image').length,24);
      for(const row of run.stage_artifacts.filter(row=>row.url)){
        const response=await handler(new Request('http://fixture'+row.url));
        assert.equal(response.status,200);assert.ok((await response.arrayBuffer()).byteLength>0);
      }
      const dataset=await (await get({view:'dataset',dataset:summary.datasets[0].id})).json();
      assert.equal(dataset.total,25);
      for(const media of dataset.items.flatMap(item=>item.media||[])){
        const response=await handler(new Request('http://fixture/'+media));
        assert.equal(response.status,200,await response.clone().text());
      }
      result.example.workbench={stages:5,images:24,questions:dataset.total};
    }
    const chat=await create('chat');send(chat,'Explain stage review.');await idle(chat);
    assert.equal(ending(chat)?.kind,'completed');result.ordinaryChat='completed';
    if(process.env.BENCHFORGE_SMOKE_SEARCH_CONFIG){
      const page=await ctx.sessionQuery.searchEvents({sessionId:chat.id,query:'Normal reply'});
      assert.ok(page.items.length>0);assert.equal(page.session.id,chat.id);
      const grouped=await ctx.sessionQuery.searchSessions({query:'Normal reply',sessionFilters:[{kind:'id',values:[chat.id]}]});
      assert.equal(grouped.items.length,1);assert.equal(grouped.items[0].header.id,chat.id);
      result.postgresSearch={events:page.items.length,sessions:grouped.items.length};
    }

    const empty=await create('empty'),before=adapter.calls;send(empty,request);await idle(empty);
    assert.equal(ending(empty)?.kind,'error');
    assert.match(ending(empty).error.message,/Tasks and artifacts are retained/);
    assert.equal(adapter.calls-before,5);
    let projected=productionProjection.init(empty.session.header);
    for(const event of empty.session.snapshotEvents())projected=productionProjection.apply(projected,event);
    assert.equal(projected.view.state,'incomplete');
    assert.equal(projected.notices.filter(key=>key.includes(':recovery:')).length,4);
    result.emptyResponse={requests:adapter.calls-before,state:projected.view.state,ending:ending(empty).kind};

    const cancel=await create('cancel');send(cancel,request);
    const deadline=AbortSignal.timeout(10000);let backend;
    while(!backend){
      try{backend=JSON.parse(await readFile(ready,'utf8'));}
      catch(error){if(error.code!=='ENOENT')throw error;await delay(20,undefined,{signal:deadline});}
    }
    const started=performance.now();
    assert.deepEqual(ctx.sessionController.cancel({sessionId:cancel.id}),{accepted:true});
    await idle(cancel);
    assert.deepEqual(ending(cancel),{kind:'aborted',reason:{kind:'user'}});
    assert.equal(cancel.status,'idle');assert.equal(active.size,0);
    assert.throws(()=>process.kill(backend.pid,0),{code:'ESRCH'});
    result.cancel={ending:ending(cancel).kind,status:cancel.status,childExited:true,elapsedMs:Math.round(performance.now()-started)};

    const passed=await create('review-pass');send(passed,'Call the test tool.');await idle(passed);
    assert.equal(reviewCalls.get(passed.id),1);assert.equal(ending(passed)?.kind,'completed');
    {
      const locked=await create('review-lock'),entered=Promise.withResolvers();reviewEntered.set(locked.id,entered);
      const delayed=Promise.withResolvers();reviewStates.set(locked.id,delayed.promise);
      send(locked,'Call the test tool.');await waitWithSignal(entered.promise,AbortSignal.timeout(5000));
      await nextTick();assert.equal(locked.status,'running');assert.equal(ending(locked),undefined);
      assert.equal(reviewCalls.has(locked.id),false);
      delayed.resolve({review_id:1,state:'paused',stage:'S1',deadline:0});await idle(locked);
      assert.equal(reviewCalls.has(locked.id),false);assert.equal(ending(locked)?.kind,'completed');
      const denied=locked.session.snapshotEvents().find(event=>event.type==='tool/result');
      assert.equal(denied?.data.message.isError,true);
      assert.match(JSON.stringify(denied.data),/User paused/);

      const lockedCancel=await create('review-cancel'),reached=Promise.withResolvers();reviewEntered.set(lockedCancel.id,reached);
      reviewStates.set(lockedCancel.id,new Promise(()=>{}));send(lockedCancel,'Call the test tool.');
      await waitWithSignal(reached.promise,AbortSignal.timeout(5000));
      await nextTick();
      const stopAt=performance.now();ctx.sessionController.cancel({sessionId:lockedCancel.id});await idle(lockedCancel);
      assert.deepEqual(ending(lockedCancel),{kind:'aborted',reason:{kind:'user'}});
      assert.equal(reviewCalls.has(lockedCancel.id),false);
      result.reviewStorage={allowed:true,pausedDenied:true,stopWhileBackendStalledMs:Math.round(performance.now()-stopAt)};
    }
    await writeFile('result.json',JSON.stringify(result,null,2));
    console.log('BENCHFORGE_LIFECYCLE_SMOKE',JSON.stringify(result));
  }finally{
    await Promise.all(handles.map(handle=>handle.dispose()));
  }
}
