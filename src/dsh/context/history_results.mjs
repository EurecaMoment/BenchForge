import {defineTool} from '@deepseek-ai/dsh-tools';
import {historicalReplacement} from '../production/receipts.mjs';

export const historyTool = 'benchforge_history_result';
const sources = new Set(['read', 'bash', 'benchforge_pipeline_catalog', 'benchforge_scene_catalog',
  'benchforge_workflow_guide', 'benchforge_spatial_catalog', 'benchforge_task_code',
  'benchforge_scene_evidence', 'benchforge_template_play', 'benchforge_tool_schema']);
const cursors = new WeakMap();
const repeatedSources = new Set([...sources, 'timeline_read', 'timeline_pull', 'get_goal',
  'benchforge_records', 'list_agents', 'job_list', 'wait_agent']);
const repeatThreshold = 512;

// Native read and bash have no BenchForge metadata. Match the original call
// within the same step, not by filename or an argument prefix.
function callIndex(session) {
  let index = cursors.get(session);
  if (!index || session.seq < index.cursor) {
    index = {cursor: 0, calls: new Map()};
    cursors.set(session, index);
  }
  while (index.cursor < session.seq) {
    const event = session.eventAt(index.cursor++);
    if (event?.type !== 'tool/call') continue;
    const {turn, step, callId} = event.data;
    index.calls.set(JSON.stringify([turn, step, callId]), event.seq);
  }
  return index.calls;
}

function origin(session, event) {
  const {turn, step, message} = event.data;
  const seq = callIndex(session).get(JSON.stringify([turn, step, message.toolCallId]));
  if (seq !== undefined && seq < event.seq) return session.eventAt(seq)?.data;
}

// Compare full arguments, success/error status and exact text. Mutable reads,
// waits and commands still execute anew. Only the older copy is shortened.
export function repeatedResult(session, event, seen) {
  const message = event.data.message;
  const text = message.content[0].text;
  if (text.length <= repeatThreshold) return false;
  const call = origin(session, event);
  if (!repeatedSources.has(call?.name) || typeof call.arguments !== 'string') return false;
  let requests = seen.get(text);
  if (!requests) seen.set(text, requests = new Map());
  const outcome = (message.isError ? 'error:' : 'ok:') + call.name;
  let args = requests.get(outcome);
  if (!args) requests.set(outcome, args = new Set());
  if (args.has(call.arguments)) return true;
  args.add(call.arguments);
  return false;
}

export function resultReference(session, event, seq, repeated = false) {
  const {message} = event.data;
  const name = origin(session, event)?.name;
  if (!message.toolCallId || (message.isError && !repeated) || historicalReplacement(event)) return;
  const text = message.content[0].text;
  if (repeated ? !repeatedSources.has(name) || text.length <= repeatThreshold :
      !sources.has(name) || text.length <= 16384) return;
  // The immutable session event is the archive. Never repeat a shell command
  // or re-open a potentially changed source file to reconstruct this result.
  return {tool: name, characters: text.length,
    ...(repeated ? {repeated:true} : {preview:text.slice(0, 384)}),
    retrieve: {tool: historyTool, seq, call_id: message.toolCallId}};
}

export function readResult(session, {seq, call_id, offset = 0}) {
  if (!Number.isSafeInteger(seq) || seq < 0 || seq >= session.seq ||
      !Number.isSafeInteger(offset) || offset < 0 || !call_id)
    throw new Error('Copy seq and call_id from the archived result and use a nonnegative offset.');
  const visible = session.surface.nodes.some(node => {
    const event = session.eventAt(node);
    if (event?.type !== 'tool/result' || !historicalReplacement(event) ||
        event.sourceEventSeqs?.length !== 1 || event.sourceEventSeqs[0] !== seq ||
        event.data.message.toolCallId !== call_id) return false;
    try {
      const ref = JSON.parse(event.data.message.content[0].text).retrieve;
      return ref?.tool === historyTool && ref.seq === seq && ref.call_id === call_id;
    } catch {
      return false;
    }
  });
  const original = session.eventAt(seq);
  if (!visible || original?.type !== 'tool/result' ||
      original.data.message.toolCallId !== call_id || !resultReference(session, original, seq, true))
    throw new Error('Use a visible archived tool result from this session only.');
  const text = original.data.message.content[0].text;
  if (offset >= text.length) throw new Error('Offset must be smaller than the original result length.');
  let end = Math.min(offset + 8192, text.length);
  if (end < text.length && /[\uD800-\uDBFF]/.test(text[end - 1])) end--;
  return {seq, call_id, text: text.slice(offset, end), next_offset: end < text.length ? end : null};
}

// Resident agents retain the preset revision they joined. Register the
// reader on the Host so that an older preset can also resolve new archives.
// Only shorten results after this turn actually admitted the reader.
export function registerHistoryTool(tools, ownsSession) {
  const admitted = new WeakMap();
  const definition = defineTool({
    name: historyTool,
    description: 'Read a page of an archived tool result in this session. Copy seq and call_id from retrieve. Continue at next_offset if needed.',
    parameters: {seq:{type:'integer',required:true}, call_id:{type:'string',required:true}, offset:{type:'integer'}},
    output: {schema:{type:'object',additionalProperties:true},
      render:(_args, value) => [{type:'text',text:JSON.stringify(value)}]},
    execute: (args, {agent}) => {
      if (!ownsSession(agent)) throw new Error('An active BenchForge workspace is required.');
      return readResult(agent.session, args);
    },
  });
  tools.register(definition, {when: ({agent, signal}) => {
    if (!ownsSession(agent)) return false;
    admitted.set(agent, signal);
    return true;
  }});
  return (agent, signal) => admitted.has(agent) && admitted.get(agent) === signal &&
    tools.get(historyTool, agent) === definition && ownsSession(agent);
}
