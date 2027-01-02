import fs from 'node:fs/promises';
import path from 'node:path';
import Schema from '@deepseek-ai/schemastery';
import {runWithAccessScope} from '../access/context.mjs';
import {createSynthesisSessions} from '../workbench/sessions/synthesis.mjs';
import {reviewWork} from '../tools/benchmark/delivery/review_queue.mjs';
import {createTemplateReviewRuntime,advanceScopedProduction} from '../tools/benchmark/review_runtime.mjs';

export const name = 'benchforge-quality-review-supervisor';
export const inject = ['agents','benchforgeAccess','benchforgeSessions','subprocess'];
export const Config = Schema.object({
  python:Schema.string().default('python3'),
  serviceConfig:Schema.string().required(),
  configPath:Schema.string().required(),
  environment:Schema.dict(Schema.string()).default({}),
  sessionId:Schema.string().required(),
  plan:Schema.string().required(),
  run:Schema.string().required(),
  maxReviewConcurrency:Schema.number().default(24),
  dispatchParallel:Schema.number().default(8),
  receiptPath:Schema.string().required(),
});

const keyOf = job=>JSON.stringify([job.dataset,job.item_id,job.omit]);
const terminal=new Set(['reviewed','already_reviewed','review_retry_exhausted','review_missing','review_format_invalid']);
const active = agent=> Boolean(agent && (agent.status==='running' || agent.inbox?.nextTurn?.length ||
  agent.inbox?.nextStep?.length));

const queueStateSchema='benchforge.s5-supervisor-queue/v1';
const queueFields=['state','reportRevision','child_id','retryAt','startedAt','finishedAt','durationMs',
  'activationAt','acceptedAt','submittedAt','sealedAt','reason','stop','attempts','exhausted'];

export function reviewQueueSnapshot(states, {sessionId,plan,run,seals,nextAdvance,advancePending}) {
  const jobs=[...states].map(([key,job])=>[key,Object.fromEntries(queueFields
    .filter(field=>job[field]!==undefined).map(field=>[field,job[field]]))]);
  return {schema:queueStateSchema,sessionId,plan,run,seals,nextAdvance,advancePending,jobs};
}

export function restoreReviewQueueState(saved, target) {
  if(!saved)return null;
  if(saved.schema!==queueStateSchema||saved.sessionId!==target.sessionId||
      saved.plan!==target.plan||saved.run!==target.run)return null;
  if(!Array.isArray(saved.jobs))throw new Error('S5 supervisor queue jobs are invalid');
  return {states:new Map(saved.jobs),seals:Number.isSafeInteger(saved.seals)?saved.seals:0,
    nextAdvance:Number.isFinite(saved.nextAdvance)?saved.nextAdvance:0,
    advancePending:saved.advancePending===true};
}

