import fs from 'node:fs/promises';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import Schema from '@deepseek-ai/schemastery';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {frozenReviewItem, reviewAssigned} from './quality_review_play.mjs';
import {runWithAccessScope} from '../access/context.mjs';
import {createTemplateReviewRuntime} from '../tools/benchmark/review_runtime.mjs';

export const name='benchforge-quality-review-submit';
export const inject=['tools','systemPrompt','benchforgeAccess','benchforgeSessions','agents','subprocess'];
export const Config=Schema.object({
  python:Schema.string().default('python3'),
  serviceConfig:Schema.string().required(),
  configPath:Schema.string().default(''),
  environment:Schema.dict(Schema.string()).default({}),
  sessionIds:Schema.array(Schema.string()).required(),
  receiptPath:Schema.string().default(''),
});

async function writeJson(file,value) {
  const temporary=file+'.'+randomUUID()+'.tmp';
  try {
    await fs.writeFile(temporary,JSON.stringify(value,null,2)+'\n',{flag:'wx',mode:0o600});
    await fs.rename(temporary,file);
  } finally {
    await fs.unlink(temporary).catch(error=>{if(error.code!=='ENOENT')throw error;});
  }
}

export async function apply(ctx,config) {
  const eligible=new Set(config.sessionIds),calls=new Map(),witnesses=new Map();
  const access=ctx.get('benchforgeAccess');
  const {verifyTemplate}=createTemplateReviewRuntime(ctx,config,workspace=>ctx.benchforgeSessions.preparation(workspace));
  const receipt={state:'starting',sessionIds:[...eligible],pid:process.pid,startedAt:Date.now(),witnesses:0,submissions:0};
  let saved=Promise.resolve();
  function publish() {
    const data=JSON.stringify(receipt);
    saved=saved.catch(()=>{}).then(()=>config.receiptPath?fs.writeFile(config.receiptPath,data,{mode:0o600}):undefined);
    return saved;
  }
  function reviewChild(header) {
    return header?.origin==='subagent'&&eligible.has(header.parentSession);
  }
  await publish();
  try {
  ctx.on('session/event',(session,event)=>{
    const header=session.header;
    if(!reviewChild(header))return;
    const data=event.data||{};
    if(event.type==='tool/call'&&['benchforge_review_play','benchforge_template_play'].includes(data.name)) {
      try {
        const input=typeof data.arguments==='string'?JSON.parse(data.arguments):data.arguments;
        if(Array.isArray(input?.actions)&&input.actions.length&&input.actions.every(action=>
          action&&typeof action==='object'&&!Array.isArray(action)&&typeof action.action==='string'))
          calls.set(header.id+'\0'+data.callId,input.actions);
      } catch {}
    } else if(event.type==='tool/result') {
      const message=data.message||{},callId=message.toolCallId||message.source?.callId;
      const key=header.id+'\0'+callId,actions=calls.get(key);
      calls.delete(key);
      if(!actions||message.isError)return;
      for(const content of message.content||[]) {
        if(content.type!=='text')continue;
        try {
          const feedback=JSON.parse(content.text);
          if(feedback.state==='completed'&&feedback.success===true&&!feedback.execution_id) {
            witnesses.set(header.id,{callId,actions:structuredClone(actions)});
            receipt.witnesses++;
            void publish();
          }
        } catch {}
      }
    }
  });
  ctx.systemPrompt.section({name:'benchforge-public-execution-review-submission',order:560,text:({scope})=>{
    if (!reviewAssigned(access, scope?.session?.header, eligible)) return '';
    return 'After an independent public replay returns state=completed and success=true, use benchforge_review_submit with your own evidence and findings. ' +
      'You may supply actions for replay. The host submits the exact successful public action array to prevent missing steps. ' +
      'Without a successful public replay, continue checking independently or deliver the original review format.';
  }});
  ctx.tools.register(defineTool({
    name:'benchforge_review_submit',
    description:'Submit an independent review using the actual successful terminal public action sequence executed by this review child. Supply your independently written evidence and findings. The existing formal scorer still checks the submitted sequence.',
    parameters:{
      actions:{type:'array',items:{type:'object',additionalProperties:true},
        description:'Optional complete proposed public action prefix. The Host independently replays this exact sequence before handoff.'},
      evidence:{type:'string',required:true},
      findings:{type:'array',required:true,items:{type:'object',additionalProperties:true}},
    },
    output:{schema:{type:'object',additionalProperties:true},
      render:(_args,value)=>[{type:'text',text:JSON.stringify(value)}]},
    execute:async (args,{agent,signal,callId})=>{
      const {item,outputDirectory,episode,header}=await frozenReviewItem(access,agent,eligible);
      let witness=witnesses.get(agent.id);
      if(typeof episode!=='string'||!Array.isArray(args.findings)||typeof args.evidence!=='string'||!args.evidence.trim())
        throw new Error('Supply the frozen interactive item, independent evidence and findings');
      if(args.actions) {
        const scope=await access.scopeForHeader(header);
        const result=await runWithAccessScope(scope,()=>verifyTemplate('play',header.cwd,{token:episode,actions:args.actions},signal));
        if(result.state!=='completed'||result.success!==true||result.execution_id)
          throw new Error('The exact proposed public action prefix did not complete this symbolic episode successfully. Inspect the replay and correct your independent answer.');
        witness={actions:structuredClone(args.actions),callId:callId||'review-submit'};
      }
      if(!witness)throw new Error('No terminal public action receipt is available yet. Supply your complete chosen actions to this tool for direct replay and handoff.');
      const review={status:'answerable',answer:{actions:witness.actions},
        evidence:args.evidence+'\nPublic terminal tool receipt: '+witness.callId,
        findings:args.findings};
      await writeJson(path.join(outputDirectory,'review.json'),review);
      await writeJson(path.join(outputDirectory,'manifest.json'),{status:'complete',handoff_files:['review.json']});
      receipt.submissions++;
      await publish();
      return {state:'review_submitted',item_id:item.item_id,actions:witness.actions.length,
        public_execution_receipt:witness.callId};
    },
  }), {when: ({agent}) => reviewAssigned(access, agent?.session?.header, eligible)});
  receipt.state='ready';
  await publish();
  } catch(error) {
    receipt.state='error';receipt.error=error.message;
    await publish();
    throw error;
  }
}
