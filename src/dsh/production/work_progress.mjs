import {z} from 'zod';
import {createHash} from 'node:crypto';
import {canonicalToolName} from '../tools/invocation/identifiers.mjs';
import {historicalReplacement,toolReceipt,trajectoryCheckpoint} from './receipts.mjs';

export const ProgressState = z.object({
  progressSeq:z.number().optional(),
  receiptProgressSeq:z.number().optional(),
  receiptProgressKeys:z.array(z.string()).optional(),
  progressKeys:z.array(z.string()).optional(),
  progressMilestones:z.record(z.string(),z.array(z.string())).optional(),
  receiptMilestones:z.record(z.string(),z.array(z.string())).optional(),
  progressCalls:z.record(z.string(),z.object({name:z.string(),argumentKey:z.string()})).optional(),
  progressTrajectories:z.record(z.string(),z.object({samples:z.number(),episodes:z.number()})).optional(),
});

const localWrites = new Set(['write','edit','str_replace_editor']);
const receiptTools = new Set([
  'benchforge_pipeline_plan','benchforge_pipeline_run','benchforge_prepare','benchforge_layout',
  'benchforge_task_code','benchforge_scene_preview','benchforge_first_build_review',
  'benchforge_capture','benchforge_refine','benchforge_retry','benchforge_scene_status',
  'benchforge_scene_acceptance','benchforge_scene_evidence','benchforge_isaac_sim',
  'benchforge_stage_review','benchforge_wait',
]);
const parse = text => {try {return JSON.parse(text);} catch {return null;}};
const textOf = message => (message?.content || []).filter(block=>block.type==='text').map(block=>block.text).join('\n');
const identity = value => {
  const text = typeof value==='string' ? value : JSON.stringify(value ?? null);
  return createHash('sha256').update(text).digest('base64url');
};

function callInfo(name, raw) {
  if (typeof name!=='string') return;
  name = canonicalToolName(name);
  const args = typeof raw==='string' ? parse(raw) : raw;
  if (localWrites.has(name)) {
    const payload = args?.content ?? args?.new_string ?? args?.new_str ?? args?.command;
    if (payload===undefined || ['view','undo_edit'].includes(args?.command)) return;
    return {name,argumentKey:identity([args?.file_path || args?.path || '',identity(payload)])};
  }
  if (receiptTools.has(name)) return {name,argumentKey:name==='benchforge_task_code' ? identity(args?.code) : ''};
}

function milestone(call, receipt, checkpoint) {
  if (localWrites.has(call.name)) return call.argumentKey;
  if (!receipt || receipt.preflight_only === true || receipt.accepted===false && !receipt.watch?.accepted) return;
  if (receipt.exit_code && receipt.exit_code!==0 || receipt.returncode && receipt.returncode!==0) return;
  if (call.name==='benchforge_isaac_sim' && receipt.action==='collect_trajectories' && !checkpoint) return;
  const tasks = Array.isArray(receipt.tasks) ? receipt.tasks.map(row=>[
    row?.id ?? row?.task_id, row?.revision, row?.state, row?.quality?.scene_quality_passed,
    row?.failure?.stage, row?.failure?.code,
    row?.result?.samples_completed, row?.result?.episodes_completed,
  ]) : [];
  const artifacts = Array.isArray(receipt.artifacts) && receipt.artifacts.map(row=>
    typeof row==='string' ? row : [row.file,row.size ?? row.bytes,row.mtime_ns ?? row.mtime]);
  if (call.name==='benchforge_task_code' && !artifacts?.length) return;
  const result = receipt.production_acceptance || receipt.scene_acceptance || receipt.result;
  const facts = [receipt.plan, receipt.run, receipt.run_id, receipt.task_id, receipt.revision,
    receipt.job_id, receipt.request_id, receipt.job?.job_id, receipt.job?.request_id, receipt.job?.state,
    receipt.scene_id, receipt.scene_version_id, receipt.first_build_review_id ?? receipt.review_id,
    receipt.state, receipt.stage, receipt.completed, receipt.accepted_count, result?.passed,
    receipt.watch?.state, receipt.claimed, receipt.evidence_count, receipt.item_count, checkpoint,
    tasks?.length ? tasks : undefined, artifacts?.length ? artifacts : undefined];
  if (!facts.some(value=>value!==undefined && value!==null) && !call.argumentKey) return;
  return identity([...facts,call.argumentKey]);
}

