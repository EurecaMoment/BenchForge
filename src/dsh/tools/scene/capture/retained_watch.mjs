/** A retained capture is keyed by its frozen scene revision and batch, not a poll or tool call. */
export function retainedCapture(name, receipt) {
  if (name !== 'benchforge_isaac_sim' || receipt?.action !== 'capture_views') return null;
  const {source_task_id:task,source_revision:revision,requested_batch_id:batch,operation_id:operation,state} = receipt;
  if (!/^sf_[\w-]+\.scene\d+$/.test(task || '') || !Number.isInteger(revision) || revision < 0 ||
      !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$/.test(batch || '') ||
      !/^[a-f0-9]{16}$/.test(operation || '') || !['pending','completed','failed'].includes(state)) return null;
  return {run_id:['retained',task,revision,batch].join(':'),operation,state,task,revision,batch};
}

export function retainedObservation(capture, value) {
  if (value.source_task_id !== capture.task || value.source_revision !== capture.revision ||
      value.requested_batch_id !== capture.batch || !Array.isArray(value.jobs) || !value.jobs.length)
    throw Error('Retained capture observation differs from the original submission');
  const failed = value.jobs.some(job=>['FAILED','CANCELLED','INTERRUPTED'].includes(job.state));
  const finished = value.jobs.every(job=>job.state === 'SUCCEEDED');
  const state = failed ? 'FAILED_FINAL' : finished ? 'SUCCEEDED' : 'RUNNING';
  return {run_id:capture.run_id,state,terminal:failed || finished,tasks:[{
    id:capture.task,revision:capture.revision,workflow:'retained_views',state,
    result:{jobs:value.jobs,resume:value.resume,operation_id:capture.operation},
  }]};
}

/** Trajectories keep advancing the original scoped checkpoint until the official episode is registered. */
export function checkpointedCapture(name, receipt) {
  if (name !== 'benchforge_isaac_sim') return null;
  if (receipt?.action !== 'collect_trajectories') return retainedCapture(name,receipt);
  const {request_id:request,state,samples_completed:samples,samples_total:total} = receipt;
  if (typeof request !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}$/.test(request) ||
      !['RUNNING','SUCCEEDED','BLOCKED'].includes(state) ||
      !Number.isInteger(samples) || samples<0 || samples>64 ||
      (total!=null && (!Number.isInteger(total) || total<samples || total>64))) return null;
  return {run_id:'trajectory:'+request,request,task:request,
    state:state==='RUNNING' ? 'pending' : state==='SUCCEEDED' ? 'completed' : 'failed'};
}

export function checkpointedCaptureId(run) {
  return typeof run==='string' && (run.startsWith('retained:') || run.startsWith('trajectory:'));
}

export function trajectoryObservation(capture, receipt) {
  const observed=checkpointedCapture('benchforge_isaac_sim',receipt);
  if (!observed || observed.run_id!==capture.run_id || !Array.isArray(receipt.episodes))
    throw Error('Trajectory observation differs from the original checkpoint');
  const state=receipt.state==='BLOCKED' ? 'FAILED_FINAL' : receipt.state;
  const {samples_completed,samples_total,episodes,resume,failure,after_renderer_update}=receipt;
  const handoff = state === 'SUCCEEDED' ? trajectoryHandoff(receipt) : {};
  return {run_id:capture.run_id,state,terminal:state!=='RUNNING',tasks:[{
    id:capture.request,workflow:'native_trajectory',state,
    result:{samples_completed,samples_total,episodes_completed:episodes.length,...handoff,
      ...(failure && {failure}),...(after_renderer_update && {after_renderer_update}),
      resume:resume || {action:'collect_trajectories',request_id:capture.request}},
  }]};
}

// Only forward the references produced for this exact registered route. Keep
// frames and simulator internals in the original scoped operation.
function trajectoryHandoff(receipt) {
  const candidate = receipt.s3_collection;
  if (candidate?.state === 'BLOCKED') {
    return {s3_collection: {state: candidate.state, check: candidate.check, issue: candidate.issue}};
  }
  if (candidate?.state === 'candidate' && typeof candidate.evidence === 'string' && candidate.evidence) {
    const {template_id, evidence, candidates} = candidate;
    return {s3_collection: {state: candidate.state, template_id, evidence, candidates}};
  }
  const ids = receipt.episodes.map(episode => episode.id);
  const key = receipt.body_collection ? 'body_collection' : 'camera_collection';
  const group = receipt[key];
  if (group && typeof group.task_id === 'string' && Number.isSafeInteger(group.revision) &&
      group.revision >= 0 && ids.length && Array.isArray(group.native_episode_ids) &&
      group.native_episode_ids.length === ids.length &&
      ids.every((id, i) => /^trajectory-[0-9a-f]{32}$/.test(id) && id === group.native_episode_ids[i])) {
    return {[key]: {task_id: group.task_id, revision: group.revision, native_episode_ids: ids}};
  }
  if (receipt.history_source?.native_episode_id && ids.includes(receipt.history_source.native_episode_id)) {
    const {native_episode_id, category, action_sample_ends} = receipt.history_source;
    return {history_source: {native_episode_id, category, action_sample_ends}};
  }
  return {};
}
