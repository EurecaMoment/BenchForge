// The native checkpoint format names these sections. Require useful content,
// not all eight headings or a particular answer length.
function checkpointBody(text) {
  if (typeof text !== 'string') return;
  for (const pattern of [/^<compacted-summary>([\s\S]+)<\/compacted-summary>$/i,
    /^<checkpoint>([\s\S]+)<\/checkpoint>$/i, /^\x60{3}(?:markdown|md)?\s*\n([\s\S]+)\n\x60{3}$/i]) {
    const wrapped = text.trim().match(pattern);
    if (wrapped) text = wrapped[1].trim();
  }
  if (/<\/?(?:compacted-summary|checkpoint)>/i.test(text)) return;
  const sections = new Set();
  for (const section of text.split(/^#{1,4}[ \t]+/m).slice(1)) {
    const [heading, ...body] = section.split('\n');
    const content = body.join(' ').replace(/^[\s*-]+/, '').trim();
    if (!content || /^(?:\(?none\)?|n\/a|tbd|\.{3})\.?$/i.test(content)) continue;
    const label = heading.replace(/[*:]/g, '').replace(/^\s*\d+[.)]\s*/, '').trim().toLowerCase();
    sections.add(label);
  }
  if ((sections.has('primary request and intent') || sections.has('primary request') || sections.has('user request')) &&
      (sections.has('current work') || sections.has('pending jobs') || sections.has('current progress')) &&
      (sections.has('next step') || sections.has('next steps') || sections.has('critical context'))) return text;
}

function summaryBody(summary) {
  return summary.filter(block => block.type === 'text').map(block => block.text).join('\n');
}

// A summarization request has no tool executor. Recover only an unambiguous
// inline checkpoint, never follow a path or execute a proposed operation.
function inlineCheckpoint(rawOutput) {
  const calls = rawOutput?.filter(block => block.type === 'tool-call') ?? [];
  if (calls.length !== 1 || calls[0].name !== 'write') return;
  const args = calls[0].arguments;
  try {
    const body = (typeof args === 'string' ? JSON.parse(args) : args)?.content;
    return checkpointBody(body);
  } catch {
    return;
  }
}

// Use the native engine's summarizer override on this request only. Keep the
// engine's transaction, pricing, session replay and original usage envelope.
export function productionCompactor(engine, isCurrent) {
  if (typeof engine.summarize !== 'function') throw new Error('Production summary hook unavailable');
  return Object.create(engine, {
    summarize: {async value(input, agent, signal) {
      const result = await engine.summarize({messages: input.messages}, agent, signal);
      signal?.throwIfAborted();
      if (!isCurrent()) throw new Error('Production owner changed during compaction');
      const original = summaryBody(result.summary);
      const body = checkpointBody(original) || inlineCheckpoint(result.rawOutput);
      if (body && body === original) return result;
      if (!body) {
        const error = new Error('Incomplete production checkpoint, preserving history');
        error.code = 'checkpoint_incomplete';
        throw error;
      }
      return {...result, summary: [{type: 'text', text: body}]};
    }},
  });
}

// Old persisted checkpoints may contain a preamble alone. Restore the body
// once at admission, only alongside the matching production receipt.
export function recoverCheckpoint(session, view, createMessage) {
  const nodes = session.surface.nodes;
  if (!nodes.length) return;
  const first = session.eventAt(nodes[0]);
  const checkpoint = first?.type === 'system/message' && nodes.length > 1 ? session.eventAt(nodes[1]) : first;
  const source = checkpoint?.data?.source;
  if (source?.kind !== 'compact-checkpoint') return;
  const seq = checkpoint.sourceEventSeqs?.[1];
  if (!Number.isSafeInteger(seq)) return;
  const event = session.eventAt(seq);
  if (event?.type !== 'compaction/summary' || event.data.compactionId !== source.compactionId ||
      checkpointBody(summaryBody(event.data.summary))) return;
  const body = inlineCheckpoint(event.data.rawOutput);
  if (!body) return;
  const original = JSON.stringify(['benchforge/checkpoint', view.run, seq]);
  const noticeKey = JSON.stringify(['benchforge/checkpoint-restored', view.run, seq]);
  let matched = false;
  for (const node of nodes) {
    if (node <= seq) continue;
    const message = session.eventAt(node)?.data;
    if (message?.source?.kind !== 'benchforge/production-continue') continue;
    if (message.source.noticeKey === noticeKey) return;
    if (message.source.noticeKey === original &&
        message.content[0]?.text?.startsWith('Production receipt at checkpoint: {"plan":' +
          JSON.stringify(view.plan) + ',')) matched = true;
  }
  if (!matched) return;
  const text = 'Historical checkpoint recovered from the earlier summary. Treat as background only. ' +
    'Use the current receipt below for counts and pending work.\n\n' + body;
  const message = createMessage({source: {kind: 'benchforge/production-continue', form: 'notice', noticeKey},
    content: [{type: 'text', text}]});
  return {message, seq};
}
