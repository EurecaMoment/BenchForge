import {ToolExecutionPipeline, executeToolBatch} from '@deepseek-ai/dsh-tools/pipeline';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {defineTool} from '@deepseek-ai/dsh-tools';
import Schema from '@deepseek-ai/schemastery';
import {resolveToolName} from './identifiers.mjs';
import {rememberTool, stageSchemas} from './stage_tools.mjs';
import {residentInvocations} from './resident.mjs';
import {resolveReadArguments} from './workspace.mjs';
import {compactToolSchema, fullToolSchema, toolProjection, registerToolSchema, schemaToolName, timelineBounds} from './tool_schemas.mjs';

// Never quote the rejected payload. Large values can contain private evidence.
function objectHint(field, value) {
  let detail = '';
  if (typeof value === 'string') {
    try {
      JSON.parse(value);
      detail = ' Send the JSON object directly without string encoding.';
    } catch (error) {
      const position = error.message.match(/position (\d+)/)?.[1];
      detail = position ? ' Invalid JSON at character offset ' + position + '.' : ' Check JSON syntax and closing delimiters.';
    }
  }
  const form = field === 'bindings'
    ? ' For long control pairs, save {changed,invariant} in a workspace JSON file and pass bindings.question_quality_controls={item_id:{path}}. Keep recovery separate.' : '';
  return 'Set ' + field + ' to a JSON object.' + detail + form;
}

function timelineHint(tasks) {
  const issues = [];
  for (const [index, task] of (Array.isArray(tasks) ? tasks : []).entries()) {
    for (const [field, max] of Object.entries(timelineBounds)) {
      const value = task?.[field];
      if (typeof value === 'string' && value.trim().length > max)
        issues.push('tasks[' + index + '].' + field + ' ' + value.trim().length + '/' + max);
    }
    if (issues.length >= 6) break;
  }
  return 'Shorten ' + (issues.length ? issues.join(', ') : 'the reported field') +
    '. Put the full evidence in details (up to 4000 characters) or a separate file. Keep note brief.';
}

