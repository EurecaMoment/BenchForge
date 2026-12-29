// Preserve the append-only log (including retry counters and user decisions).
// Only replace superseded, host-authored snapshots on the model surface.
const continuation = 'benchforge/production-continue';
const snapshots = new Set(['time-context', 'skill-catalog', 'runtime-context']);

export function receiptVersion(view) {
  const version = {run: view.run, plan: view.plan, stage: view.stage, state: view.state,
    rev: view.decision?.state_rev, contract: view.decision?.contract_rev};
  return Object.fromEntries(Object.entries(version).filter(([, value]) => value !== undefined));
}

function obsolete(owner, view) {
  if (!owner || !view) return false;
  const current = receiptVersion(view);
  return [...Object.keys(current), ...Object.keys(owner)].some(key => current[key] !== owner[key]);
}

function category(source, text) {
  if (snapshots.has(source.kind)) return source.kind;
  if (source.kind !== continuation || source.preparationReady || source.newRequest ||
      source.capture || source.completedDelivery) return;
  const key = source.noticeKey || '';
  if (key.startsWith('["benchforge/focus",') || key.startsWith('["benchforge/checkpoint",'))
    return 'focus';
  if (key.startsWith('["benchforge/assignment",')) return 'assignment';
  if (source.receiptVersion || text.startsWith('Final check for this round:') ||
      key.includes(':recovery:')) return 'recovery';
}

function singleText(message) {
  if (message?.content?.length === 1 && message.content[0].type === 'text')
    return message.content[0].text;
}

function staleFocus(text, view) {
  if (!view?.decision || !text) return false;
  const header = text.match(/^(?:Current production receipt|Production receipt at checkpoint): (.*)\. Use the latest decision\./);
  if (!header) return false;
  try {
    const previous = JSON.parse(header[1]);
    return previous.run !== view.run || previous.plan !== view.plan ||
      previous.state_rev !== view.decision.state_rev;
  } catch {
    return false;
  }
}

export function projectNotices(session, admission, view, createMessage) {
  if (!session.append || !session.surface?.nodes) return admission;
  const latest = new Map();
  const queued = new Map();
  const reminders = new Map();
  const messages = [];
  let changed = false;
  for (let message of admission.messages) {
    const source = message.source || {};
    const text = singleText(message);
    if (!text) {
      messages.push(message);
      continue;
    }
    if (source.kind === continuation && source.noticeKey) {
      const stale = category(source, text) === 'recovery' && !source.review && obsolete(source.receiptVersion, view);
      const previous = queued.get(source.noticeKey);
      if (previous) {
        changed = true;
        if (stale || !previous.stale) continue;
        // A refresh and its stale predecessor can enter the same model step.
        // Prefer the current decision without disturbing intervening messages.
        messages[previous.index] = null;
      }
      // A followup and a steer may convey the same reminder under different
      // attempt numbers. Keep the last copy, scoped to its work and receipt.
      if (!stale && !source.review && source.receiptVersion && category(source, text) === 'recovery' &&
          /:recovery:\d+$/.test(source.noticeKey)) {
        const group = source.noticeKey.replace(/:recovery:\d+$/, '');
        const identity = JSON.stringify([group, source.receiptVersion, text]);
        const prior = reminders.get(identity);
        if (prior !== undefined) {
          messages[prior] = null;
          changed = true;
        }
        reminders.set(identity, messages.length);
      }
      queued.set(source.noticeKey, {index:messages.length, stale});
      if (stale) {
        // Preserve the admitted wake-up, but never issue an instruction for an old revision.
        const refresh = 'The receipt changed. Check the current pipeline status before further work.';
        message = createMessage({source: {...source, summary:refresh, receiptVersion:receiptVersion(view)},
          content: [{type:'text',text:refresh}]});
        changed = true;
      }
    }
    if (source.kind === 'time-context' && text.includes('unavailable')) {
      const concise = text.replace(/\nElapsed since (?:the )?preceding [^\n]+: unavailable\.?\s*$/i, '');
      if (concise !== text) {
        message = createMessage({source: {...source, sections: [{name: source.kind, text: concise}]},
          content: [{type: 'text', text: concise}]});
        changed = true;
      }
    }
    const kind = category(source, text);
    if (kind) latest.set(kind, singleText(message));
    messages.push(message);
  }
  for (const seq of [...session.surface.nodes].reverse()) {
    const event = session.eventAt(seq);
    if (event?.type !== 'user/message') continue;
    const source = event.data?.source;
    if (!source || !(source.kind === continuation || snapshots.has(source.kind))) continue;
    const text = singleText(event.data);
    if (!text) continue;
    const kind = category(source, text);
    if (!kind) continue;
    // Runtime and skill snapshots may be deltas. Only collapse identical adjacent versions.
    const same = latest.get(kind) === text;
    const stale = obsolete(source.receiptVersion, view) ||
      (kind === 'focus' && staleFocus(text, view)) ||
      (kind === 'recovery' && !source.receiptVersion && view?.decision && text.startsWith('Final check for this round:'));
    const superseded = latest.has(kind) && (same || kind === 'time-context' ||
      kind === 'focus' || kind === 'recovery' || kind === 'assignment');
    if (!stale && !superseded) {
      latest.set(kind, text);
      continue;
    }
    const marker = createMessage({source: {kind: 'benchforge/history', form: 'notice'},
      content: [{type: 'text', text: '[Superseded ' + kind + ']'}]});
    session.append('user/message', marker, {surfaceOp: {op:'replace', startSeq:seq, endSeq:seq},
      sourceEventSeqs:[seq]});
  }
  return changed ? {...admission, messages:messages.filter(Boolean)} : admission;
}
