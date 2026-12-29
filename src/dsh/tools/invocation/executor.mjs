import {ToolExecutionPipeline, executeToolBatch} from '@deepseek-ai/dsh-tools/pipeline';
import {createUserMessage} from '@deepseek-ai/dsh-llm';
import {defineTool} from '@deepseek-ai/dsh-tools';
import Schema from '@deepseek-ai/schemastery';
import {resolveToolName} from './identifiers.mjs';
import {resolveReadArguments} from './workspace.mjs';
import {compactToolSchema, fullToolSchema, invocationContract, registerToolSchema, schemaToolName} from './tool_schemas.mjs';

// Give a next action only for a recognized contract failure. The native error
// and its code remain authoritative. Never retry a state-changing call here.
function correctionFor(exec, result, tools) {
  if (!result.isError || exec.signal?.aborted) return;
  const message = result.content?.find(block => block.type === 'text')?.text || '';
  const name = exec.name;
  if (result.error?.info?.code === 'UNKNOWN_TOOL' && name.startsWith('benchforge_')) {
    const child = exec.agent?.session?.header?.origin === 'subagent';
    return 'This tool is unavailable for the current step. Check the current tool list before retrying. ' +
      (child ? 'Use your granted snapshots and local tools. Return parent-owned actions to the parent.' :
        'Use an admitted tool or refresh the current run status. Never guess an alternative tool name.');
  }
  if (name === 'timeline_tasks' && /too big|too long/i.test(message))
    return 'Shorten the reported field. Limits in characters: title 120, description 320, note 400, details 4000. Store longer material in a file.';
  if (name === 'benchforge_pipeline_catalog' && /section.*must be one of/i.test(message)) {
    const choices = tools.executable(name, exec.agent, exec.toolSet)?.parameters?.properties?.section?.enum;
    if (choices?.length) return 'Select one exact section from ' + choices.join(', ') + '.';
  }
  if (/Native job is not registered to this session and simulator endpoint/i.test(message))
    return 'Recover the job in its submitting session on its original simulator endpoint. Use the resume arguments from that receipt. Do not resubmit the job.';
  if (/No trusted pipeline state exists for this run/i.test(message))
    return 'Read the last accepted plan and pipeline receipt for this conversation. Copy that run reference exactly before submitting further bindings.';
  if (/outside this execution.s readable roots/i.test(message))
    return 'Use a workspace-relative path or an explicit granted input snapshot. Ask the parent agent to supply missing inputFiles through benchforge_prepare.';
}

export const name = 'benchforge-invocation';
export const inject = ['tools'];
export const Config = Schema.object({workflowGuide: Schema.dict(Schema.string())});

/** Normalize references before native validation, policy, scheduling and dispatch. */
export class BenchForgeExecutor {
  sections = [{name: 'benchforge-invocation', order: 510, text:
    'Use tool names exactly as declared in the current tool schemas. Internal operation IDs are not tool names. ' +
    'BenchForge workspace parameters are bound by the host to this conversation; omit them. ' +
    'For read_image/read, prefer paths relative to the current working directory (tasks/... or operations/...). ' +
    'Copy filenames from actual tool receipts or listings. A native child starts in its own directory. ' +
    'Use benchforge_prepare with explicit inputFiles for parent data. Reuse job handles within their originating session. ' +
    'For pending jobs use returned wait/resume arguments, not shell sleep loops. On rejection check the indicated contract before retrying.'}];

  /** Wrap the native tool execution pipeline to populate the session workspace and resolve compatible names and file references before native validation. */
  constructor(ctx) {
    const native = new ToolExecutionPipeline(ctx);
    const corrections = new WeakMap();
    /** Parse current executable tool names and bind the workspace parameter of BenchForge tools to the current session directory. */
    const identity = input => {
      const name = resolveToolName(ctx.tools, input);
      const tool = ctx.tools.executable(name, input.agent, input.toolSet);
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
        if (!input.signal.aborted && ctx.tools.executable(resolved.name, input.agent, input.toolSet)) {
          try {
            resolved.arguments = await resolveReadArguments(resolved.name, resolved.arguments,
              input.agent?.session?.header?.cwd, input.signal, input.agent, ctx.get('benchforgeAccess'));
          } catch {
            // Keep native cancellation and filesystem diagnostics authoritative;
            // reference inspection must not fail an otherwise settleable batch.
          }
        }
        const prepared = await native.prepare(resolved);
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
        const hint = correctionFor(exec, result, ctx.tools);
        if (hint) {
          const message = createUserMessage({source:{kind:'benchforge/invocation', form:'notice'},
            content:[{type:'text', text:hint}]});
          result = {...result, additionalContexts:[...result.additionalContexts || [], message]};
        }
        const correction = corrections.get(exec);
        if (!correction) return result;
        corrections.delete(exec);
        const text = 'BenchForge resolved this invocation before native validation: ' +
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

  /** Keep all callable names advertised and defer only large parameter details. */
  describe(tools) {
    return {schemas: tools.map(tool => compactToolSchema(fullToolSchema(tool)))};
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
const residentInvocations = globalThis[Symbol.for('benchforge.residentInvocations')] ??= new WeakMap();

export function refreshResidentInvocation(agent, ctx) {
  const tools = agent.ctx?.get?.('tools');
  const schemaTool = tools?.get?.(schemaToolName, agent);
  if (!schemaTool || agent.session.header.agentPreset !== 'benchforge') return;
  const binding = residentInvocations.get(agent);
  if (binding) {
    if (binding.host !== ctx) {
      binding.executor = new BenchForgeExecutor(ctx);
      binding.host = ctx;
    }
    return;
  }
  if (schemaTool[invocationContract]) return;
  const lease = {host: ctx, executor: new BenchForgeExecutor(ctx)};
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