// Give a next action only for a recognized contract failure. The native error
// and its code remain authoritative. Never retry a state-changing call here.
function correctionFor(exec, result, tools) {
  if (!result.isError || exec.signal?.aborted) return;
  const message = result.content?.find(block => block.type === 'text')?.text || '';
  const name = exec.name;
  if (result.error?.info?.code === 'UNKNOWN_TOOL') {
    const child = exec.agent?.session?.header?.origin === 'subagent';
    if (!child && exec.agent?.session?.header?.agentPreset === 'benchforge' && name === 'ask_user_question')
      return 'Use the current production receipt to choose an authorized action. Keep the user contract and permissions. Report an unmet prerequisite if all eligible actions are blocked.';
    return 'This tool is unavailable for the current step. Check the current tool list before retrying. ' +
      (child ? 'Use your granted snapshots and local tools. Return parent-owned actions to the parent.' :
        'Use an admitted tool or refresh the current run status. Never guess an alternative tool name.');
  }
  if (name === 'timeline_tasks') {
    if (/needs a note|needs a reason|\\.notes.*not a declared property/i.test(message))
      return 'Include note (singular) explaining each changed task. Use timeline_read for the current task state.';
    if (/derives progress and status/i.test(message))
      return 'The batch was rejected. Resend the whole tree. Omit status, done and remaining on every parent row. Include those fields only on leaves.';
    if (/missing required property "tasks\[\d+\]\.id"/i.test(message))
      return 'Every row needs id. Use timeline_read to copy existing task IDs. For a new row supply both id and title.';
    if (/Unknown parent/i.test(message))
      return 'Use an existing task ID as parent. Omit parent for a new root. The tree ID is a separate field.';
    if (/too big|too long/i.test(message)) return timelineHint(exec.arguments?.tasks);
    if (/"path"\s*:\s*\[\s*"title"\s*\]/.test(message) && /invalid_type/.test(message))
      return 'The batch was rejected. Check existing task IDs with timeline_read. Include a title of 1 to 120 characters for each new task. For updates reuse the exact existing ID.';
  }
  const field = message.match(/invalid arguments: "(bindings|request)" must be an object/i)?.[1];
  if (field && name.startsWith('benchforge_')) return objectHint(field, exec.arguments?.[field]);
  if (name === 'benchforge_isaac_sim' && /Provide routes with stable|Provide discover=true|Unexpected retained camera list fields|candidates and batch_size/i.test(message))
    return 'Use action=capture_views with request={task_id,revision,cameras:[{position,target}]} for stills. ' +
      'For routes invoke benchforge.prepare_trajectory_batch with request={routes:[{request_id,plan_path}]} or copy completion.dispatch_batch.request. ' +
      'In navigation_preview use discover=true, template_id, batch_size 1..4 and 1..8 candidates with task_id, integer revision and optional exclude_targets. Use validate_only only with routes.';
  if (name === 'benchforge_pipeline_catalog' && /section.*must be one of/i.test(message)) {
    const choices = tools.executable(name, exec.agent, exec.toolSet)?.parameters?.properties?.section?.enum;
    if (choices?.length) return 'Select one exact section from ' + choices.join(', ') + '.';
  }
  if (/Native job is not registered to this session and simulator endpoint/i.test(message))
    return 'Recover the job in its submitting session on its original simulator endpoint. Use the resume arguments from that receipt. Do not resubmit the job.';
  if (/No trusted pipeline state exists for this run/i.test(message))
    return 'Read the last accepted plan and pipeline receipt for this conversation. Copy that run reference exactly before submitting further bindings.';
  if (name === 'benchforge_scene_evidence' && /JSON pointer/i.test(message))
    return 'Keep the task_id, revision and file. Omit json_pointer to inspect the available root keys, then use an exact listed pointer.';
  if (/outside this execution.s readable roots/i.test(message) && /dsh-spill-/.test(exec.arguments?.file_path || ''))
    return 'Copy the exact spill path from the current tool result. Never construct a spill filename. For a workflow guide request its section directly.';
  if (/outside this execution.s readable roots/i.test(message))
    return 'Use a workspace-relative path or an explicit granted input snapshot. Ask the parent agent to supply missing inputFiles through benchforge_prepare.';
}

export const name = 'benchforge-invocation';
export const inject = ['tools'];
export const Config = Schema.object({workflowGuide: Schema.dict(Schema.string())});

/** Normalize references before native validation, policy, scheduling and dispatch. */
export class BenchForgeExecutor {
  sections = [{name: 'benchforge-invocation', order: 510, text:
    'Use declared tool names. For off-stage tools, consult benchforge_tool_schema by name to include them this stage. ' +
    'Internal operation IDs are not tool names. ' +
    'BenchForge workspace parameters are bound by the host to this conversation; omit them. ' +
    'For read_image/read, prefer paths relative to the current working directory (tasks/... or operations/...). ' +
    'Copy filenames from actual tool receipts or listings. A native child starts in its own directory. ' +
    'Use benchforge_prepare with explicit inputFiles for parent data. Reuse job handles within their originating session. ' +
    'For pending jobs use returned wait/resume arguments, not shell sleep loops. On rejection check the indicated contract before retrying.'}];

