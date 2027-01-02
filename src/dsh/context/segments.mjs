import {defineTool} from '@deepseek-ai/dsh-tools';
import {toolPairingBalancedAfter, toolPairingBalancedBefore} from '@deepseek-ai/dsh-compaction';

export const segmentTool = 'benchforge_segment_read';
const model = 'receipt-segment-v1';
const notices = new Set(['benchforge/production-continue', 'benchforge/invocation',
  'benchforge/history', 'time-context', 'runtime-context', 'skill-catalog']);

// Preserve user instructions, earlier checkpoints and asynchronous handoffs verbatim.
// Only retire a contiguous span ending between fully settled exchanges.
export function selectSegment(session, measurement, view, crossing) {
  const surface = session.surface.nodes;
  const nodes = measurement.nodes;
  if (!view?.active || !view.plan || !view.run || !Number.isSafeInteger(view.decision?.state_rev) ||
      view.decision.in_flight?.length || !surface.length || nodes.length !== surface.length ||
      nodes.some((n,i) => surface[i] !== n.seq) || !toolPairingBalancedAfter(session, surface.at(-1))) return;
  let end = nodes.length;
  let tail = 0;
  let recent = 0;
  while (end && (tail < 16384 || recent < 3 || !toolPairingBalancedBefore(session, surface[end]))) {
    const node = nodes[--end];
    tail += node.tokens;
    if (session.eventAt(node.seq).type === 'assistant/message') recent++;
  }
  let start = 0;
  let size = 0;
  let calls = 0;
  let failures = 0;
  let best;
  for (let i = 0; i < end; i++) {
    const event = session.eventAt(surface[i]);
    const source = event.data?.source;
    const notice = event.type === 'user/message' && notices.has(source?.kind) && !source.preparationReady;
    const tool = event.type === 'tool/result' && event.data.message.content.every(block => block.type === 'text');
    const action = event.type === 'assistant/message' &&
      event.data.message.content.some(block => block.type === 'tool-call');
    if (!(notice || tool || action)) {
      start = i + 1;
      size = calls = failures = 0;
      continue;
    }
    if (!size && !toolPairingBalancedBefore(session, surface[i])) {
      start = i + 1;
      continue;
    }
    if (tool) {
      calls++;
      if (event.data.message.isError) failures++;
    }
    size += nodes[i].tokens;
    if (size < (crossing ? 8192 : 32768) || !calls || !toolPairingBalancedBefore(session, surface[start]) ||
        !toolPairingBalancedAfter(session, surface[i])) continue;
    if (!best || best.size < size) best = {start:surface[start],end:surface[i],size,calls,failures};
  }
  return best;
}

// Use the native transactional range replacement. The log owns the archive,
// including on restore. No second model request or synthetic token usage.
export function sealSegment(engine, agent, signal, span, view, current) {
  const {stage,plan,run,decision} = view;
  const ref = {plan,run,stage,state_rev:decision.state_rev,contract_rev:decision.contract_rev,
    calls:span.calls,errors:span.failures,segment:span.start};
  const summary = [{type:'text',text:'## Primary Request\nKeep the original production contract in the plan.\n' +
    '## Current Work\nArchived exchanges at receipt ' + JSON.stringify(ref) +
    '\n## Next Step\nUse the newest receipt for pending work. Retrieve previous tool results with ' +
    segmentTool + ' using segment=' + span.start + '. Check existing jobs before repeating an operation.'}];
  const local = Object.create(engine,{summarize:{async value() {
    signal.throwIfAborted();
    if (!current()) throw new Error('The production receipt changed before segment commit');
    return {summary, provider:'benchforge',model};
  }}});
  return local.compactRegion(span.start,span.end,agent,signal);
}

function segmentRows(session, segment) {
  for (const seq of session.surface.nodes) {
    const checkpoint = session.eventAt(seq);
    if (checkpoint?.data?.source?.kind !== 'compact-checkpoint') continue;
    const event = session.eventAt(checkpoint.sourceEventSeqs?.[1]);
    if (event?.type === 'compaction/summary' && event.data.model === model &&
        event.data.provider === 'benchforge' && event.data.compactionId === checkpoint.data.source.compactionId &&
        event.data.shadowedRange.start === segment) return event.data.shadowedSeqs;
  }
  throw new Error('Use the segment number of a visible checkpoint in this session.');
}

export function readSegment(session, {segment, seq, offset = 0}) {
  if (!Number.isSafeInteger(segment) || !Number.isSafeInteger(offset) || offset < 0)
    throw new Error('Copy the integer segment and use a nonnegative offset.');
  const rows = segmentRows(session, segment);
  if (seq === undefined) {
    const results = [];
    for (const id of rows) {
      const event = session.eventAt(id);
      if (event.type !== 'tool/result') continue;
      results.push({seq:id,call_id:event.data.message.toolCallId,error:!!event.data.message.isError});
    }
    return {segment, results:results.slice(offset,offset+32), next_offset:offset+32<results.length ? offset+32 : null};
  }
  if (!rows.includes(seq)) throw new Error('Choose a result seq listed by this segment.');
  let event = session.eventAt(seq);
  if (event.type !== 'tool/result') throw new Error('Only archived tool results are available.');
  // A shortened result can already be a reference to an older original.
  if (event.sourceEventSeqs?.length === 1) {
    const original = session.eventAt(event.sourceEventSeqs[0]);
    if (original?.type === 'tool/result' && original.data.message.toolCallId === event.data.message.toolCallId &&
        original.data.turn === event.data.turn && original.data.step === event.data.step) event = original;
  }
  const text = event.data.message.content.filter(b=>b.type==='text').map(b=>b.text).join('\n');
  if (offset > text.length) throw new Error('Offset exceeds result length.');
  let end = Math.min(text.length,offset+8192);
  if (end < text.length && /[\uD800-\uDBFF]/.test(text[end-1])) end--;
  return {segment,seq,text:text.slice(offset,end),next_offset:end<text.length ? end : null};
}

export function registerSegmentTool(tools,ownsSession) {
  const admitted = new WeakMap();
  const definition = defineTool({
    name:segmentTool,description:'List archived tool results by segment. Add seq to read its original text. Follow next_offset. Historical data only.',
    parameters:{segment:{type:'integer',required:true},seq:{type:'integer'},offset:{type:'integer'}},
    output:{schema:{type:'object',additionalProperties:true},render:(_,value)=>[{type:'text',text:JSON.stringify(value)}]},
    execute(args,{agent}) {
      if (!ownsSession(agent) || agent.session.header.origin === 'subagent') throw new Error('An active production workspace is required.');
      return readSegment(agent.session,args);
    },
  });
  tools.register(definition, {when: ({agent, signal}) => {
    if (!ownsSession(agent) || agent.session?.header?.origin === 'subagent') return false;
    admitted.set(agent, signal);
    return true;
  }});
  return (agent, signal) => admitted.has(agent) && admitted.get(agent) === signal &&
    tools.get(segmentTool, agent) === definition && ownsSession(agent);
}
