import path from 'node:path';

/** Native history replacements update presentation without executing new work. */
export function historicalReplacement(event) {
  return event.surfaceOp === 'replace' || event.surfaceOp?.op === 'replace';
}

const workflowTools=new Set(['benchforge_pipeline_plan','benchforge_pipeline_run','benchforge_pipeline_status','benchforge_stage_review']);

/** Read the same validated native sampling checkpoint in every progress projection. */
export function trajectoryCheckpoint(name, receipt) {
  if (name !== 'benchforge_isaac_sim' || receipt?.action !== 'collect_trajectories') return null;
  const {request_id:request, samples_completed:samples} = receipt;
  const episodes = Array.isArray(receipt.episodes) ? receipt.episodes.length : receipt.episodes_completed;
  if (typeof request !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}$/.test(request) ||
      !Number.isInteger(samples) || samples < 0 || samples > 64 ||
      !Number.isInteger(episodes) || episodes < 0 || episodes > 32) return null;
  return {request, samples, episodes};
}

// A successful formal receipt is also carried in metadata when the host shortens its presentation.
export function toolReceipt(name, parsed, meta) {
  const summary=meta?.benchforgeReceipt;
  const receipt=workflowTools.has(name) || name==='benchforge_isaac_sim' && ['collect_trajectories','collect_trajectory_batch'].includes(summary?.action)
    ? summary : null;
  if(!receipt)return parsed ?? null;
  return parsed && typeof parsed==='object' && !Array.isArray(parsed) ? {...receipt,...parsed} : receipt;
}

export function sameWorkspacePath(workspace, submitted, active) {
  if(!submitted || !active || typeof submitted!=='string' || typeof active!=='string')return false;
  if(submitted===active)return true;
  if(!workspace)return false;
  const paths=/^(?:[A-Za-z]:[\\/]|\\\\)/.test(workspace) ? path.win32 : path.posix;
  if(!paths.isAbsolute(workspace))return false;
  return paths.relative(paths.resolve(workspace,submitted),paths.resolve(workspace,active))==='';
}

// A status read may be the first surviving receipt after submission. Bind only
// the reviewed plan's default run, or the exact run already recorded by the host.
export function boundRunStatus(workspace, receipt, run, plan) {
  if(!receipt?.run || receipt.preflight_only)return false;
  if(run)return sameWorkspacePath(workspace,receipt.run,run);
  if(receipt.production_contract!=='benchforge.production-stages/v1' ||
     !sameWorkspacePath(workspace,receipt.source_plan,plan))return false;
  const paths=/^(?:[A-Za-z]:[\\/]|\\\\)/.test(workspace) ? path.win32 : path.posix;
  return sameWorkspacePath(workspace,receipt.run,paths.join(paths.dirname(plan),'pipeline_run'));
}

export function completedRunStatus(workspace, receipt, run, plan) {
  return receipt?.state==='completed' && boundRunStatus(workspace, receipt, run, plan);
}

export function newPlanAfterCompletion(workspace, receipt, previousPlan) {
  return receipt?.state==='planned' && receipt.production_contract==='benchforge.production-stages/v1' &&
    ['new_task','user_edit'].includes(receipt.review_revision?.kind) && Boolean(receipt.plan) &&
    !sameWorkspacePath(workspace,receipt.plan,previousPlan) && receipt.stage_review?.stage==='S1' &&
    sameWorkspacePath(workspace,receipt.stage_review.artifact,receipt.plan);
}