  /** Wrap the native tool execution pipeline to populate the session workspace and resolve compatible names and file references before native validation. */
  constructor(ctx, owner) {
    this.owner = owner;
    this.focus = () => owner && ctx.get('benchforgeSessions')?.focusTools?.(owner);
    // The last result may resume after the registering host was retired.
    // Retain the same registry as the native pipeline for the admitted batch.
    const tools = ctx.tools;
    const native = new ToolExecutionPipeline(ctx);
    const corrections = new WeakMap();
    /** Parse current executable tool names and bind the workspace parameter of BenchForge tools to the current session directory. */
    const identity = input => {
      const name = resolveToolName(tools, input);
      const tool = tools.executable(name, input.agent, input.toolSet);
      const cwd = input.agent?.session?.header?.cwd, args = input.arguments;
      const bound = name.startsWith('benchforge_') && tool?.parameters?.properties?.workspace?.type === 'string' &&
        cwd && args && typeof args === 'object' && !Array.isArray(args) &&
        (args.workspace === undefined || typeof args.workspace === 'string');
      return {...input, name, arguments: bound && args.workspace !== cwd ? {...args, workspace: cwd} : args};
    };
    this.pipeline = {
      /** Query the native execution mode after completing tool name and workspace binding. */
      executionMode: input => native.executionMode(identity(input)),
      /** Normalize readable file parameters before calling the native preparation flow, and record explicit parameter corrections that need to be fed back to the model. */
      prepare: async input => {
        const resolved = identity(input);
        if (!input.signal.aborted && tools.executable(resolved.name, input.agent, input.toolSet)) {
          try {
            resolved.arguments = await resolveReadArguments(resolved.name, resolved.arguments,
              input.agent?.session?.header?.cwd, input.signal, input.agent, ctx.get('benchforgeAccess'));
          } catch {
            // Keep native cancellation and filesystem diagnostics authoritative;
            // reference inspection must not fail an otherwise settleable batch.
          }
        }
        let timelineCorrection;
        if (resolved.name === 'timeline_tasks' && Array.isArray(resolved.arguments?.tasks)) {
          const tool = tools.executable(resolved.name, input.agent, input.toolSet);
          const properties = tool?.parameters?.properties?.tasks?.items?.properties;
          const statuses = properties?.status?.enum || [];
          const tasks = resolved.arguments.tasks;
          const parents = new Set(tasks.filter(task => typeof task?.parent === 'string' &&
            task.parent !== task.id && task.status !== 'retired').map(task => task.parent));
          const aliases = statuses.includes('active') && !statuses.includes('in_progress');
          const notices = new Set();
          const patches = tasks.map(task => {
            if (!task) return task;
            // Timeline computes group measures from the submitted children.
            // Keep the group structure, leaf updates and explicit retirement.
            if (properties?.parent && parents.has(task.id) && ['pending','active','in_progress','done'].includes(task.status)
                && !task.subtree && !Object.hasOwn(task, 'remaining') && !Object.hasOwn(task, 'done')) {
              const {status, ...group} = task;
              notices.add('Timeline derives group status from children. Update status on leaves only.');
              return group;
            }
            if (aliases && task.status === 'in_progress') {
              notices.add('Timeline uses active for in_progress. Use active on the next leaf update.');
              return {...task,status:'active'};
            }
            return task;
          });
          if (notices.size) {
            resolved.arguments = {...resolved.arguments, tasks:patches};
            timelineCorrection = [...notices].join(' ');
          }
        }
        const prepared = await native.prepare(resolved);
        if (timelineCorrection) {
          corrections.set(prepared.exec, {
            requested: {name:input.name, arguments:{'tasks[].status':'explicit'}},
            resolved: {name:resolved.name, arguments:{'tasks[].status':'leaf updates'}},
            timelineCorrection,
          });
          return prepared;
        }
        if (resolved.name !== input.name || resolved.arguments !== input.arguments) {
          const changed = Object.keys(resolved.arguments || {}).filter(key =>
            resolved.arguments[key] !== input.arguments?.[key]);
          corrections.set(prepared.exec, {
            requested: {name: input.name, arguments: Object.fromEntries(changed
              .filter(key => input.arguments?.[key] !== undefined).map(key => [key, input.arguments[key]]))},
            resolved: {name: resolved.name, arguments: Object.fromEntries(changed.map(key => [key, resolved.arguments[key]]))},
          });
        }
        return prepared;
      },
      /** Dispatch prepared calls to the native pipeline, preserving its policies and cancellation handling. */
      dispatch: exec => native.dispatch(exec),
      /** Complete native tool settlement first, then attach feedback to explicit inputs requiring correction. */
      complete: async (exec, outcome) => {
        let result = await native.complete(exec, outcome);
        if (!result.isError) {
          const name = exec.name === schemaToolName ? exec.arguments?.name : exec.name;
          if (typeof name === 'string') {
            const resolved = resolveToolName(tools, {...exec, name});
            if (tools.executable(resolved, exec.agent, exec.toolSet)) rememberTool(exec.agent, resolved);
          }
        }
        const hint = correctionFor(exec, result, tools);
        if (hint) {
          const message = createUserMessage({source:{kind:'benchforge/invocation', form:'notice'},
            content:[{type:'text', text:hint}]});
          result = {...result, additionalContexts:[...result.additionalContexts || [], message]};
        }
        const correction = corrections.get(exec);
        if (!correction) return result;
        corrections.delete(exec);
        const text = correction.timelineCorrection ?? 'BenchForge resolved this invocation before native validation: ' +
          JSON.stringify(correction) +
          '. Use the registered tool spelling, omit workspace and copy any granted snapshot path exactly.';
        // An omitted context-owned workspace is routine and needs no extra model
        // message. Explicit misspellings receive feedback after the real result.
        const feedback = inputCorrection(correction);
        const notice = createUserMessage({source: {kind: 'benchforge/invocation', form: 'notice'},
          content: [{type: 'text', text}]});
        return {...result, meta: {...result.meta, benchforgeInvocation: correction},
          additionalContexts: [...result.additionalContexts || [], ...(feedback ? [notice] : [])]};
      },
    };
  }

