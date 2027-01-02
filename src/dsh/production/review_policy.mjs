import {assignedSceneTool, childPreview} from '../presets/subagent_policy.mjs';
import path from 'node:path';
import {createStageReviewReader,reviewReadConfig} from './reviews.mjs';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import Schema from '@deepseek-ai/schemastery';
import {HarnessError} from '@deepseek-ai/dsh-error';
import {stageName} from './stages.mjs';
import {runWithAccessScope} from '../access/context.mjs';

export const name = 'benchforge-review-policy';
export const inject = ['tools', 'benchforgeAccess'];
export const Config = Schema.object(reviewReadConfig);

const pending = new Set(['waiting_user', 'paused', 'needs_input', 'check_failed']);
const reads = new Set(['benchforge_history_result', 'benchforge_segment_read', 'benchforge_tool_schema', 'benchforge_workflow_guide', 'read', 'read_image', 'read_file', 'list_directory', 'list_files', 'glob', 'grep',
  'search', 'web_search', 'web_fetch', 'fetch', 'present', 'todo', 'todo_write', 'todowrite', 'think',
  'ask_user_question', 'skill', 'read_resource', 'list_resources', 'timeline_tree', 'timeline_tasks',
  'benchforge_pipeline_catalog', 'benchforge_pipeline_status', 'benchforge_pipeline_artifacts',
  'benchforge_scene_status', 'benchforge_scene_evidence', 'benchforge_wait', 'benchforge_scene_catalog',
  'benchforge_scene_preflight', 'benchforge_scene_acceptance']);
const localTools = new Set(['bash', 'subagent', 'benchforge_task_code', 'benchforge_scene_preview']);
const writes = new Set(['write', 'edit', 'str_replace_editor']);
const inspections = new Set(['guide', 'capabilities', 'status', 'catalog', 'assets', 'wait', 'download']);

/** Determine whether writes affect only editable task drafts, preventing modification of frozen review and operation records. */
function draftWrite(exec, workspace) {
  if (!writes.has(exec.name)) return false;
  const args = exec.arguments || {}, target = args.file_path || args.path;
  if (typeof target !== 'string') return false;
  const api = /^[A-Za-z]:[\\/]/.test(workspace) ? path.win32 : path.posix;
  const relative = api.relative(workspace, api.resolve(workspace, target));
  // Drafts stay in task/preparation folders; a tool must not edit the persisted
  // review ledger, frozen operation receipts or runtime configuration to resume.
  return !api.isAbsolute(relative) && /^(tasks|synthesis)[\\/]/.test(relative);
}

/** Allow read, draft edit, and stop operations when the review gate is active, returning rejection reasons for other progression operations. */
function localOperation(exec) {
  return localTools.has(exec.name) || exec.name === 'benchforge_prepare' &&
    ['start', 'append_inputs'].includes(exec.arguments?.action || 'start');
}

export function reviewDenial(exec, review, workspace, {assigned = false, local = false} = {}) {
  if (!review || !pending.has(review.state)) return;
  if (review.state !== 'paused') {
    if (childPreview(exec) || local) return;
    const stage = Number(/^S([1-5])$/.exec(review.stage)?.[1]);
    if (assigned && stage >= 2) return;
  }
  const args = exec.arguments || {};
  if (exec.name === 'str_replace_editor' && args.command === 'view') return;
  if (reads.has(exec.name) || draftWrite(exec, workspace)) return;
  if (exec.name === 'benchforge_cancel') return; // Stopping existing work never advances a stage.
  if (exec.name === 'benchforge_pipeline_plan') return; // Validated drafts/revisions are domain-owned.
  if (exec.name === 'benchforge_prepare' && args.action === 'status') return;
  if (exec.name === 'benchforge_task_code' && ['status', 'artifacts', 'screen'].includes(args.action)) return;
  if (exec.name === 'benchforge_stage_review' &&
      ['status', 'wait', 'pause', 'acknowledge', 'open', 'retry'].includes(args.action || 'status')) return;
  if (exec.name === 'benchforge_isaac_sim' && (inspections.has(args.action) || args.action === 'cancel')) return;
  const progress = review.state === 'check_failed'
    ? `Artifact self-check failed: ${review.check_failure?.error || 'Read check results, fix, and retry'}.`
    : review.state === 'paused' ? 'User paused; progression requires user continuation.'
    : review.state === 'needs_input' ? 'Acknowledge only after pending user instructions are implemented.'
    : review.continuation_mode==='manual' ? 'Display the current artifact and wait for the user to select continuation in the workbench.'
    : review.continuation_mode==='automatic' ? 'Backend proceeds immediately after artifact inspection passes.'
    : `Self-checks completed: ${review.checks_completed || 0}/3, waits completed: ${review.waits_completed || 0}/3, remaining seconds this round: ${review.remaining_seconds || 0}; the backend automatically continues after three successful rounds.`;
  return {
    reason: `${review.stage} ${stageName(review.stage)} review is not yet complete (${review.state}). ${progress} Display real artifacts and use benchforge_stage_review to read, wait, or handle user instructions. You can read and edit drafts under tasks/, but formal submissions dependent on this stage must wait for approval.`,
    info: {name: 'ProductionReviewError', code: 'STAGE_REVIEW_PENDING'},
  };
}

