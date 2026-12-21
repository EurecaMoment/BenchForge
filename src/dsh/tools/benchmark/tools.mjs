import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {currentAccessScope} from '../../access/context.mjs';
import {databaseEnvironment} from '../../host/database_environment.mjs';
import {loadServiceConfig, signAccessScope} from '../scene/service_client.mjs';
import {Config, inject as pythonServices, invoke, registerPythonTools} from '../../host/python_tools.mjs';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {definitions, schemas} from './contracts.mjs';
import {createTemplateReview} from './template_review.mjs';
import {openEpisode, sealEpisode} from './template_episode_packet.mjs';
import {createPreparationHandler} from './preparation.mjs';
import {createDeliveryFileReview} from './delivery/delivery_files.mjs';

export {Config};
export const inject = [...pythonServices, 'benchforgeSessions'];
export const name = 'benchmark-workflows-tools';

/** 注册评测生产 Python 工具、原生准备委派入口和轮次结束时的交付文件复核。 */
export async function apply(ctx, config) {
  await registerPythonTools(ctx, config, {definitions, schemas, module: 'server.cli'});
  const output = {schema: {type: 'object', additionalProperties: true},
    /** 将准备操作的结构化结果转换为文本工具输出。 */
    render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]};
  const verifyTemplate = async (action, workspace, request, signal) => {
    const scope = currentAccessScope();
    if (!scope || !config.serviceConfig) throw new Error('Candidate admission needs the trusted BenchForge service');
    const launch = launchEnvironmentOf(ctx);
    const environment = {...config.environment, ...await databaseEnvironment(config.serviceConfig, launch, config.environment)};
    const access = await loadServiceConfig(config.serviceConfig, {
      getEnvironmentValue: key => environment[key] ?? launch.get(key)?.value,
    });
    const call = (operation, input, callScope = scope) => invoke(ctx.subprocess, config.python || 'python3', callScope.root_path || workspace, null, operation, input, signal, {
      ...config, module: 'pipelines.benchmark.execution.template_review',
      environment: {...environment, BENCHFORGE_SERVICE_CONFIG: config.serviceConfig,
        BENCHFORGE_ISAAC_CPU_PYTHON: config.environment?.BENCHFORGE_ISAAC_CPU_PYTHON
          ?? launch.get('BENCHFORGE_ISAAC_CPU_PYTHON')?.value ?? '',
        BENCHFORGE_ACCESS_TICKET: signAccessScope(operation === 'admit' ? {
          ...callScope, template_review: {
            candidate_key: input.candidate_key, reviewers: input.reviewers,
          },
        } : callScope, access.operatorToken),
        BENCHFORGE_ACCESS_KEY: access.operatorToken},
    });
    if (action === 'packets') {
      const preview = await call('preview', {...request, packets: true});
      return Object.fromEntries(Object.entries(preview.items).map(([id, packet]) => [id, {
        case_binding: packet.case_binding,
        ...(packet.template ? {episode: sealEpisode(packet, access.operatorToken, scope)} : {}),
      }]));
    }
    if (action === 'quality_item') {
      const {_episode_packet: episode, ...publicPacket} = await call(action, request);
      return {...publicPacket,
        ...(episode ? {_episode_token: sealEpisode(episode, access.operatorToken, scope)} : {})};
    }
    if (action === 'play') {
      const packet = openEpisode(request.token, access.operatorToken, scope);
      const reviewScope = packet.retained_interaction ? packet.review_scope : null;
      if (reviewScope && (reviewScope.host_id !== scope.host_id || reviewScope.owner_id !== scope.owner_id
          || !packet.execution_id?.startsWith('quality-review-'))) {
        throw new Error('Native review delegation does not match this Host and owner');
      }
      return call('play', {packet, actions: request.actions, execution_id: request.execution_id,
        step_index: request.step_index, expected_state_version: request.expected_state_version,
        answers: request.answers}, reviewScope || scope);
    }
    return call(action, request);
  };
  ctx.tools.register(defineTool({
    name: 'benchforge_template_review',
    description: 'Get BenchForge template authoring instructions or start and collect an isolated review of a candidate revision.',
    parameters: {
      action: {type: 'string', required: true, enum: ['guide', 'design', 'preview', 'start', 'status', 'admit', 'quality_start', 'quality_submit']},
      dataset: {type: 'string', description: 'Item quality only. S4 dataset directory from the completed templates.produce result.'},
      item_id: {type: 'string', description: 'Item quality only. S4 item ID.'},
      omit: {type: 'integer', description: 'Item quality only. Zero-based public evidence entry to withhold (attachment or declared context fact). Omit this field for full blind review.'},
      candidate_key: {type: 'string', description: 'Stable identity of the candidate revision.'},
      round: {type: 'string', enum: ['blind', 'contract', 'holdout']},
      public_items: {type: 'array', items: {type: 'object', additionalProperties: false, properties: {
        item_id: {type: 'string', required: true}, question: {type: 'string', required: true},
        options: {type: 'array', required: true, items: {type: 'string'}},
        attachments: {type: 'array', required: true, items: {type: 'object', additionalProperties: false, properties: {
          label: {type: 'string', required: true}, file: {type: 'string', required: true},
        }}},
      }}},
      design: {type: 'string', description: 'Design or contract review. Workspace candidate design JSON path.'},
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
      private_contract: {type: 'string', description: 'Contract review only. Workspace file containing task protocol, private truth and executed replay evidence.'},
    },
    output,
    execute: createTemplateReview(workspace => ctx.benchforgeSessions.preparation(workspace),
      verifyTemplate),
  }));
  ctx.tools.register(defineTool({
    name: 'benchforge_template_play',
    description: 'Independent closed-loop template review. Apply a structured action prefix to the sealed case and receive the actual public observation.',
    parameters: {
      token: {type: 'string', required: true, description: 'Opaque episode token from the frozen review item.'},
      actions: {type: 'array', required: true, items: {type: 'object', additionalProperties: true}},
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
      const result = await verifyTemplate('play', header.cwd, args, signal);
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
  ctx.tools.register(defineTool({name:'benchforge_prepare',description:'Start independent scene designs, annotation scripts or question shards in native child sessions. For S2, establish the original pipeline runner first and inspect its managed scene batch before requesting extra preparation. Give each independent scene one task. The Host scales parallel children from the number of tasks up to its shared preparation limit, while other batches use the remaining capacity. Startup binds the parent plan, preserves the model route, selects a supported reasoning effort and returns a startup receipt. After a child reports back, use action=status with the same batch_key to receive its draft files in the parent workspace. Scene assignments retain their original formal owner through capture and acceptance. Status includes authorized scene_progress for tracking native jobs. Other preparation returns drafts for parent merging. Use pause/resume for explicit continuation control.',parameters:{
    action:{type:'string',enum:['start','status','append_inputs','pause','resume'],description:'Start or inspect a batch, append inputs, or pause/resume automatic continuation of an assigned scene owner.'},
    child_id:{type:'string',description:'Existing assigned child for append_inputs, pause or resume.'},
    input_files:{type:'array',items:{type:'string'},description:'Parent-owned files to snapshot for append_inputs.'},
    workspace:{type:'string',description:'Required for start. Absolute managed workspace of the current parent.'},
    plan_path:{type:'string',description:'Required for start. Saved plan associated with the current parent conversation.'},
    batch_key:{type:'string',required:true,description:'Stable identity for this exact preparation batch; reuse on retry or status.'},
    tasks:{type:'array',description:'Required for start. Create each distinct parent handoff directory first.',items:{type:'object',additionalProperties:false,properties:{
      key:{type:'string',required:true},label:{type:'string',required:true},
      scene_design_id:{type:'string',description:'Frozen S1 design ID for a scene assignment. Matching task keys also bind automatically. Reuses the existing owner for the same plan family and design.'},
      question_step:{type:'string',description:'For a production question shard, bind this child to the saved templates.produce step ID and its frozen generator/scorer dependencies.'},
      prompt:{type:'string',required:true,description:'Self-contained goal, frozen inputs, requirements and deliverables.'},
      outputDirectory:{type:'string',required:true,description:'Existing parent handoff directory. The child writes in its own workspace; the Host copies its declared deliverables here.'},
      inputFiles:{type:'array',items:{type:'string'},description:'Explicit parent workspace files or directories the Host snapshots as read-only inputs for this child.'},
      provider:{type:'string',description:'Optional exact provider requested for this child. Supply with model.'},
      model:{type:'string',description:'Optional exact model requested for this child. Supply with provider.'},
      reasoning_effort:{type:'string',description:'Optional exact supported reasoning effort for the selected child model.'},
    }}},
  },output:{...output,render:(_args,value)=>[{type:'text',text:JSON.stringify({
    ...value, tasks:(value.tasks || []).map(({inputFiles,inputSnapshots,reasoningSelection,...task}) => task),
    ...(value.recordPath ? {assignment_details_in:value.recordPath} : {})
  })}]},execute:createPreparationHandler(workspace =>
    ctx.benchforgeSessions.preparation(workspace))}));
}
