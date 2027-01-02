import fs from 'node:fs/promises';
import path from 'node:path';
import Schema from '@deepseek-ai/schemastery';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {runWithAccessScope} from '../access/context.mjs';
import {createTemplateReviewRuntime} from '../tools/benchmark/review_runtime.mjs';

export const name = 'benchforge-quality-review-play';
export const inject = ['benchforgeSessions','benchforgeAccess','agents','subprocess','tools','systemPrompt'];
export const Config = Schema.object({
  python: Schema.string().default('python3'),
  serviceConfig: Schema.string().required(),
  configPath: Schema.string().default(''),
  environment: Schema.dict(Schema.string()).default({}),
  sessionIds: Schema.array(Schema.string()).required(),
  receiptPath: Schema.string().default(''),
});

const reviewItemPath = /^synthesis\/item-quality-[a-f0-9]{32}(?:-retry-[12])?(?:-format)?\/item\.json$/;

export function reviewAssigned(access, header, eligible) {
  if (header?.origin !== 'subagent' || !eligible.has(header.parentSession)) return false;
  const binding = access.get(header.id), parent = access.get(header.parentSession);
  return Boolean(parent && binding?.rootPath === header.cwd &&
    binding?.parentSessionId === header.parentSession &&
    binding.grants.filter(grant => grant.kind === 'input' &&
      grant.parentSessionId === header.parentSession &&
      reviewItemPath.test(path.relative(parent.rootPath, grant.source).split(path.sep).join('/'))).length === 1);
}

export async function frozenReviewItem(access, agent, eligible) {
  if (!eligible.has(agent?.session?.header?.parentSession))
    throw new Error('Use the assigned review tool within its enabled parent session');
  return assignedReviewItem(access, agent);
}

// The standard template player can read only the snapshot already granted to this child.
export async function assignedReviewItem(access, agent) {
  const header=agent?.session?.header;
  if (!header || header.id!==agent.id || header.origin!=='subagent' || !header.parentSession)
    throw new Error('Use this tool inside the assigned independent review session');
  const binding=access.get(agent.id), parent=access.get(header.parentSession);
  if (!parent || !binding || binding.rootPath!==header.cwd || binding.parentSessionId!==header.parentSession)
    throw new Error('The review does not belong to this managed session');
  const grants=binding.grants.filter(grant=>grant.kind==='input' && grant.parentSessionId===header.parentSession);
  const packets=grants.filter(grant=>reviewItemPath.test(path.relative(parent.rootPath,grant.source).split(path.sep).join('/')));
  if (packets.length!==1) throw new Error('The session must have exactly one frozen independent review item');
  const itemPath=packets[0].path;
  const actual=await fs.realpath(itemPath);
  const stat=await fs.stat(actual);
  if (actual!==itemPath || !stat.isFile() || stat.size>2*1024*1024)
    throw new Error('Invalid frozen review item grant');
  const packet=JSON.parse(await fs.readFile(itemPath,'utf8'));
  if (!Array.isArray(packet.attachments) || typeof packet.item_id!=='string')
    throw new Error('The frozen public review item has an invalid shape');
  const {episode,attachment_locations:locations,...item}=packet;
  const attachments=item.attachments.map(ref=>{
    const location=locations?.[ref.file];
    const source=location?.folder || ref.file;
    const grant=grants.find(row=>row.source===source);
    if (!grant) throw new Error('A public attachment does not have an input grant');
    if (location && (typeof location.name!=='string' || path.basename(location.name)!==location.name))
      throw new Error('Invalid grouped public attachment name');
    return {...ref,file:location ? path.join(grant.path,location.name) : grant.path};
  });
  const relative=path.relative(parent.rootPath,path.dirname(packets[0].source));
  const outputDirectory=path.resolve(binding.rootPath,relative);
  if(!outputDirectory.startsWith(binding.rootPath+path.sep)||await fs.realpath(outputDirectory)!==outputDirectory)
    throw new Error('The review output directory differs from the assigned child workspace');
  return {header,episode,item:{...item,attachments},outputDirectory};
}

export async function apply(ctx,config) {
  const eligible=new Set(config.sessionIds);
  const access=ctx.get('benchforgeAccess');
  ctx.systemPrompt.section({name:'benchforge-frozen-review-observation',order:550,text:({scope})=>{
    const header=scope?.session?.header;
    if (!reviewAssigned(access, header, eligible)) return '';
    return 'Start the independent review with benchforge_review_item() to read the authorized public item and attachment paths. ' +
      'For interactive items, call benchforge_review_play({actions:[]}) and then issue public actions. The host handles the sealed token. ' +
      'Keep the encrypted episode out of model context. Use actual public observations to independently complete review.json and manifest.json.';
  }});
  const {verifyTemplate}=createTemplateReviewRuntime(ctx,config,
    workspace=>ctx.benchforgeSessions.preparation(workspace));
  const output={schema:{type:'object',additionalProperties:true},
    render:(_args,value)=>[{type:'text',text:JSON.stringify(value)}]};
  const activation = {when: ({agent}) => reviewAssigned(access, agent?.session?.header, eligible)};
  ctx.tools.register(defineTool({
    name:'benchforge_review_item',
    description:'Read the assigned frozen public blind-review question and authorized attachment snapshot paths. An opaque episode token is handled internally.',
    parameters:{},
    output,
    execute:async (_args,{agent})=>{
      const {item,episode}=await frozenReviewItem(access,agent,eligible);
      return {...item,review_play_available:typeof episode==='string'};
    },
  }), activation);
  ctx.tools.register(defineTool({
    name:'benchforge_review_play',
    description:'Play the assigned frozen public interactive review. Token is resolved from your immutable grant. Use actions=[] for the initial observation; use public_search or prefixes for supported symbolic controllers. Check the public result and submit the independent answer.',
    parameters:{
      actions:{type:'array',required:true,items:{type:'object',additionalProperties:true}},
      prefixes:{type:'array',items:{type:'array',items:{type:'object',additionalProperties:true}}},
      execution_id:{type:'string'},
      step_index:{type:'integer'},
      expected_state_version:{type:'integer'},
      answers:{type:'object',additionalProperties:true},
    },
    output:{...output,render:(_args,value)=>{
      const {observation_image:image,...record}=value;
      return [{type:'text',text:JSON.stringify(record)},...(image?[{type:'image',attachment:image}]:[])];
    }},
    execute:async (args,{agent,signal})=>{
      const {header,episode}=await frozenReviewItem(access,agent,eligible);
      if(typeof episode!=='string')throw new Error('This frozen review item has no interactive episode');
      const scope=await access.scopeForHeader(header);
      if(scope.session_id!==header.id)throw new Error('Review scope differs from the current assigned child');
      const result=await runWithAccessScope(scope,()=>verifyTemplate('play',header.cwd,{...args,token:episode},signal));
      const encoded=result.observation?.image_png_base64;
      if (!encoded) return result;
      const attachments=ctx.get('attachments');
      if (!attachments) throw new Error('Native review observation needs the mounted image service');
      const image=await attachments.saveImage({data:Buffer.from(encoded,'base64'),mediaType:'image/png',name:'interaction-observation.png'});
      const {image_png_base64,...observation}=result.observation;
      return {...result,observation,observation_image:image};
    },
  }), activation);
  if(config.receiptPath) await fs.writeFile(config.receiptPath,JSON.stringify({state:'ready',
    sessionIds:[...eligible],tools:['benchforge_review_item','benchforge_review_play'],startedAt:Date.now(),pid:process.pid}),{mode:0o600});
}
