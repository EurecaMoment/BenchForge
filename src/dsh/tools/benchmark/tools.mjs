import {assignedReviewItem} from '../../host/quality_review_play.mjs';
import {currentAccessScope} from '../../access/context.mjs';
import {createTemplateReviewRuntime, attachScopedQualityReviewQueue} from './review_runtime.mjs';
import {Config, inject as pythonServices, registerPythonTools} from '../../host/python_tools.mjs';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {candidateKeyHelp, designPathHelp} from './template_prompts.mjs';
import {definitions, schemas} from './contracts.mjs';
import {createPreparationHandler} from './preparation.mjs';
import {createDeliveryFileReview} from './delivery/delivery_files.mjs';

const reviewAction = {oneOf: [
  {type: 'object', additionalProperties: true},
  {type: 'string'},
]};

function actionSequence(actions) {
  return actions.map(action => {
    if (typeof action !== 'string') return action;
    if (!action.trim()) throw new Error('Provide a nonempty action name');
    return {action};
  });
}

export {Config};
export const inject = [...pythonServices, 'benchforgeSessions', 'benchforgeAccess', 'agents'];
export const name = 'benchmark-workflows-tools';

/** Register evaluation production Python tools, native preparation delegation entries, and delivery file reviews at the end of turns. */
export async function apply(ctx, config) {
  const lifetime = await registerPythonTools(ctx, config, {definitions, schemas, module: 'server.cli'});
  if (lifetime.aborted) return;
  const output = {schema: {type: 'object', additionalProperties: true},
    /** Convert structured results of preparation operations into text tool output. */
    render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]};
  const {review, verifyTemplate} = createTemplateReviewRuntime(ctx, config,
    workspace => ctx.benchforgeSessions.preparation(workspace));
  const startReviewQueue = ctx.get('benchforgeQualityReviewQueue') ||
    attachScopedQualityReviewQueue(ctx, config, review);
  ctx.tools.register(defineTool({
    name: 'benchforge_template_review',
    description: 'Template authoring and independent review. In operator programs each args entry is a single-key JSON object ' +
      'such as {"role":"camera"} or {"step":"distance"}. Template status needs candidate_key and round. ' +
      'For delivery use quality_status alone to read the automatic review queue. ' +
      'Individual quality_start, quality_submit and quality_auto require dataset and item_id from S4.',
    parameters: {
      action: {type: 'string', required: true, enum: ['guide', 'design', 'preview', 'start', 'status', 'admit', 'quality_status', 'quality_start', 'quality_submit', 'quality_auto']},
      dataset: {type: 'string', description: 'Item quality only. S4 dataset directory from the completed templates.produce result.'},
      item_id: {type: 'string', description: 'Item quality only. S4 item ID.'},
      omit: {type: 'integer', description: 'Item quality only. Zero-based public evidence entry to withhold (attachment or declared context fact). Omit this field for full blind review.'},
      candidate_key: {type: 'string', description: candidateKeyHelp},
      round: {type: 'string', enum: ['blind', 'contract', 'holdout']},
      public_items: {type: 'array', items: {type: 'object', additionalProperties: false, properties: {
        item_id: {type: 'string', required: true}, question: {type: 'string', required: true},
        options: {type: 'array', required: true, items: {type: 'string'}},
        attachments: {type: 'array', required: true, items: {type: 'object', additionalProperties: false, properties: {
          label: {type: 'string', required: true}, file: {type: 'string', required: true},
        }}},
      }}},
      design: {type: 'string', description: designPathHelp},
      evidence: {type: 'string', description: 'Preview, review start and admission. Workspace JSONL binds each case to the proposed version and accepted native evidence.'},
      cases: {type: 'object', additionalProperties: false, properties: {
        boundary: {type: 'string', required: true}, control: {type: 'string', required: true},
        changed: {type: 'string', required: true}, invariant: {type: 'string', required: true},
      }},
      tolerance: {type: 'object', additionalProperties: false, properties: {
        absolute: {type: 'number', required: true}, relative: {type: 'number', required: true},
      }, description: 'Numeric templates only. Frozen production scoring tolerance.'},
      episode_controls: {type: 'object', additionalProperties: false, properties: Object.fromEntries(
        ['success', 'failure', 'wrong_order'].map(key => [key, {type: 'array', required: true,
          items: {type: 'object', additionalProperties: true}}])),
        description: 'Closed-loop review. Three replayable action lists for the control case.'},
      retained_episode_controls: {type: 'object', additionalProperties: false, properties: Object.fromEntries(
        ['success', 'failure', 'wrong_order', 'changed', 'invariant'].map(key => [key, {type: 'string', required: true}])),
        description: 'Retained closed-loop review. Native execution receipt IDs bound to their matching case.'},
      private_contract: {type: 'string', description: 'Contract review only. Workspace file containing task protocol, private truth and executed replay evidence.'},
    },
    output,
    execute: async (args, execution) => {
      const result = await review(args, execution);
      if (args.action === 'quality_start' || args.action === 'quality_auto') startReviewQueue(execution.agent);
      return result;
    },
  }));
  ctx.tools.register(defineTool({
    name: 'benchforge_template_play',
    description: 'Independent closed-loop template review. Apply a structured action prefix to the sealed case and receive the actual public observation.',
    parameters: {
      token: {type: 'string', description: 'For a single assigned delivery review, omit token or pass "assigned". For multi-case template review, supply the exact frozen episode token.'},
      actions: {type: 'array', required: true, items: reviewAction,
        description: 'Use action objects. A bare action name is shorthand for {"action":name}. For a supported public search use actions=[{"public_search":query}].'},
      prefixes: {type: 'array', items: {type: 'array', items: reviewAction},
        description: 'With actions=[], give 1–32 independent lists of symbolic actions, e.g. [["north"],["east","north"]]. Unavailable for a retained physical session.'},
      execution_id: {type: 'string', description: 'Use the native execution ID returned by this review token.'},
      step_index: {type: 'integer', description: 'Native action index, or decision_index for a high-level skill.'},
      expected_state_version: {type: 'integer', description: 'state_version from the preceding native observation.'},
      answers: {type: 'object', additionalProperties: true, description: 'Long-horizon terminal question IDs mapped to typed answers. Submit with actions=[].'},
    },
    output: {...output, render: (_args, value) => {
      const {observation_image: image, ...record} = value;
      return [{type: 'text', text: JSON.stringify(record)}, ...(image ? [{type: 'image', attachment: image}] : [])];
    }},
    execute: async (args, {agent, signal}) => {
      const header = agent?.session?.header;
      if (!header?.cwd || header.id !== agent.id || header.origin !== 'subagent') {
        throw new Error('Episode review is available only in an independent review session');
      }
      const request = {...args, actions: actionSequence(args.actions)};
      if (args.prefixes) request.prefixes = args.prefixes.map(actionSequence);
      if (args.token === undefined || args.token === 'assigned') {
        const scope = currentAccessScope();
        if (scope?.session_id !== agent.id || scope.root_path !== header.cwd) {
          throw new Error('Review scope differs from the current assigned child');
        }
        const {episode} = await assignedReviewItem(ctx.get('benchforgeAccess'), agent);
        if (typeof episode !== 'string') throw new Error('This frozen review item has no interactive episode');
        request.token = episode;
      }
      const result = await verifyTemplate('play', header.cwd, request, signal);
      const encoded = result.observation?.image_png_base64;
      if (!encoded) return result;
      const attachments = ctx.get('attachments');
      if (!attachments) throw new Error('Native review observation requires the mounted image attachment service');
      const image = await attachments.saveImage({data: Buffer.from(encoded, 'base64'),
        mediaType: 'image/png', name: 'interaction-observation.png'});
      const {image_png_base64, ...observation} = result.observation;
      return {...result, observation, observation_image: image};
    },
  }));
  ctx.on('agent/turn-stopping',createDeliveryFileReview({createMessage:createUserMessage}));
  ctx.tools.register(defineTool({name:'benchforge_prepare',description:'Start independent scene designs, annotation scripts or question shards in native child sessions. For S2, establish the original pipeline runner first and inspect its managed scene batch before requesting extra preparation. Give each independent scene one task. The Host scales parallel children up to the conversation limit of eight, shared by batches in this conversation. Other conversations have their own capacity. Startup binds the parent plan, preserves the model route, selects a supported reasoning effort and returns a startup receipt. After a child reports back, use action=status with the same batch_key to receive its draft files in the parent workspace. Scene assignments retain their original formal owner through capture and acceptance. Status includes authorized scene_progress for tracking native jobs. Other preparation returns drafts for parent merging. Use action=deficits with the saved plan_path and run after S3 preflight to dispatch one independent worker per deficient template. The Host reuses its persisted preparation queue and exact accepted evidence references. Optional input_files grants existing authoring scripts or dependencies. Use pause/resume for explicit continuation control.',parameters:{
    action:{type:'string',enum:['start','deficits','status','append_inputs','pause','resume'],description:'Start or inspect a batch, append inputs, or pause/resume automatic continuation of an assigned scene owner.'},
    child_id:{type:'string',description:'Existing assigned child for append_inputs, pause or resume.'},
    input_files:{type:'array',items:{type:'string'},description:'Parent-owned files or dependency directories to snapshot for append_inputs or deficit workers.'},
    run:{type:'string',description:'For deficits, the existing S3 runner directory. Defaults to the saved plan managed runner.'},
    workspace:{type:'string',description:'Required for start. Absolute managed workspace of the current parent.'},
    plan_path:{type:'string',description:'Required for start. For deficits supply the saved parent plan or omit to resolve the active plan.'},
    batch_key:{type:'string',description:'Stable batch identity for start/status. Deficits derives one from the existing runner report when omitted; reuse the returned key on retry or status.'},
    tasks:{type:'array',description:'Required for start. Provide a distinct parent handoff directory for each task.',items:{type:'object',additionalProperties:false,properties:{
      key:{type:'string',required:true},label:{type:'string',required:true},
      scene_design_id:{type:'string',description:'Frozen S1 design ID for a scene assignment. Matching task keys also bind automatically. Reuses the existing owner for the same plan family and design.'},
      question_step:{type:'string',description:'For a production question shard, bind this child to the saved templates.produce step ID and its frozen generator/scorer dependencies.'},
      prompt:{type:'string',required:true,description:'Self-contained goal, frozen inputs, requirements and deliverables.'},
      outputDirectory:{type:'string',required:true,description:'Dedicated parent draft directory under tasks/ or synthesis/. The Host creates it when missing and copies the child’s declared deliverables here.'},
      inputFiles:{type:'array',items:{type:'string'},description:'Explicit parent workspace files or directories the Host snapshots as read-only inputs for this child.'},
      provider:{type:'string',description:'Optional exact provider requested for this child. Supply with model.'},
      model:{type:'string',description:'Optional exact model requested for this child. Supply with provider.'},
      reasoning_effort:{type:'string',description:'Optional exact supported reasoning effort for the selected child model.'},
    }}},
  },output:{...output,render:(_args,value)=>[{type:'text',text:JSON.stringify({
    ...value, ...(value.batchKey ? {batch_key:value.batchKey} : {}),
    tasks:(value.tasks || []).map(({inputFiles,inputSnapshots,reasoningSelection,...task}) => task),
    ...(value.recordPath ? {assignment_details_in:value.recordPath} : {})
  })}]},execute:createPreparationHandler(workspace =>
    ctx.benchforgeSessions.preparation(workspace), session => ctx.benchforgeSessions.activePreparationPlan?.(session))}));
}