/** Read the actual production owner's review status along the parent session chain while preserving the execution sub-session's own draft ownership. */
export function createReviewPolicy({readReview, agents, sessions, access, localReview} = {}) {
  return async exec => {
    const execution = exec.agent?.session?.header;
    if (!execution?.cwd) return;
    const assigned = Boolean(assignedSceneTool(exec, access));
    const local = localOperation(exec);
    const options = {assigned, local};
    const paused = {stage: '', state: 'paused'};
    if (!reviewDenial(exec, paused, execution.cwd, options)) return;
    let header = execution, owner = exec.agent.id;
    const seen = new Set([owner]);
    while (header.parentSession && !seen.has(header.parentSession)) {
      owner = header.parentSession;
      seen.add(owner);
      header = (agents?.get(owner)?.session || sessions?.get(owner))?.header;
      if (!header) {
        try { header = access?.storedHeader?.(owner); }
        catch (error) {
          if (error.code !== 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED') throw error;
        }
      }
      if (!header) break;
    }
    const cached = localReview?.(owner);
    if (cached?.state === 'paused') return reviewDenial(exec, cached, execution.cwd, options);
    // Draft tools use native sandbox permissions; formal tools still check
    // the authoritative pause and any gate the operation depends on.
    if (local || childPreview(exec)) return;
    const pending = {stage: '', state: 'needs_input'};
    if (!header?.cwd) {
      const denial = reviewDenial(exec, pending, execution.cwd, options);
      return denial && {...denial, reason: 'The verified parent review identity is unavailable. Draft tools remain available.'};
    }
    try {
      const request = () => readReview(header.cwd, owner, Date.now(), exec.signal);
      if (owner === exec.agent.id) return reviewDenial(exec, await request(), execution.cwd, options);
      const scope = await access.scopeForHeader(header);
      if (scope.session_id !== owner || scope.root_path !== header.cwd)
        throw new Error('The parent review identity does not match its workspace.');
      return reviewDenial(exec, await runWithAccessScope(scope, request), execution.cwd, options);
    } catch (error) {
      exec.signal?.throwIfAborted();
      const unavailable = !error.code || error.code === 'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE';
      return {reason: unavailable
        ? 'The stage review service is temporarily unavailable. Retry the formal submission after it recovers.'
        : error.message,
        info:{name:'StageReviewError',code:error.code||'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'}};
    }
  };
}

/** Install review policies at asynchronous tool execution boundaries, using the latest state to intercept production advancement during pauses. */
export function apply(ctx,config) {
  const environment=launchEnvironmentOf(ctx);
  const reader=createStageReviewReader({...config,/** Read the review service configuration reference from the trusted host startup environment. */ getEnvironmentValue:name=>environment.get(name)?.value});
  const review=createReviewPolicy({
    readReview:reader.latest, agents:ctx.get('agents'), sessions:ctx.get('sessions'), access:ctx.benchforgeAccess,
    localReview: id => ctx.get('benchforgeSessions')?.localReview?.(id),
  });
  // Tool guards are synchronous. Read at the async dispatch boundary, after
  // approval, so a paused review cannot be bypassed by a cached decision.
  ctx.on('tools/execute',/** Read the review decision before native tool execution, prioritize cancellation, and return the rejection reason as a host error. */ async(exec,next)=>{
    const denial=await review(exec);
    exec.signal.throwIfAborted();
    if(denial)throw new HarnessError(denial.reason,denial.info.code);
    return next();
  });
}