// Keep replay protection with the resource rather than an evictable recent-call window.
function resourceIdentity(receipt) {
  const fields = [receipt.plan, receipt.run, receipt.run_id, receipt.task_id, receipt.revision,
    receipt.job_id, receipt.request_id, receipt.job?.job_id, receipt.job?.request_id,
    receipt.scene_id, receipt.scene_version_id, receipt.first_build_review_id ?? receipt.review_id];
  return identity(fields);
}

/** Reduce the same tool and host receipts for parent production and all workers. */
export function workProgress(state,event) {
  if (historicalReplacement(event)) return state;
  const data = event.data;
  if (event.type==='tool/call') {
    const call = callInfo(data.name,data.arguments);
    if (!call) return state;
    return {...state,progressCalls:{...state.progressCalls,[data.callId]:call}};
  }
  if (event.type==='user/message' && data.source?.preparationReady)
    return remember(state,'handoff:'+data.source.noticeKey,event.seq);
  const ptc = event.type==='tool/ptc-dispatch';
  if (!ptc && event.type!=='tool/result') return state;
  const message = ptc ? data : data.message;
  const id = message?.source?.callId || message?.toolCallId;
  const call = ptc ? callInfo(data.name,data.arguments) :
    callInfo(data.meta?.benchforgeInvocation?.resolved?.name,data.meta?.benchforgeInvocation?.resolved?.arguments) ||
      state.progressCalls?.[id];
  if (!call) return state;
  const calls = {...state.progressCalls};
  delete calls[id];
  let next = {...state,progressCalls:calls};
  if (message?.isError || data.error) return next;
  const receipt = localWrites.has(call.name) ? null : toolReceipt(call.name,parse(textOf(message)),data.meta);
  const sampled = trajectoryCheckpoint(call.name,receipt);
  let checkpoint;
  if (sampled) {
    const requestKey = 'trajectory:' + sampled.request;
    const previous = state.progressTrajectories?.[requestKey] || {samples:0,episodes:0};
    checkpoint = {request:sampled.request,samples:Math.max(previous.samples,sampled.samples),
      episodes:Math.max(previous.episodes,sampled.episodes)};
    next = {...next,progressTrajectories:{...state.progressTrajectories,
      [requestKey]:{samples:checkpoint.samples,episodes:checkpoint.episodes}}};
  }
  const key = milestone(call,receipt,checkpoint);
  const resource = receipt ? resourceIdentity(receipt) : undefined;
  const progressed = key ? remember(next,call.name+':'+key,event.seq,resource) : next;
  if (!receipt || localWrites.has(call.name)) return progressed;
  const native = {...receipt};
  delete native.artifacts;
  const nativeKey = milestone({...call,argumentKey:''},native,checkpoint);
  if (!nativeKey) return progressed;
  const receiptKey = call.name+':'+nativeKey;
  const recent = progressed.receiptProgressKeys || [];
  const milestones = progressed.receiptMilestones?.[resource] || [];
  return recent.includes(receiptKey) || milestones.includes(receiptKey) ? progressed :
    {...progressed,receiptProgressSeq:event.seq,
      receiptProgressKeys:[...recent.slice(-95),receiptKey],
      receiptMilestones:{...progressed.receiptMilestones,[resource]:[...milestones,receiptKey]}};
}
function remember(state,key,seq,resource) {
  const recent = state.progressKeys || [];
  const milestones = resource ? state.progressMilestones?.[resource] || [] : [];
  if (recent.includes(key) || milestones.includes(key)) return state;
  return {...state,progressSeq:seq,progressKeys:[...recent.slice(-95),key],
    ...(resource ? {progressMilestones:{...state.progressMilestones,[resource]:[...milestones,key]}} : {})};
}
