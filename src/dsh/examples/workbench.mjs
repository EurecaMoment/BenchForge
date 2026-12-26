import fs from 'node:fs/promises';
import path from 'node:path';
import {ApiError, inside, readJson, token} from '../host/session_scope.mjs';

const names = ['Office area', 'Casual meeting corner', 'Study tea corner'];
const mime = {'.png':'image/png', '.json':'application/json', '.jsonl':'application/x-ndjson', '.md':'text/markdown; charset=utf-8'};

/** Read a shipped archive through the same workbench response contract, without replaying production. */
/** Create a manifest-constrained example workbench reader, caching validated example display data. */
export function createExampleWorkbench({publicPlan}) {
  const cache = new Map();
  /** Verify example installation receipts and session identifiers, loading only plans, datasets, and media permitted for public access by the manifest. */
  async function load(root, sessionId, signal) {
    const marker = await readJson(path.join(root.path, '.benchforge-example.json'));
    if (marker?.id !== 'spatialforge-v1') return null;
    const asset = path.join(root.path, 'example', 'SpatialForge');
    const manifest = await readJson(path.join(asset, 'bootstrap.json'));
    if (manifest?.sessionId !== sessionId || !manifest.workbench) return null;
    const key = root.path + ':' + sessionId;
    if (cache.has(key)) return cache.get(key);
    /** Resolve real paths of example resources, rejecting references outside the installed asset directory. */
    const resolve = async file => inside({path:asset}, path.resolve(asset, file));
    /** Read and parse validated example JSON files under cancellation signal constraints. */
    const read = async file => JSON.parse(await fs.readFile(await resolve(file), {encoding:'utf8', signal}));
    const inventory = await read('sample-manifest.json'), config = manifest.workbench;
    const plan = publicPlan(await read(config.plan));
    const dataset = await resolve(config.dataset), evidence = await resolve(config.evidence);
    const rows = (await fs.readFile(path.join(dataset,'questions.jsonl'), 'utf8')).trim().split('\n').filter(Boolean).map(JSON.parse);
    const captures = (await fs.readFile(evidence,'utf8')).trim().split('\n').filter(Boolean).map(JSON.parse);
    if (rows.length !== inventory.question_count || captures.length !== inventory.collection_record_count)
      throw new Error('The bundled example inventory does not match its files');
    const files = [], allowed = new Set();
    /** Generate example media access link bound to current workspace and session. */
    const link = relative => '/api/benchforge/workbench?' + new URLSearchParams({view:'example_media',
      file:relative, session_id:sessionId, workspace_path:root.path});
    /** Validate resource paths before adding them to the public whitelist, and register workbench file types by extension. */
    const add = async (file, stage, title, extra={}) => {
      await resolve(file); allowed.add(file);
      files.push({stage, title, file, kind:path.extname(file)==='.png'?'image':path.extname(file)==='.jsonl'?'text':'json', url:link(file), ...extra});
    };
    await add(config.plan,'S1','Original evaluation plan');
    for (let i=0;i<inventory.scenes.length;i++) {
      const scene=inventory.scenes[i], id=scene.scene_id;
      const declared=scene.path.replace(/^example\/SpatialForge\//,'');
      await add(declared,'S2',names[i]+'Scene program',{task_id:id,scene_name:names[i]});
      for(let view=0;view<8;view++) {
        const file=`bench-office100/captures/${id}/${id}_view_${view}.png`;
        await add(file,'S2',names[i]+'· Camera position'+(view+1),{task_id:id,scene_name:names[i]});
      }
      for(const name of ['summary.json','objects.jsonl','cameras.jsonl'])
        await add(`bench-office100/annotations/${id}/${name}`,'S3',names[i]+' · '+name,{task_id:id});
    }
    await add(config.evidence,'S3','10 collection and annotation records');
    const report={body_markdown:`# Public sample data manifest\n\nHistorical artifacts retained by the repository are displayed here; evaluations were not re-executed locally.\n\n- Scenario: ${inventory.scenes.length} items, 24 captured images.\n- Collection and annotation: ${captures.length} records.\n- Questions: ${rows.length} items, covering ${inventory.question_template_count} templates.\n- Train / Dev / Test: ${inventory.question_split.train} / ${inventory.question_split.dev} / ${inventory.question_split.test}.\n\nThe original plan was 100 questions; the public package retains 25. The complete answer bank, SFT answers, and final evaluation scoring reports are not included, so completion of 100 questions or passing formal evaluation cannot be claimed based on this.`,
      total:rows.length, per_partition:inventory.question_split, source_scene_count:inventory.scenes.length};
    files.push({stage:'S5',kind:'json',title:'Sample data and retention scope',step_id:'example-inventory',data:report});
    const value={asset,root,manifest,plan,dataset,files,allowed,link,inventory,report};
    if(cache.size>=8)cache.delete(cache.keys().next().value);
    cache.set(key,value);return value;
  }
  return /** Distribute preset workbench views and manifest-permitted media reads only for exactly matched example sessions. */ async ({roots,scope,url,request}) => {
    if(scope.history || !scope.session_id)return null;
    let example;
    for(const root of roots) {example=await load(root,scope.session_id,request.signal);if(example)break;}
    if(!example)return null;
    const {root,asset,plan,dataset,files,allowed,report}=example;
    const view=url.searchParams.get('view'), id='bundled-example', stamp=new Date().toISOString();
    if(request.method!=='GET')throw new ApiError('Template artifacts are read-only; start your own evaluation in a new session.',405);
    const sample={title:'Public template · Historical artifact preview',description:'3 scenes · 10 capture records · 25 questions. Original plans and historical conversations are retained; currently not re-executed.',
      stages:{S1:'previewable',S2:'previewable',S3:'previewable',S4:'previewable',S5:'previewable'}};
    let value;
    if(view==='summary')value={example:sample,runs:[{id,label:'Public template artifacts',state:'previewable',steps:5,updated_at:stamp}],
      datasets:[{id:token(root,path.relative(root.path,dataset)),name:'SpatialForge · 25 Sample Questions',run_id:id,state:'unassessed',version:'Public template',workspace:root.title}],
      plan,plan_source:{plan_path:path.join(asset,example.manifest.workbench.plan)},sources:[],snapshot_at:stamp};
    else if(view==='progress')value={example:sample,operations:[],pipelines:[],scenes:{status:'archived',runs:[]},parallel_tasks:[],snapshot_at:stamp};
    else if(view==='run' && url.searchParams.get('run')===id)value={id,plan,state:{state:'previewable'},steps:[],scene_ids:[],stage_artifacts:files,artifacts:[],repairs:[]};
    else if(view==='stage_review')value={state:'none',can_continue:false};
    else if(view==='scene_library' || view==='scene_selection')value={items:[],selection:{selected:[],allow_new_scenes:false,version:0},total:0};
    else if(view==='run_product' && url.searchParams.get('run')===id &&
      (url.searchParams.get('product')==='plan' || url.searchParams.get('product')==='report' && url.searchParams.get('step')==='example-inventory'))
      value=url.searchParams.get('product')==='plan'?plan:report;
    else if(view==='example_media') {
      const file=url.searchParams.get('file');
      if(!allowed.has(file))throw new ApiError('This file is not a declared example artifact',403);
      const resolved=await inside({path:asset},path.resolve(asset,file));
      return {value:new Response(await fs.readFile(resolved,{signal:request.signal}),{headers:{
        'content-type':mime[path.extname(file)]||'application/octet-stream','cache-control':'private, max-age=60','x-content-type-options':'nosniff'}})};
    } else return null;
    return {value};
  };
}
