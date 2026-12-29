import path from 'node:path';
import {realpathSync, statSync} from 'node:fs';
import {freezeMessage} from '@deepseek-ai/dsh-llm';
import {historicalReplacement, sameWorkspacePath} from '../production/receipts.mjs';

function taskFocus(task) {
  const {id, task_id, step, target_step, operation, scope = {}, completion = {}, checks} = task;
  const focus = {id, task_id, step, target_step, operation, binding: completion.binding,
    tool: completion.tool, checks: checks?.slice(0, 6)};
  if (completion.dispatch_batch) focus.batch = 'completion.dispatch_batch';
  if (completion.automatic_bindings || operation === 'replay_questions') focus.automatic = true;
  for (const key of ['items', 'rows', 'groups', 'evidence_rows']) {
    const values = scope[key];
    if (Array.isArray(values) && values.length) {
      focus[key] = values.slice(0, 8);
      if (values.length > 8) focus[key + '_count'] = values.length;
    } else if (values?.inclusive_range) focus[key] = values;
  }
  const gaps = Object.entries(scope.missing || {});
  if (gaps.length) focus.missing = Object.fromEntries(gaps.slice(0, 8));
  return focus;
}

// Child work stays local to its own grant. In particular, a blind reviewer
// must never receive the parent's private decision, evidence or answer keys.
export function delegatedFocus(ctx, session) {
  const {id, parentSession, origin} = session.header;
  if (origin !== 'subagent' || !parentSession) return;
  const row = ctx.get('benchforgeAccess')?.get(id);
  if (!row || row.state !== 'active' || row.parentSessionId !== parentSession) return;
  const inputs = row.grants.filter(g => g.kind === 'input' && g.parentSessionId === parentSession);
  if (inputs.some(g => /[/\\]item-quality-[^/\\]+[/\\]/.test(g.source))) return;
  const assignment = row.sceneAssignment;
  if (assignment?.parent_session_id === parentSession && assignment.design_id) {
    return {design_id: assignment.design_id, revision: assignment.revision, plan: assignment.plan_path};
  }
  const packets = inputs.filter(g => path.basename(g.source) === 'collection-assignment.json');
  if (packets.length === 1) return {assignment: packets[0].path, revision: packets[0].revision};
}

export function receiptMessage(view, createMessage, summarySeq) {
  const {decision, plan, run, stage} = view;
  const work = decision.recovery_work;
  const focus = {plan, run, stage, state_rev: decision.state_rev, contract_rev: decision.contract_rev,
    next_action: decision.next_action, ready: decision.ready?.slice(0, 8), recovery_revision: work?.revision, in_flight: decision.in_flight,
    outstanding: [], task_count: work?.tasks.length ?? 0};
  // Limit the projection, never the underlying task or the authorized choices.
  for (const task of work?.tasks.slice(0, 8) ?? []) {
    const entry = taskFocus(task);
    if (JSON.stringify(entry).length > 1300) {
      focus.outstanding.push({id: task.id, task_id: task.task_id, step: task.step, operation: task.operation});
    } else focus.outstanding.push(entry);
    if (JSON.stringify(focus).length > 3500) {
      // Keep every displayed handle even if the first task has many item IDs.
      focus.outstanding = work.tasks.slice(0, 8).map(({task_id, step, operation, completion}) =>
        ({task_id, step, operation, binding: completion?.binding}));
      break;
    }
  }
  const prefix = summarySeq == null ? 'Current production receipt: ' : 'Production receipt at checkpoint: ';
  const text = prefix + JSON.stringify(focus) +
    '. Use the latest decision.recovery_work for full scope and evidence. Keep accepted rows and in-flight jobs.' +
    (focus.outstanding.some(task => task.task_id) ?
      ' Use benchforge_pipeline_run with this plan and run, bindings.recovery={state_rev,task_id,value}. ' +
      'Batch distinct targets of one binding as an array. Omit value for automatic replay. Refresh stale references with pipeline_status.' : '');
  const key = summarySeq == null ? ['benchforge/focus', run, decision.state_rev] :
    ['benchforge/checkpoint', run, summarySeq];
  return createMessage({source: {kind: 'benchforge/production-continue', form: 'notice',
    noticeKey: JSON.stringify(key)}, content: [{type: 'text', text}]});
}

// Re-evaluate at admission. A retained reference already reaches the model
// on every step. Only a changed or compacted-away reference needs appending.
export function withReceipt(session, admission, view, createMessage) {
  if (!view.decision?.recovery_work?.tasks.some(task => task.task_id)) return admission;
  const message = receiptMessage(view, createMessage);
  const nodes = session.surface.nodes;
  for (let i = nodes.length - 1; i >= 0; --i) {
    const event = session.eventAt(nodes[i]);
    if (event?.type !== 'user/message' || event.data?.source?.kind !== message.source.kind) continue;
    if (event.data.source.noticeKey === message.source.noticeKey &&
        event.data.content[0]?.text === message.content[0].text) return admission;
    if (event.data.source.noticeKey?.startsWith('["benchforge/focus",')) break;
  }
  return {...admission, messages: [...admission.messages, message]};
}

function retainedReceipt(root, receipt) {
  const file = receipt.full_receipt_in;
  if (!root || !path.isAbsolute(root) || typeof file !== 'string' || !path.isAbsolute(file)) return false;
  const relative = path.relative(root, file).split(path.sep);
  if (relative.length !== 3 || relative[0] !== 'operations' || relative[1] !== receipt.operation_id ||
      relative[2] !== 'result.json') return false;
  try {
    return realpathSync(file) === file && statSync(file).isFile() && statSync(file).size > 0;
  } catch {
    return false;
  }
}

// Use the native shadow-price and replacement protocol. A file pointer keeps
// structured output valid JSON and lets the model read detail on demand.
export function pruneReceipts(session, view, meter) {
  if (!meter?.estimateMessage || !session.append) return 0;
  let saved = 0;
  for (const seq of [...session.surface.nodes]) {
    const event = session.eventAt(seq);
    if (event?.type !== 'tool/result' || historicalReplacement(event)) continue;
    const {message, meta} = event.data;
    const receipt = meta?.benchforgeReceipt;
    if (!receipt || message.isError || message.content.length !== 1 ||
        message.content[0].type !== 'text' || message.content[0].text.length <= 8192 ||
        !['benchforge_pipeline_run', 'benchforge_pipeline_status'].includes(meta.benchforgeInvocation?.resolved?.name) ||
        !Number.isSafeInteger(receipt.state_rev) || receipt.state_rev >= view.decision.state_rev ||
        !sameWorkspacePath(session.header.cwd, receipt.run, view.run) ||
        !retainedReceipt(session.header.cwd, receipt)) continue;
    const {operation_id, full_receipt_in, run, stage, state, contract_rev, state_rev} = receipt;
    const text = JSON.stringify({operation_id, full_receipt_in, run, stage, state, contract_rev, state_rev,
      historical: true});
    const original = session.deriveEventMessage(event);
    const replacement = freezeMessage({...original, content: [{type: 'text', text}]});
    const before = meter.estimateMessage(original);
    const delta = before - meter.estimateMessage(replacement);
    if (delta <= 0) continue;
    session.append('compaction/prune', {shadowedRange: {start: seq, end: seq}, shadowedSeqs: [seq],
      shadowedTokenCount: before});
    session.append('tool/result', {...event.data, message: replacement}, {
      surfaceOp: {op: 'replace', startSeq: seq, endSeq: seq}, sourceEventSeqs: [seq],
    });
    saved += delta;
  }
  return saved;
}