export function apply(ctx,config) {
  const life=new AbortController(), states=new Map(), inFlight=new Set(), runtimes=new Map();
  const logger=ctx.logger(name);
  const limit=config.maxReviewConcurrency, parallel=config.dispatchParallel;
  if(!Number.isSafeInteger(limit)||limit<1||!Number.isSafeInteger(parallel)||parallel<1)
    throw new Error('Invalid review supervisor concurrency');
  const {review}=createTemplateReviewRuntime(ctx,config,workspace=>{
    if(!runtimes.has(workspace))runtimes.set(workspace,createSynthesisSessions({
      ctx,workspacePath:workspace,batchSize:Math.min(limit,3),maxConcurrent:limit,
    }));
    return runtimes.get(workspace);
  });
  const receipt={state:'ready',sessionId:config.sessionId,pid:process.pid,startedAt:Date.now(),
    maxReviewConcurrency:limit,ticks:0};
  let saved=Promise.resolve(),checking=false,advancing=false,seals=0,nextAdvance=0,timer;
  let advancePending=false,restored=false,targetIdentity=null;
  const receiptPath=path.resolve(config.receiptPath);
  function publish(values={}) {
    Object.assign(receipt,values,{updatedAt:Date.now()});
    if(targetIdentity)receipt.queue_state=reviewQueueSnapshot(states,{...targetIdentity,seals,nextAdvance,advancePending});
    const value=JSON.stringify(receipt);
    saved=saved.catch(()=>{}).then(()=>fs.writeFile(receiptPath,value,{mode:0o600}));
    return saved;
  }
  function dispatch(job,parent,scope) {
    const key=keyOf(job),previous=states.get(key),{reportRevision,...request}=job;
    inFlight.add(key);
    const started=Date.now(),startedAt=new Date(started).toISOString();
    Promise.resolve().then(()=>runWithAccessScope(scope,()=>review({...request,action:'quality_auto'},
      {agent:parent,signal:life.signal}))).then(result=>{
      const finished=Date.now(),delay=result.state==='waiting'?7000:3000;
      states.set(key,{...result,reportRevision,retryAt:finished+delay,startedAt,
        finishedAt:new Date(finished).toISOString(),durationMs:finished-started});
      if(result.state==='reviewed'||result.state==='already_reviewed')seals++;
    },error=>{
      if(!life.signal.aborted){
        const finished=Date.now();
        states.set(key,{...previous,state:'failed',reportRevision,retryAt:finished+15000,startedAt,
          finishedAt:new Date(finished).toISOString(),durationMs:finished-started,error:error.message});
        receipt.lastError=error.message;receipt.lastErrorItem=job.item_id;
        logger.warn({item_id:job.item_id,error:error.message});
      }
    }).finally(()=>{
      inFlight.delete(key);
      void publish().catch(error=>logger.warn(error));
    });
  }
  function startReplay(parent,scope,root,target) {
    if(advancing||!seals||Date.now()<nextAdvance)return;
    advancing=true;
    const count=seals;seals=0;advancePending=true;
    void publish().catch(error=>logger.warn(error));
    Promise.resolve().then(()=>advanceScopedProduction(ctx,config,root,target,parent,life.signal,scope)).then(result=>{
      if(result.executor_active){seals+=count;nextAdvance=Date.now()+5000;}
      else advancePending=false;
    },error=>{
      if(!life.signal.aborted){seals+=count;nextAdvance=Date.now()+10000;advancePending=true;receipt.lastError=error.message;logger.warn(error);}
    }).finally(()=>{
      advancing=false;
      void publish().catch(error=>logger.warn(error));
    });
  }
  async function tick() {
    if(checking||life.signal.aborted)return;
    checking=true;
    receipt.ticks++;
    try {
      const parent=ctx.agents.get(config.sessionId);
      const target=parent && ctx.benchforgeSessions.qualityTarget(parent.session);
      if(!parent||!target){if(restored)await publish({state:'waiting_parent',target:Boolean(target)});return;}
      const scope=await ctx.benchforgeAccess.scopeForHeader(parent.session.header);
      if(scope.session_id!==parent.id)throw new Error('Independent review scope differs from the authorized parent');
      const root=await fs.realpath(scope.root_path),plan=path.resolve(root,config.plan),run=path.resolve(root,config.run);
      if(path.resolve(root,target.plan)!==plan||path.resolve(root,target.run)!==run||
          !run.startsWith(root+path.sep)||!plan.startsWith(root+path.sep)||
          !receiptPath.startsWith(root+path.sep))
        throw new Error('The configured production run no longer matches the original parent');
      const currentTarget={sessionId:parent.id,plan,run};
      if(!restored){
        let previous=null;
        try {
          const info=await fs.lstat(receiptPath);
          if(!info.isFile()||info.isSymbolicLink())throw new Error('S5 supervisor receipt is not a regular file');
          previous=JSON.parse(await fs.readFile(receiptPath,'utf8'));
        } catch(error) { if(error.code!=='ENOENT')throw error; }
        const savedState=restoreReviewQueueState(previous?.queue_state,currentTarget);
        if(savedState){
          for(const [key,job] of savedState.states)states.set(key,job);
          seals=savedState.seals;nextAdvance=savedState.nextAdvance;advancePending=savedState.advancePending;
          if(advancePending&&!seals)seals=1;
        }
        targetIdentity=currentTarget;restored=true;
      }
      const [runState,jobs]=await Promise.all([
        fs.readFile(path.join(run,'state.json'),'utf8').then(JSON.parse),
        reviewWork(root,target),
      ]);
      if(runState.state==='completed'){
        seals=0;advancePending=false;
        await publish({state:'completed',required:0,active:0,inFlight:0,waiting:0,advancing:false});
        clearInterval(timer);return;
      }
      const activeChildren=ctx.agents.list().filter(a=>a.session?.header?.parentSession===parent.id&&active(a));
      const currentIds=new Set(activeChildren.map(a=>a.id));
      const activeCount=activeChildren.length;
      const eligible=jobs.filter(job=>{
        const key=keyOf(job),prior=states.get(key);
        if(inFlight.has(key))return false;
        if(!prior)return true;
        if(terminal.has(prior.state))return prior.reportRevision!==job.reportRevision;
        if(prior.child_id&&currentIds.has(prior.child_id))return false;
        return Date.now()>=prior.retryAt;
      });
      const ready=eligible.filter(job=>{
        const prior=states.get(keyOf(job));
        return prior?.child_id&&prior.state==='accepted'&&!currentIds.has(prior.child_id);
      });
      const remainder=eligible.filter(job=>!ready.includes(job));
      // Even with a full tree, probe a few known review records to reclaim a
      // completed handoff. The native service still owns every activation.
      const free=Math.max(0,limit-activeCount);
      const capacity=Math.max(0,parallel-inFlight.size);
      const count=Math.min(capacity,Math.max(free,Math.min(2,capacity)));
      const batch=[...ready,...remainder.slice(0,count)].slice(0,capacity);
      for(const job of batch)dispatch(job,parent,scope);
      if(seals>=3||seals&&!jobs.length||seals&&!inFlight.size&&!activeCount)
        startReplay(parent,scope,root,target);
      const waiting=jobs.filter(job=>states.get(keyOf(job))?.state==='waiting').length;
      await publish({state:'running',required:jobs.length,active:activeCount,
        inFlight:inFlight.size,waiting,sealedPending:seals,advancing,processed:states.size});
    } catch(error) {
      if(!life.signal.aborted){logger.warn(error);await publish({state:'error',lastError:error.message}).catch(()=>{});}
    } finally {checking=false;}
  }
  timer=setInterval(()=>{void tick();},5000);
  ctx.effect(()=>()=>{clearInterval(timer);life.abort();});
  void tick();
}