  /** Project a stage-specific menu from the currently authorized roster. */
  describe(tools) {
    this.focus();
    return {schemas: stageSchemas(this.owner, tools, tool => tool.name.startsWith('benchforge_')
      ? structuredClone(toolProjection(tool).compact) : compactToolSchema(fullToolSchema(tool)))};
  }

  /** Execute tool batches along the wrapped native pipeline, using a unified batch concurrency limit. */
  execute(input) {
    return executeToolBatch(input, this.pipeline, () => 10);
  }
}

/** Distinguish between explicit model input corrections and normal host workspace injection; determine if additional feedback is needed. */
function inputCorrection({requested, resolved}) {
  return requested.name !== resolved.name || Object.keys(requested.arguments).length > 0 ||
    Object.keys(resolved.arguments).some(key => key !== 'workspace');
}

// DSH retains an immutable preset generation for a running conversation and
// its native children. Update only the invocation adapter of legacy leases.
// The scoped registration belongs to the agent and survives a host reload.

export function refreshResidentInvocation(agent, ctx) {
  const tools = agent.ctx?.get?.('tools');
  const schemaTool = tools?.get?.(schemaToolName, agent);
  if (!schemaTool || agent.session.header.agentPreset !== 'benchforge') return;
  const binding = residentInvocations.get(agent);
  if (binding) {
    if (binding.host !== ctx) {
      binding.executor = new BenchForgeExecutor(ctx, agent);
      binding.host = ctx;
    }
    return;
  }
  const lease = {host: ctx, executor: new BenchForgeExecutor(ctx, agent)};
  tools.setExecutor({
    sections: lease.executor.sections,
    describe: definitions => lease.executor.describe(definitions),
    execute: input => lease.executor.execute(input),
  });
  residentInvocations.set(agent, lease);
}

/** Install the BenchForge executor into the tool service of the current scope. */
export function apply(ctx, {workflowGuide} = {}) {
  registerToolSchema(ctx);
  if (workflowGuide?.full) {
    ctx.tools.register(defineTool({
      name: 'benchforge_workflow_guide',
      description: 'Read the detailed BenchForge production instructions for one stage or parallel work.',
      parameters: {section: {type: 'string', enum: Object.keys(workflowGuide), required: true}},
      output: {schema: {type: 'string'}, render: (_, value) => [{type: 'text', text: value}]},
      execute: ({section}) => workflowGuide[section],
    }));
  }
  ctx.tools.setExecutor(new BenchForgeExecutor(ctx));
}
