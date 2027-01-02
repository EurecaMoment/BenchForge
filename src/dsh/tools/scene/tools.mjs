import {saveSceneImage} from './capture/repair_evidence.mjs';
import z from '@deepseek-ai/schemastery';
import { defineTool } from '@deepseek-ai/dsh-tools';
import { createUserMessage } from '@deepseek-ai/dsh-llm';
import { launchEnvironmentOf } from '@deepseek-ai/dsh-launch-environment';
import {createServiceClient, loadServiceConfig} from './service_client.mjs';
import {executeHandoff, handoffParameters} from '../../host/subagent_handoff.mjs';
import {objectOutput, preflightOutput, renderPreflight, renderEvidence, runOutput, taskRunOutput, observationOutput, taskOutput, cancellationOutput} from './contracts.mjs';
import {createDeliveryReview, createCaptureReviewStep, productionReviewApplies} from './capture/quality_review.mjs';
import {createDeliveryVisuals} from './capture/review_images.mjs';
import {compactCaptureObservation, observationRunId} from './capture/capture_watch.mjs';
import {assignedLayoutPlan, requestKeyFor, sceneReviewContext} from './request_identity.mjs';
import {currentAccessScope} from '../../access/context.mjs';
import {trackCaptureSubmission} from './capture/submission.mjs';
import {DEFAULT_REPORT_MAX_CHARS, reportViewParameters, splitReportRequest} from './report_view.mjs';
export const name='benchforge-scene-tools';
// Delivery visual feedback resolves the active model route and stores image
// attachments while the turn-stopping hook is running. Declare both services
// so the hook remains valid after a normal final response/present boundary.
export const inject=['tools','llm','attachments','benchforgeCapture'];
export const Config=z.object({
  serviceConfig:z.string().required().description('Path to the BenchForge service JSON configuration.'),
  reportMaxChars:z.number().step(1).min(4000).default(DEFAULT_REPORT_MAX_CHARS),
});
/** Load trusted service configurations and register scene, collection, and review tools; unify execution modes, image attachments, and background tracking. */
export async function apply(ctx, config) {
  const environment = launchEnvironmentOf(ctx);
  const loaded = await loadServiceConfig(config.serviceConfig, {
    /** Resolve credential references in service configuration from host-allowed environment sources. */
    getEnvironmentValue: (name) => environment.getFrom(name, ['process','project-env','user-env']),
  });
  const {config: cfg} = loaded;
  const post = createServiceClient(loaded);
  ctx.tools.register(defineTool({
    name: 'benchforge_scene_acceptance',
    description: 'Verify scene acceptance and current operation_access. For a new trajectory check execute, register and replay in available. Use capture for extra views. Choose a compatible authorized source or reuse existing evidence if an operation is missing.',
    parameters: {task_id: {type:'string', required:true}, revision: {type:'integer', required:true}},
    output: objectOutput,
    execute: async (args, exec) => {
      const {scenes: [scene]} = await post('/production/acceptance', {scene_sources: [args]}, exec.signal);
      const {task_id, run_id, revision, scene_id, scene_version_id, scene_group_id, layout_id,
        state_id, state_key, state_fingerprint, authority, state, capture_token, inventory, operation_access} = scene;
      return {task_id, run_id, revision, scene_id, scene_version_id, scene_group_id, layout_id,
        state_id, state_key, state_fingerprint, authority, state, capture_token, inventory, operation_access};
    },
  }));
/** Append the configured execution mode to business requests, rejecting modes that conflict with explicit requests. */
const withExecutionMode = (value, mode) => {
  if (value.execution_mode !== undefined && value.execution_mode !== mode)
    throw new Error(`execution_mode ${value.execution_mode} conflicts with configured ${mode} mode`);
  return {...value, execution_mode: mode};
};
const output=objectOutput;
/** Supplement execution modes for scenario or batch intents based on interface type, then send trusted service requests. */
async function api(path,args,signal){
  const contextual = {...args};
  if (path === '/start' && Array.isArray(contextual.intents)) {
    contextual.intents = contextual.intents.map(intent => withExecutionMode(intent, loaded.executionMode));
  } else if (['/capture','/refine','/extend','/retry','/scene-preflight'].includes(path)) {
    Object.assign(contextual, withExecutionMode(contextual, loaded.executionMode));
  }
  return post(path, contextual, signal);
}
const tracking=ctx.benchforgeCapture.continuation;
/** Normalize collection run identifiers and read status; return only a concise observation summary if details are not requested. */
async function observation(path,args,signal){
  const {cursor:ignored,...request}=args;
  request.run_id=observationRunId(request.run_id);
  const {cursor,...value}=await api(path,request,signal);
  return args.detail === true ? value : compactCaptureObservation(value, {artifacts:cfg.artifacts});
}
/** Add stable idempotency keys to write requests and register successfully submitted collection tasks for background continuation. */
async function submit(path,args,exec){
  const request_key=requestKeyFor(args,exec);
  const context = ['/start','/capture','/layout','/refine','/extend','/retry'].includes(path)
    ? sceneReviewContext(exec.agent) : undefined;
  const receipt=await api(path,{...args,request_key,...(context && {context})},exec.signal);
  return trackCaptureSubmission(receipt,path,args,exec,tracking);
}
const requestKey={type:'string',description:'Optional key to reuse the same request across separate tool calls. Omit to use this session and tool-call identity.'};
const layoutInput={type:'object',additionalProperties:false,properties:{mode:{type:'string',enum:['generate','edit','reference','assemble'],required:true},theme_id:{type:'string',description:'Scene theme for CPU assembly, inferred from a single planned S1 theme when omitted.'},template_ids:{type:'array',items:{type:'string'},description:'Ordered template IDs to screen. Defaults to all templates declared in the workspace theme.'},templates:{type:'array',items:{type:'object',additionalProperties:true},description:'Optional inline named SceneProgram templates with constraints and trajectories. Mesh objects can declare asset_role.'},candidate_count:{type:'integer',description:'Number of distinct feasible CPU layouts to retain.'},asset_bindings:{type:'array',items:{type:'object',additionalProperties:false,properties:{role:{type:'string',required:true},asset_id:{type:'string',required:true}}},description:'Registered mesh to place for each template asset_role.'},prompt:{type:'string',description:'Visual description for generate/edit.'},capability_targets:{type:'array',description:'Optional target spatial abilities and evidence requirements for generated layouts. Use natural language to specify objects, relations, camera and movement trajectories.',items:{type:'string'}},source_image:{type:'string'},reference_images:{type:'array',description:'Supplemental appearance, same-layout, floor plan or object detail images. Object detail binds the exact primary object_id.',items:{type:'object',additionalProperties:true,properties:{source_image:{type:'string',required:true},role:{type:'string',enum:['appearance','same_layout','floor_plan','object_detail'],required:true},object_id:{type:'string'}}}},source_view:{type:'integer'},seed:{type:'integer'},design_task_id:{type:'string',description:'For mode=reference only: completed benchforge_layout task ID. Reuses its reference image and layout estimate.'},first_build_review_id:{type:'string',description:'Code-first final capture or preflight: review_id returned by benchforge_first_build_review for this design_task_id.'},assembly_candidate:{type:'string',description:'With a completed CPU assembly design_task_id, choose the template ID submitted for Isaac capture.'},defer_instance_analysis:{type:'boolean',description:'Set true for Qwen code-first scenes. It saves the diffusion reference only and postpones SAM3, DA3 and reconstruction until Qwen has rendered a complete first SceneProgram.'},objects:{type:'array',description:'Optional object hints for explicit reference analysis. Omit in code-first mode so no reconstruction begins before Qwen renders the first complete scene. The selected vision model identifies the actual visible instances on the image. Ordinary standalone objects default to FastTrellis. Set requires_articulation only when the requested task requires the object itself to articulate, actuate a gripper or locomote. Ordinary props that fall, slide or are grasped use TRELLIS rigid bodies. Static robot, drone and vehicle shells remain TRELLIS objects.',items:{type:'object',additionalProperties:true,properties:{object_id:{type:'string',required:true},label:{type:'string',required:true},segmentation_prompt:{type:'string'},count:{type:'integer',description:'Expected visible instance count, default 1.'},representation:{type:'string',enum:['auto','trellis','native'],description:'Legacy hint. Ordinary objects still default to FastTrellis; fixed architecture and explicitly articulated bodies are classified by the backend.'},requires_articulation:{type:'boolean',description:'True only when this object must perform articulated or controlled motion.'},seed:{type:'integer'},trellis_profile:{type:'string',enum:['detail','standard','native1024','smd1024','background'],description:'Select the configured object-generation profile. native1024, standard and background request native 1024 geometry with dual 2048-square PBR maps; explicit detail requests dual 4096-square maps. smd1024 is a historical alias in the current scene profile table.'}}}},camera:{type:'object',description:'Optional scene camera used to project predicted depth. When provided, position and target are required. Omission records an explicit virtual-camera assumption.',additionalProperties:false,properties:{position:{type:'array',required:true,items:{type:'number'}},target:{type:'array',required:true,items:{type:'number'}},up:{type:'array',items:{type:'number'}},focal_length_mm:{type:'number'},horizontal_aperture_mm:{type:'number'}}}}};
// Catch incompatible action fields before opening a service request.
const readFields = {
  project: ['task_id','revision','views','object_ids'],
  screen: ['evidence','run','plan','offset','limit'],
  status: ['job_id'],
  artifacts: ['call_id','cursor','limit'],
};

function taskCodeArguments(args) {
  const fields = Object.hasOwn(readFields, args.action) && readFields[args.action];
  if (!fields) {
    if (args.code != null && args.script_path != null)
      throw Error('Use either inline code or a workspace script_path. Remove the other field.');
    return args;
  }
  const {request_key, ...request} = args;
  const extra = Object.keys(request).filter(k => k !== 'action' && !fields.includes(k));
  if (extra.length)
    throw Error('Remove ' + extra.join(', ') + ' from ' + args.action + '. Allowed fields are ' + fields.join(', '));
  if (args.action === 'screen') {
    if (!args.evidence || (args.run != null && args.plan != null))
      throw Error('Screen a saved JSONL evidence file. Supply at most one of run and plan.');
  }
  if (args.action === 'project') {
    const {task_id, revision, views, object_ids} = request;
    if (!task_id || !Number.isInteger(revision) || revision < 0)
      throw Error('Copy task_id and integer revision from the same accepted scene receipt.');
    if (!Array.isArray(views) || !views.length || views.length > 16 || new Set(views).size !== views.length ||
        views.some(view => !Number.isInteger(view) || view < 0 || view >= 10000))
      throw Error('List benchforge_scene_evidence with task_id and revision only. Choose 1..16 distinct view_indices as views.');
    if (!Array.isArray(object_ids) || !object_ids.length || object_ids.length > 128 ||
        new Set(object_ids).size !== object_ids.length ||
        object_ids.some(id => typeof id !== 'string' || !/^[\p{L}\p{N}_.-]{1,160}$/u.test(id))) {
      const lookup = {task_id, revision, file:'capture/view_' + views[0] + '.json', json_pointer:'/objects'};
      throw Error('Read benchforge_scene_evidence ' + JSON.stringify(lookup) +
        ' and copy 1..128 distinct object_id values into object_ids before projecting.');
    }
  }
  return request;
}

const programInput={type:'string',description:'Complete SceneProgram JSON in the task workspace, written with standard file tools or task_code; the initial pass uses this snapshot directly.'};
  const visuals=createDeliveryVisuals({api,/** Generate image blocks only for the current model if it supports image input, saving each as a host attachment. */ images:async(paths,agent,signal)=>{
    const routed=agent.session.requestHeader()?.config;
    const info=await ctx.llm.resolveModelInfo(routed?.provider??agent.options.provider,routed?.model??agent.options.model,signal);
    if(!info.inputModalities?.includes('image'))return [];
    const blocks=[];
    for(const imagePath of paths)blocks.push({type:'image',attachment:await saveSceneImage(ctx.attachments,imagePath,signal)});
    return blocks;
  }});
  const review=createDeliveryReview({api,createMessage:createUserMessage,visuals,
    // Turn hooks can inherit the sender's async context when a parent wakes a child.
    scopeForHeader:header=>ctx.get('benchforgeAccess').scopeForHeader(header),
    /** Determine if the current Agent bears delivery review responsibility based on visible production tools. */
    shouldReview:agent=>productionReviewApplies(agent,agent.ctx?.get('tools') || ctx.tools)});
  ctx.on('agent/pre-step',createCaptureReviewStep(review));
  ctx.on('agent/turn-stopping',input=>review(input));
  ctx.tools.register(defineTool({name:'benchforge_scene_collaboration',
    description:'Share lightweight handoffs in the task workspace. Publish observations, artifacts, decisions, blockers and next actions; relate or reply to earlier handoffs; list or read records when agents join, resume or reconcile parallel work. The protocol does not prescribe a fixed orchestration graph.',
    parameters:{workspace:{type:'string',required:true,description:'Absolute shared task workspace.'},...handoffParameters},
    output,execute:executeHandoff}));
  /** Register a business tool that creates stage tasks using a unified request key and result structure. */
  const stage=(name,path,description,parameters)=>ctx.tools.register(defineTool({name,description,parameters:{request_key:requestKey,...parameters},output:taskRunOutput,/** Delegate stage tool requests to a unified submission entry point to handle idempotency and background tracking. */ execute:(args,exec)=>submit(path,args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_records',
    description:'Read persisted PostgreSQL records authorized for this conversation. Fixed resources and bounded pages; no credentials or SQL are exposed. Reading does not approve stages or resume production.',
    parameters:{resource:{type:'string',required:true,enum:['runs','tasks','events','operations','reviews','plans','native_jobs']},
      limit:{type:'integer',description:'1–100, default 30.'},after:{type:'string',description:'Cursor returned by the previous page.'}},
    output,/** Declare that this read-only tool allows concurrent execution with other tools. */ isConcurrencySafe:()=>true,/** Execute the /records operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>api('/records',args,exec.signal)}));
  stage('benchforge_diffusion','/diffusion','Generate or edit an image with FLUX. Takes your prompt directly and returns a task with image evidence. Use the returned source_path with segmentation, reconstruction or scene authoring when those steps are useful.',{
    prompt:{type:'string',required:true},source_image:{type:'string',description:'Optional input image source_path for editing.'},width:{type:'integer'},height:{type:'integer'},steps:{type:'integer'},seed:{type:'integer'}});
  stage('benchforge_scene_sam3','/sam3','Use SAM3 to mask complex instances from the reference before reconstruction, or to compare the reference against the complete first render. Segment the diffusion reference and first rendered image with the same detailed instance descriptions tied to SceneProgram object IDs. Compare masks, positions, visible parts and scores. Use the reference mask to generate a missing complex asset before first build. For later changes, record the specific shape or material defect before requesting TRELLIS refinement. This tool handles one image per call; run the two image calls in parallel.',{
    source_image:{type:'string',required:true},prompts:{type:'array',items:{type:'string'}},instances:{type:'array',description:'For first-build review, use the same authored string object IDs on both images. Draw each box in pixel xyxy coordinates on its own image.',items:{type:'object',additionalProperties:true,properties:{id:{oneOf:[{type:'string'},{type:'integer'}]},label:{type:'string'},box:{type:'array',items:{type:'number'}},segmentation_prompt:{type:'string'}}}},confidence:{type:'number'}});
  ctx.tools.register(defineTool({
    name:'benchforge_first_build_review',
    description:'Verify the first-build RGB, camera, geometry coverage and instance IDs. For Three.js builds, inspect every published RGB view (rgb.png, view_1.png, etc.) and submit visual_checks with observed geometry, material, lighting and boundary findings for every camera. SAM3 is optional unless requesting targeted refinement. For other builds or a refinement supply both completed SAM3 tasks. Supply the observed per-object defects, or an empty array. Resolve reported environment coverage issues before resubmitting. Use the returned review_id for formal capture and the approved original-image masks for targeted TRELLIS refinement. If reconstruction produces a broken or misidentified mesh, preserve the object ID and placement, repair the authored mesh or use a suitable registered mesh in the Three.js project, and publish and review the corrected views under the same design task before formal capture.',
    parameters:{
      design_task_id:{type:'string',required:true},
      first_build_manifest_path:{type:'string',required:true,description:'Absolute manifest.json path in the authorized task workspace.'},
      reference_sam_task_id:{type:'string'},
      render_sam_task_id:{type:'string'},
      visual_checks:{type:'array',description:'Required for Three.js. One row per published camera, using its actual RGB file. repair_objects lists named geometry/material defects needing approved reconstruction; other visual defects must be repaired before publication.',items:{type:'object',additionalProperties:false,properties:{camera_id:{type:'string',required:true},image:{type:'string',required:true},observation:{type:'string',required:true},environment_ok:{type:'boolean',required:true},geometry_ok:{type:'boolean',required:true},material_ok:{type:'boolean',required:true},lighting_ok:{type:'boolean',required:true},repair_objects:{type:'array',required:true,items:{type:'string'}}}}},
      defects:{type:'array',required:true,items:{type:'object',additionalProperties:false,properties:{
        object_id:{type:'string',required:true},reason:{type:'string',required:true}}}},
    },
    output,execute:(args,exec)=>api('/scene/first-build-review',args,exec.signal),
  }));
  stage('benchforge_trellis','/trellis','Generate a native TRELLIS Y-up PBR mesh with trellis_profile=native1024 for a complex reference instance before first build, or use its approved mask to repair a diagnosed post-render defect. Keep the original SceneProgram ID and placement. Register the mesh for the approved object and replace its defective shape or material. Inspect the result before formal capture. When it cannot reproduce the required shape, use a repaired authored or suitable registered mesh, publish the corrected Three.js build, and obtain a fresh first-build review for that representation.',{
    design_task_id:{type:'string',description:'Completed code-first FLUX design task.'},first_build_review_id:{type:'string',description:'Required with design_task_id for code-first object refinement. Use approved_refinements masks from this review.'},source_image:{type:'string',required:true},objects:{type:'array',required:true,items:{type:'object',additionalProperties:false,properties:{object_id:{type:'string',required:true},source_mask:{type:'string',required:true},seed:{type:'integer'},trellis_profile:{type:'string',enum:['detail','standard','native1024','smd1024','background'],description:'Select the configured object-generation profile. native1024, standard and background request native 1024 geometry with dual 2048-square PBR maps; explicit detail requests dual 4096-square maps. smd1024 is a historical alias in the current scene profile table.'},remesh:{type:'boolean',description:'Use TRELLIS surface remeshing to repair a solid object with broken surfaces. Thin features can soften.'}}}},seed:{type:'integer'}});
  const cameraMatrix={type:'array',items:{type:'array',items:{type:'number'}}};
  stage('benchforge_depth','/depth','Estimate single-image depth in meters with FastDA3. The service rejects responses without explicit meter units. Returns an estimated_metric_depth array, visualization and camera parameters. For optional pose conditioning supply both intrinsics and world-to-camera extrinsics. Use benchforge_layout when you need the integrated image-to-initial-placement workflow.',{
    source_image:{type:'string',required:true},input_size:{type:'integer',description:'Provider processing resolution, 140–1024.'},
    intrinsics:{...cameraMatrix,description:'3x3 camera intrinsic matrix.'},extrinsics:{...cameraMatrix,description:'3x4 or 4x4 world-to-camera matrix.'}});
  stage('benchforge_mesh_import','/mesh-import','Convert and register an existing static GLB/glTF/OBJ/PLY/STL mesh for SceneProgram use without model inference or visual review. USD and robots use benchforge_isaac_sim upload/import and native_asset; mesh conversion does not preserve articulation. Returns asset_id and bounds. Preserve the generator-declared source_frame: TRELLIS.2 GLB uses y_up; use sam3d_camera for preexisting camera-frame assets. An existing paired Gaussian sidecar is imported automatically; source_gaussian can supply an explicit paired NPZ.',{
    source_mesh:{type:'string',required:true},source_gaussian:{type:'string',description:'Paired activated Gaussian NPZ; coordinates match source_mesh or include local_to_source.'},label:{type:'string',required:true},source_up_axis:{type:'string',enum:['Y','Z']},source_frame:{type:'string',enum:['sam3d_camera','y_up','z_up']},size_hint_m:{type:'array',items:{type:'number'}}});
  const captureOptions={type:'object',description:'Use the same settings for preflight and capture. Defaults to every view and a USD export.',additionalProperties:false,properties:{rgb_source:{type:'string',enum:['native','threejs'],description:'Native RGB and geometric annotations share the same formal renderer by default. Three.js RGB is an explicit settled-view option requiring its first-build review. Existing capture attempts retain their frozen source.'},view_indices:{type:'array',items:{type:'integer'},description:'Zero-based program camera indices. Original view_N filenames are retained. [] skips final scene views.'},export_scene:{type:'boolean',description:'Set false to skip USD/resource export for this capture. Defaults to true.'},resolution_policy:{type:'string',enum:['adaptive','fixed'],description:'Use adaptive for new production captures. It assigns 1024/1536/2048 per authored view. Hybrid capture uses one raster sample. For path-traced views, sampling follows view_samples or the configured path budget. Fixed preserves the configured uniform resolution.'},view_resolutions:{type:'object',additionalProperties:true,description:'Adaptive mode only. Map original zero-based camera indices to minimum render sizes to upgrade selected views.'},view_render_modes:{type:'object',additionalProperties:true,description:'Settled views only. Map selected zero-based camera indices to a required integrator. Unspecified ordinary TianShu production views use hybrid on a ready worker. Use path_trace for a view with a measured lighting requirement or an explicit path-traced baseline. Exposure and framing failures need lighting or camera repair, and do not request a higher-sample integrator.'},view_samples:{type:'object',additionalProperties:true,description:'Adaptive mode only. Map original zero-based camera indices to 32, 64, 128 or 1024 samples per pixel. Select the lowest tier passing the frozen image-quality checks. 1024 is the full baseline tier, not an automatic repair for exposure or missing targets.'},rgb_denoise:{type:'boolean',description:'Adaptive mode only. Apply CPU Open Image Denoise to RGB while retaining native geometric annotations.'}}};
  stage('benchforge_capture','/capture','Render and simulate the complete Qwen-authored SceneProgram on the Isaac Sim gRPC service. Use this production capture for formal acceptance after the offline first build and defect review. Supply layout.mode=reference, the original design_task_id and first_build_review_id, preserving the reviewed camera. Read the live catalog for explicit robot/world commands. With strict scene policy enabled, physical and per-view life acceptance is mandatory even for capture-only; inspect scene_admission.json and scene_acceptance.json. A captured frame is not completion. Failed acceptance cannot export and needs a revised complete program through capture/refine. Does not automatically revise your program or export a dataset.',{
    scene_program_path:{type:'string',description:'Required for authored overrides. Omit for an unchanged Three.js review bound by layout.'},name:{type:'string'},execution_mode:{type:'string',enum:['production','exploration'],description:'Use the configured production mode for formal Isaac acceptance.'},layout:layoutInput,
    capture_options:captureOptions});
  ctx.tools.register(defineTool({name:'benchforge_preview',description:'Compute placement bounds, support gaps and geometry advice from your SceneProgram without starting Isaac or a model. Use capture for actual images and physics.',parameters:{scene_program_path:{type:'string',required:true}},output,/** Execute the /preview operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>api('/preview',args,exec.signal)}));
  ctx.tools.register(defineTool({
    name:'benchforge_scene_preflight',
    description:'Batch-check a complete SceneProgram before capture or a repair submission. Pass the same layout and capture_options as capture. New production scenes must include the completed design_task_id. For revisions, also pass the same parent_task_id and source_revision as benchforge_refine. Saves all independent contract, asset, plan and geometry diagnostics, repair groups, skipped checks and an immutable input snapshot. Large reports show an incomplete overview; use returned json_pointer paths and offset/limit to read all issues with this tool, or detail=true for the full selected data. Combine related issues with existing native/visual evidence to repair them in one candidate. Warnings are hypotheses, not proof of collision or wrong pose; pending/skipped checks are not passes. Preserves input and hard requirements, starts no simulation or generation, and does not certify scene acceptance.',
    parameters:{
      scene_program_path:{type:'string',description:'Complete JSON for authored overrides. Omit for an unchanged Three.js review bound by layout.'},
      parent_task_id:{type:'string',description:'For a repair, use the same captured parent task ID as benchforge_refine.'},
      source_revision:{type:'integer',description:'Use the same source revision as benchforge_refine if selecting an earlier capture.'},
      layout:layoutInput,
      capture_options:captureOptions,
      ...reportViewParameters,
    },
    output:{...preflightOutput,render:(args,value)=>renderPreflight(args,value,config.reportMaxChars)},
    /** Declare that this read-only tool allows concurrent execution with other tools. */
    isConcurrencySafe:()=>true,
    /** Execute /scene-preflight operations through the unified service entry point, passing the cancellation signal for the current call. */
    execute:(args,exec)=>api('/scene-preflight',splitReportRequest(args).request,exec.signal),
  }));
  ctx.tools.register(defineTool({name:'benchforge_layout',description:"Write the scene name and description in English. Create and save the FLUX reference and S1 provenance for a new S2 scene. Use layout.defer_instance_analysis=true. Read the reference and build the scene freely with Three.js in benchforge_task_code. Request model assistance when needed.",parameters:{request_key:requestKey,name:{type:'string',required:true},description:{type:'string',required:true},plan_path:{type:'string',description:'Saved active S1 plan path returned by the planning tool. Assigned scene workers can omit it and use their host-bound plan and design.'},scene_design_id:{type:'string',description:'Exact ID from assessment.scenes.designs in the reviewed plan. Pair with plan_path.'},layout:layoutInput},output:runOutput,/** Execute the /layout operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>{
    const assignment = currentAccessScope()?.scene_assignment;
    const grants = assignment ? ctx.get('benchforgeAccess').get(exec.agent.id).grants : [];
    if ([args.name, args.description].some(value => !/[a-z]/i.test(value) || /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u.test(value)))
      throw new Error('Provide the scene name and description in English. Keep the original layout, scene ID and measurement requirements.');
    return submit('/layout',assignedLayoutPlan(args,assignment,grants),exec);
  }}));
  ctx.tools.register(defineTool({name:'benchforge_scene_evidence',description:"Read actual JSON, images and action traces, including failed attempts. For shared scenes always pass the exact task_id and integer revision (including 0) from the authorized selection. Omit file and workspace_id to list readable files. Use listed names only. For inline JSON use json_pointer relative to its root. For JSON over 512 KiB supply workspace_id. Use workspace_id to copy a file for task-code processing. Evidence is read-only; authority GT is excluded.",parameters:{task_id:{type:'string',required:true},revision:{type:'integer'},file:{type:'string'},workspace_id:{type:'string'},...reportViewParameters},output:{...taskOutput,/** Combine structured results with optional image attachments into tool output blocks. */ render:(args,value)=>renderEvidence(args,value,config.reportMaxChars)},/** Execute the /evidence operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:async(args,exec)=>{
    const value=await api('/evidence',splitReportRequest(args).request,exec.signal);
    if(value.image_path){
      const attachments=ctx.get('attachments');const llm=ctx.get('llm');
      const routed=exec.agent?.session.requestHeader()?.config;
      const provider=routed?.provider??exec.agent?.options.provider;const model=routed?.model??exec.agent?.options.model;
      if(!attachments||!llm||provider===undefined||model===undefined)throw Error('Image evidence needs the attachment service and a resolved vision route; copy to workspace_id for file processing.');
      const info=await llm.resolveModelInfo(provider,model,exec.signal);
      if(!info.inputModalities?.includes('image'))throw Error('Current model route does not declare image input; use JSON evidence or copy the image to workspace_id.');
      value.image=await saveSceneImage(attachments,value.image_path,exec.signal);
      delete value.image_path;
    }
    return value;
  }}));
  ctx.tools.register(defineTool({name:'benchforge_scene_catalog',description:"Discover tool capabilities, SceneProgram format and assets. Choose a section; query filters, item_id selects detail, next_offset continues. workspace_id copies all matches for task-code inspection. scene_schema fragments concatenate into the complete format.",parameters:{section:{type:'string',enum:['overview','contracts','scene_schema','native_assets','generated_assets','generation_tools','materials','environments','themes']},query:{type:'string'},item_id:{type:'string'},offset:{type:'integer'},limit:{type:'integer'},workspace_id:{type:'string'}},output,/** Execute the /catalog operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>api('/catalog',args,exec.signal)}));
  ctx.tools.register(defineTool({name:'benchforge_run',description:"Produce a scene and dataset from natural-language requirements or scene_program_path. Complete ScenePrograms can be submitted directly. For a new production scene, first run benchforge_layout and bind its completed design_task_id. Start from its registered assets and editable SceneProgram draft. Returns a durable run ID.",parameters:{request_key:requestKey,intents:{type:'array',required:true,items:{type:'object',additionalProperties:false,properties:{name:{type:'string',required:true},description:{type:'string',required:true},target_items:{type:'integer',description:'Number of dataset questions to export; this is not the scene entity count.'},layout:layoutInput,scene_program_path:programInput}}}},output:runOutput,/** Execute the /start operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>submit('/start',args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_asset',description:"Generate with diffusion, SAM3 and the configured reconstruction tool, reconstruct source_image, import source_mesh, or reuse a catalog asset_id. Inputs use registered source paths. Returns a durable run ID.",parameters:{request_key:requestKey,intent:{type:'object',required:true,additionalProperties:false,properties:{name:{type:'string',required:true},description:{type:'string',required:true},label:{type:'string',description:'Semantic subject for SAM3 segmentation and asset registration; defaults to name.'},source_image:{type:'string'},source_mask:{type:'string'},source_mesh:{type:'string'},source_gaussian:{type:'string'},asset_id:{type:'string'},seed:{type:'integer'},source_up_axis:{type:'string',enum:['Y','Z']},size_hint_m:{type:'array',items:{type:'number'}},subject_box:{type:'array',items:{type:'number'},description:'Pixel xyxy box selecting the subject.'},edit_reference:{type:'boolean'},remesh:{type:'boolean',description:'Use TRELLIS surface remeshing to repair a solid object with broken surfaces. Thin features can soften.'}}}},output:runOutput,/** Execute the /asset operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>submit('/asset',args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_extend',description:"Add objects to an accepted captured scene while retaining its existing entities and scene lineage. With strict scene policy, provide a complete scene_program_path that preserves all parent objects unchanged and includes the saved scene brief.",parameters:{request_key:requestKey,parent_task_id:{type:'string',required:true},name:{type:'string',required:true},description:{type:'string',required:true},target_items:{type:'integer',description:'Number of dataset questions to export; this is not the scene entity count.'},layout:layoutInput,scene_program_path:programInput},output:runOutput,/** Execute the /extend operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>submit('/extend',args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_retry',description:"Recover a failed stage without a new scene version. For a generation or layout stage use capture_mode=auto and reuse completed outputs. Reuse retained native requests and downloads after interruption; only confirmed terminal failures start a new attempt. Quality failures still require refine/capture.",parameters:{task_id:{type:'string',required:true},feedback:{type:'string',description:'Optional concrete scene repair guidance for a failed planning stage, up to 12000 characters.'},capture_mode:{type:'string',enum:['auto','resume','restart','review_only'],description:'auto resumes retained jobs. resume preserves their IDs and downloads. restart replaces terminal native jobs. review_only reassesses an eligible archived capture once under the updated acceptance policy, using its original images and physics.'}},output:taskOutput,/** Execute the /retry operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>submit('/retry',args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_scene_status',description:"Read a concise current stage, real failures, quality outcomes and evidence/receipt paths. run_id excludes .sceneN. Use detail=true when the full saved SceneProgram or task reports are needed; ordinary progress checks use the default summary. Lifecycle completion and scene quality are separate fields.",parameters:{run_id:{type:'string',required:true},detail:{type:'boolean'}},output:observationOutput,/** Retrieve collection evidence, save and return visible attachments based on the current model’s image input capabilities. */ execute:(args,exec)=>observation(args.detail?'/inspect':'/observe',args,exec.signal)}));
  ctx.tools.register(defineTool({name:'benchforge_wait',description:"Wait for a scene, layout or asset run. Scene captures are tracked automatically. Use background=true to register or recover tracking of a run in this conversation. The host resumes this session when the run finishes or tracking fails. Continue independent work or finish this turn while waiting. Synchronous waits are bounded at 1..60 seconds. Read benchforge_scene_status with detail=true for full saved reports.",parameters:{run_id:{type:'string',required:true},background:{type:'boolean',description:'Register or recover one background observer for this session/run; no repeated wait calls are needed.'},timeout_seconds:{type:'integer',description:'Synchronous wait only, 1..60 seconds.'}},output:observationOutput,/** Execute the /observe operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:async(args,exec)=>{
    const {background,...request}=args;
    if(background){
      const observedAfter = Date.now();
      const scoped = await observation('/observe',request,exec.signal);
      exec.signal.throwIfAborted();
      return tracking.wait(exec.agent,request.run_id,scoped,{observedAfter});
    }
    return observation('/wait',request,exec.signal);
  }}));
  ctx.tools.register(defineTool({name:'benchforge_scene_blocker',description:'Record a concrete external blocker or two consecutive captures with the same unresolved failure. Requires a settled task owned by this session, saved service evidence, the specific reason and the missing condition. This never approves failed scenes. Ordinary quality defects must first be repaired; a pending capture already has automatic tracking.',
    parameters:{run_id:{type:'string',required:true},kind:{type:'string',enum:['external','no_progress'],required:true},
      reason:{type:'string',required:true},missing_condition:{type:'string',required:true},evidence:{type:'array',items:{type:'string'},required:true}},
    output,/** Register manual blocking reasons for collection tasks, pausing automatic background continuation. */ execute:(args,exec)=>tracking.block(exec.agent,args)}));
  ctx.tools.register(defineTool({name:'benchforge_task_code',description:"Run Python inside this conversation's bubblewrap task workspace. For Three.js, write a project ES module and run subprocess with /run/benchforge-node /run/benchforge-threejs/render.mjs preview scene.js preview 768. The entry receives THREE, renderer and width and returns scene plus camera or cameras. Use compare with reference.png or publish to export scene artifacts. Use BENCHFORGE_WORKSPACE_ROOT for conversation-relative inputs and BENCHFORGE_TASK_OUTPUT_DIR for writable results in Python; the script is mounted separately from its source directory. Use action=submit for a long script (up to 3600 seconds); retries use the Host call identity, and an optional request_key also reuses work across separate tool calls. Submitted work returns a durable job_id and may be queued. The service dispatches queued work when a slot frees; use action=status while independent work continues. Use action=screen with evidence to check lightweight candidate JSONL before making attachments; optional run uses frozen templates and certified collections. A worker can pass plan with a workspace copy of its granted plan to screen planned candidates. For certified static projections and RGB-D samples pass only action=project, task_id, revision, views (1..16 distinct view indices) and object_ids (1..128 distinct IDs). Read a listed capture/view_N.json via scene evidence with json_pointer=/objects and copy object_id values. Screen takes only evidence, optional run or plan, offset and limit. Collisions keep replacements until formal admission. If results have has_more=true, use action=artifacts with call_id and next_cursor to list the next page.",parameters:{action:{type:'string',enum:['run','submit','status','artifacts','screen','project']},job_id:{type:'string'},task_id:{type:'string'},revision:{type:'integer'},views:{type:'array',items:{type:'integer'}},object_ids:{type:'array',items:{type:'string'}},request_key:requestKey,call_id:{type:'string',description:'Execution call_id for output pagination.'},cursor:{type:'string',description:'The previous artifact page next_cursor.'},limit:{type:'integer',description:'Artifact page size 1..200; screen page size 1..1000.'},evidence:{type:'string',description:'Candidate JSONL in this conversation for action=screen.'},run:{type:'string',description:'Optional owned pipeline run for frozen template and certified duplicate lookup.'},plan:{type:'string',description:'Optional workspace copy of the granted plan for screening draft templates. Omit run when using plan.'},offset:{type:'integer',description:'Screen line offset, default 0; continue with next_offset.'},workspace_id:{type:'string',description:'Writable tasks/<label>/work. Omit for a script saved under tasks/<label> to use that label, or use the Host default for inline code.'},code:{type:'string'},script_path:{type:'string',description:'Saved Python script inside this conversation, alternative to inline code.'},timeout_seconds:{type:'integer'}},output:{...output,render:(_args,value)=>[{type:'text',text:JSON.stringify({
    ...value, artifacts:(value.artifacts || []).map(({source_path,...artifact}) =>
      source_path===`${value.workspace_path}/${artifact.file}` ? artifact : {...artifact,source_path}),
    ...(value.workspace_path && value.call_id ? {artifact_path_base:value.workspace_path,receipt_path:`${value.workspace_path}/${value.call_id}.receipt.json`} : {})
  })}]},/** Execute the /task-code operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>{
    args = taskCodeArguments(args);
    if (args.action === 'submit') args = {...args, request_key:requestKeyFor(args,exec)};
    if (!['status','artifacts','screen','project'].includes(args.action) && args.workspace_id === undefined && currentAccessScope()?.scene_assignment)
      args = {...args, workspace_id: 'scene-preview'};
    return api('/task-code',args,exec.signal);
  }}));
  ctx.tools.register(defineTool({name:'benchforge_refine',description:"Revise a captured scene from feedback or a complete SceneProgram. Can change layout, objects, materials, lights, cameras and actions. A capture-only parent stays capture-only unless target_items is explicitly supplied; otherwise the parent data target is inherited. source_revision optionally selects an earlier capture; preserves the source and scene lineage.",parameters:{request_key:requestKey,parent_task_id:{type:'string',required:true},source_revision:{type:'integer',description:'Optional captured revision to refine; use evidence to choose an earlier capture when the latest planning attempt failed.'},name:{type:'string',required:true},description:{type:'string',required:true},target_items:{type:'integer',description:'Number of dataset questions to export; this is not the scene entity count.'},layout:layoutInput,scene_program_path:programInput,capture_options:captureOptions},output:taskRunOutput,/** Execute the /refine operation via the unified service entry point, passing the cancellation signal for the current invocation. */ execute:(args,exec)=>submit('/refine',args,exec)}));
  ctx.tools.register(defineTool({name:'benchforge_cancel',description:"Cancel this run, preserving its artifacts and shared services.",parameters:{run_id:{type:'string',required:true}},output:cancellationOutput,/** Return the managed job corresponding to the actual cancellation request. */ execute:async(args,exec)=>{
    const run_id = observationRunId(args.run_id);
    return {...await api('/cancel',{run_id},exec.signal),run_id};
  }}));
}
