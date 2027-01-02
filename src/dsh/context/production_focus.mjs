import {recoveryInput, recoveryUsage, repairSample, sourceReplayGuidance} from '../production/recovery_input.mjs';
import {receiptVersion} from './production_notices.mjs';
import {repeatedResult, resultReference} from './history_results.mjs';
import path from 'node:path';
import {readFileSync, realpathSync, statSync} from 'node:fs';
import {freezeMessage} from '@deepseek-ai/dsh-llm';
import {historicalReplacement, sameWorkspacePath} from '../production/receipts.mjs';

function taskFocus(task, brief = false) {
  const {id, task_id, step, target_step, operation, scope = {}, completion = {}, checks} = task;
  const limit = brief ? 1 : 8;
  const focus = {task_id, step, target_step, operation, binding:completion.binding,
    repair_stalled:task.repair_stalled, ...recoveryInput(task), ...repairSample(scope, limit)};
  const correction = task.corrections?.[0];
  if (correction?.reason) {
    focus.finding = {item_id:correction.item_id, reason:correction.reason.slice(0, brief ? 120 : 320)};
  }
  if (brief) {
    const items = scope.items?.slice(0, limit);
    focus.scope_partial = true;
    if (items?.length && !focus.required_controls && items[0].length <= 160) focus.items = items;
    return focus;
  }
  Object.assign(focus, {id, tool:completion.tool, checks:checks?.slice(0, 6)});
  if (completion.dispatch_batch) focus.batch = 'completion.dispatch_batch';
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
  const focus = {plan, run, stage, state: view.state, state_rev: decision.state_rev, contract_rev: decision.contract_rev,
    next_action: decision.next_action, ready: decision.ready?.slice(0, 8), recovery_revision: work?.revision, in_flight: decision.in_flight,
    outstanding: [], task_count: work?.tasks.length ?? 0};
  // Limit the projection, never the underlying task or the authorized choices.
  for (const task of work?.tasks.slice(0, 8) ?? []) {
    const entry = taskFocus(task);
    if (JSON.stringify(entry).length > 1300) {
      focus.outstanding.push(taskFocus(task, true));
    } else focus.outstanding.push(entry);
    if (JSON.stringify(focus).length > 3500) {
      // Keep every displayed handle even if the first task has many item IDs.
      focus.outstanding = work.tasks.slice(0, 8).map(task => taskFocus(task, true));
      break;
    }
  }
  // The task list is compacted more aggressively than the original findings.
  // Carry forward only report locations from this receipt and this run.
  const reports = {};
  for (const task of work?.tasks.slice(0, 8) ?? []) {
    const source = decision.recovery_tasks?.find(row => row.id === task.id && row.step === task.step &&
      row.operation === task.operation && row.target_step === task.target_step);
    const report = source?.sources?.item_quality;
    if (typeof report !== 'string' || !run || !task.step || /[\\/]/.test(task.step)) continue;
    const paths = run.startsWith('/') ? path.posix : path;
    const expected = paths.join(run, 'steps', task.step, 'item_quality.json');
    if (sameWorkspacePath(view.workspace, report, expected)) reports[task.step] = paths.join('steps', task.step, 'item_quality.json');
  }
  if (Object.keys(reports).length) focus.reports_relative_to_run = reports;
  const remaining = work?.tasks.slice(8) ?? [];
  if (remaining.length) {
    const handles = remaining.map(task => task.task_id);
    if (handles.every(Boolean) && JSON.stringify(handles).length <= 2048) focus.remaining_task_ids = handles;
    else focus.remaining_scope = 'Refresh decision.recovery_work.tasks before selecting additional targets';
  }
  if (focus.outstanding.some(task => task.binding === 'question_quality_controls')) {
    focus.control_rules = 'Use distinct evidence or parameter bindings for base, changed and invariant. ' +
      'For native records, align parameters with question_spec.parameter_bindings. ' +
      'For interactions, replay the original actions to check that changed fails and invariant succeeds.';
  }
  const prefix = summarySeq == null ? 'Current production receipt: ' : 'Production receipt at checkpoint: ';
  const text = prefix + JSON.stringify(focus) +
    '. Use the latest decision.recovery_work for full scope and evidence. Keep accepted rows and in-flight jobs.' +
    (focus.outstanding.some(task => task.scope_partial) ?
      ' Partial scopes show samples. Check the full write_set before editing. Additional recheck slots are for validation only.' : '') +
    (focus.outstanding.some(task => task.repair_stalled?.reroute_available) ?
      ' For stalled steps choose a different supported repair or a listed alternative within the user contract.' : '') +
    (focus.outstanding.some(task => task.alternatives) ? ' ' + sourceReplayGuidance : '') +
    (focus.reports_relative_to_run ?
      ' Read current report issues by item_id for the exact rejection before retrying. A successful tool call does not mean a control passed.' : '') +
    (focus.outstanding.some(task => task.task_id) ?
      ' ' + recoveryUsage + ' Refresh stale references with benchforge_pipeline_status.' : '');
  const key = summarySeq == null ? ['benchforge/focus', run, decision.state_rev] :
    ['benchforge/checkpoint', run, summarySeq];
  return createMessage({source: {kind: 'benchforge/production-continue', form: 'notice',
    noticeKey: JSON.stringify(key), receiptVersion: receiptVersion(view)}, content: [{type: 'text', text}]});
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

// Keep recent calls verbatim. Only successful, archived simulator results
// can be replaced. Active jobs, failures and raw shell output have no such guarantee.
function archiveReference(root, receipt, name, view, recent) {
  const {operation_id, run, stage, state, contract_rev, state_rev} = receipt;
  if (name === 'benchforge_pipeline_run' || name === 'benchforge_pipeline_status') {
    if (!Number.isSafeInteger(view?.decision?.state_rev) || !Number.isSafeInteger(state_rev) ||
        state_rev >= view.decision.state_rev ||
        !sameWorkspacePath(root, run, view.run) || !retainedReceipt(root, receipt)) return;
    return {operation_id, full_receipt_in: receipt.full_receipt_in, run, stage, state, contract_rev, state_rev};
  }
  const {action, request_id, artifact_dir} = receipt;
  if (name !== 'benchforge_isaac_sim' || recent || !action ||
      (state !== 'SUCCEEDED' && !(action === 'guide' && state == null)) ||
      typeof artifact_dir !== 'string' || !operation_id) return;
  const file = path.join(artifact_dir, 'result.json');
  if (!retainedReceipt(root, {operation_id, full_receipt_in: file})) return;
  try {
    if (statSync(file).size > 2 * 1024 * 1024) return;
    const saved = JSON.parse(readFileSync(file, 'utf8'));
    if (saved.action !== action || saved.request_id !== request_id || saved.state !== state) return;
    const candidate = saved.s3_collection;
    const reference = {operation_id, full_receipt_in: file, action, request_id, state,
      samples_completed: receipt.samples_completed, episodes_completed: receipt.episodes_completed};
    if (candidate?.evidence) {
      const {evidence, template_id, candidates} = candidate;
      reference.s3_collection = {evidence, template_id, candidates, state: candidate.state};
    }
    return reference;
  } catch {
    return;
  }
}

// Use the native shadow-price and replacement protocol. A file pointer keeps
// structured output valid JSON and lets the model read detail on demand.
export function pruneReceipts(session, view, meter, canRetrieve = false, metrics) {
  if (!meter?.estimateMessage || !session.append) return 0;
  let saved = 0;
  let results = 0;
  const seen = new Map();
  for (const seq of [...session.surface.nodes].reverse()) {
    const event = session.eventAt(seq);
    if (event?.type !== 'tool/result') continue;
    results++;
    if (historicalReplacement(event)) continue;
    const {message, meta} = event.data;
    const receipt = meta?.benchforgeReceipt;
    if (!message || message.content.length !== 1 ||
        message.content[0].type !== 'text') continue;
    const repeated = canRetrieve && repeatedResult(session, event, seen);
    if (!repeated && (message.isError || message.content[0].text.length <= 8192)) continue;
    const file = !message.isError && receipt && archiveReference(session.header.cwd, receipt, meta.benchforgeInvocation?.resolved?.name,
      view, results <= 4);
    const reference = file || (canRetrieve && (repeated || results > 6) &&
      resultReference(session, event, seq, repeated));
    if (!reference) continue;
    const text = JSON.stringify({...reference, historical: true});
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
    if (metrics && reference.repeated) metrics.repeated_results++;
    saved += delta;
  }
  return saved;
}
