import fs from 'node:fs/promises';
import path from 'node:path';
import {isDeepStrictEqual} from 'node:util';
import Schema from '@deepseek-ai/schemastery';
import {advanceScopedProduction} from '../tools/benchmark/review_runtime.mjs';

export const name = 'benchforge-quality-repair-apply';
export const inject = ['benchforgeSessions','benchforgeAccess','agents','subprocess'];
export const Config = Schema.object({
  python: Schema.string().default('python3'),
  serviceConfig: Schema.string().required(),
  configPath: Schema.string().required(),
  environment: Schema.dict(Schema.string()).default({}),
  sessionId: Schema.string().required(),
  plan: Schema.string().required(),
  run: Schema.string().required(),
  bindingsFile: Schema.string().required(),
  kind: Schema.string().default('navigation_projection'),
  receiptPath: Schema.string().required(),
});

export function apply(ctx,config) {
  const life=new AbortController();
  let timer;
  const receipt={sessionId:config.sessionId,state:'pending',startedAt:Date.now(),pid:process.pid};
  const publish=()=>fs.writeFile(config.receiptPath,JSON.stringify(receipt),{mode:0o600});
  async function attempt() {
    if(life.signal.aborted)return;
    try {
      const parent=ctx.agents.get(config.sessionId);
      const target=parent && ctx.benchforgeSessions.qualityTarget(parent.session);
      if(!parent||!target)throw new Error('The original production parent has no current S5 target');
      const scope=await ctx.benchforgeAccess.scopeForHeader(parent.session.header);
      const root=await fs.realpath(scope.root_path);
      const owned=async value=>{
        const resolved=path.resolve(root,value);
        if(!resolved.startsWith(root+path.sep)||await fs.realpath(resolved)!==resolved)
          throw new Error('Repair path must belong to the original production workspace');
        return resolved;
      };
      const [plan,run,bindingsFile]=await Promise.all([owned(config.plan),owned(config.run),owned(config.bindingsFile)]);
      if(path.resolve(root,target.plan)!==plan||path.resolve(root,target.run)!==run||scope.session_id!==parent.id)
        throw new Error('Repair must match the original current production target and owner');
      const bindings=JSON.parse(await fs.readFile(bindingsFile,'utf8'));
      const readState=async()=>JSON.parse(await fs.readFile(path.join(run,'state.json'),'utf8'));
      let requested, applied;
      if(config.kind==='navigation_projection') {
        if(Object.keys(bindings).length!==1||!bindings.item_repairs||typeof bindings.item_repairs!=='object')
          throw new Error('Apply an explicit formal item-only repair map');
        requested=Object.entries(bindings.item_repairs).flatMap(([step,items])=>
          Object.keys(items).map(item=>[step,item]));
        if(!requested.length||requested.some(([step,item])=>
            bindings.item_repairs[step][item].navigation_public_projection!==true))
          throw new Error('Repair map is not the registered native navigation public projection');
        applied=state=>requested.every(([step,item])=>
          state.bindings?.item_repairs?.[step]?.[item]?.navigation_public_projection===true);
      } else if(config.kind==='item_presentation') {
        if(Object.keys(bindings).length!==1||!bindings.item_repairs||typeof bindings.item_repairs!=='object')
          throw new Error('Expected explicit formal item presentation repairs');
        requested=Object.entries(bindings.item_repairs).flatMap(([step,items])=>
          Object.entries(items).map(([item,change])=>[step,item,change]));
        if(!requested.length||requested.some(([step,item,change])=>
          !/^questions_[0-9]+$/.test(step)||!/^item_[0-9]+$/.test(item)||!change||typeof change!=='object'))
          throw new Error('Invalid item presentation repair binding');
        applied=state=>requested.every(([step,item,change])=>
          isDeepStrictEqual(state.bindings?.item_repairs?.[step]?.[item],change));
      } else if(config.kind==='final_replay') {
        if(Object.keys(bindings).length)throw new Error('Final replay must use the existing frozen bindings');
        requested=[];
        applied=state=>state.state==='completed';
      } else if(config.kind==='quality_controls') {
        if(Object.keys(bindings).length!==1||!bindings.question_quality_controls||
            typeof bindings.question_quality_controls!=='object')
          throw new Error('Apply the explicit formal quality-control map');
        requested=Object.entries(bindings.question_quality_controls);
        if(!requested.length)throw new Error('No explicit control pairs were supplied');
        for(const [item,entry] of requested) {
          if(!/^item_[0-9]+$/.test(item)||!entry?.path)throw new Error('Invalid control item identity');
          const file=await owned(entry.path);
          const pair=JSON.parse(await fs.readFile(file,'utf8'));
          if(!pair.changed?.provenance?.native_episode_id||!pair.invariant?.provenance?.native_episode_id)
            throw new Error('Each control must bind its actual registered native episodes');
        }
        applied=state=>requested.every(([item,entry])=>
          path.resolve(root,state.bindings?.question_quality_controls?.[item]?.path||'')===path.resolve(root,entry.path));
      } else throw new Error('Unknown formal quality repair kind');
      if(!applied(await readState())) {
        Object.assign(receipt,{state:'executing',items:requested.length,updatedAt:Date.now()});
        await publish();
        const result=await advanceScopedProduction(ctx,config,root,{...target,bindings},parent,life.signal,scope);
        if(result.executor_active) {
          receipt.state='waiting_for_executor';
          await publish();
          timer=setTimeout(attempt,5000);
          return;
        }
      }
      const state=await readState();
      if(!applied(state)) {
        if(config.kind==='final_replay') {
          Object.assign(receipt,{state:'needs_input',runState:state.state,updatedAt:Date.now()});
          await publish();return;
        }
        throw new Error('The production runner did not record the requested repair bindings');
      }
      Object.assign(receipt,{state:'applied',items:requested.length,runState:state.state,updatedAt:Date.now()});
      await publish();
      ctx.logger('benchforge-quality-repair-apply').info('Applied scoped formal navigation presentation repair');
    } catch(error) {
      if(life.signal.aborted)return;
      Object.assign(receipt,{state:'error',error:error.message,updatedAt:Date.now()});
      await publish().catch(()=>{});
      ctx.logger('benchforge-quality-repair-apply').warn(error);
    }
  }
  publish().then(()=>{if(!life.signal.aborted)timer=setTimeout(attempt,250);});
  ctx.effect(()=>()=>{life.abort();clearTimeout(timer);});
}
