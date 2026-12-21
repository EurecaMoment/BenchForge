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
const reads = new Set(['read', 'read_image', 'read_file', 'list_directory', 'list_files', 'glob', 'grep',
  'search', 'web_search', 'web_fetch', 'fetch', 'present', 'todo', 'todo_write', 'todowrite', 'think',
  'ask_user_question', 'skill', 'read_resource', 'list_resources', 'timeline_tree', 'timeline_tasks',
  'benchforge_pipeline_catalog', 'benchforge_pipeline_status', 'benchforge_pipeline_artifacts',
  'benchforge_scene_status', 'benchforge_scene_evidence', 'benchforge_wait', 'benchforge_scene_catalog',
  'benchforge_scene_preflight', 'benchforge_scene_acceptance']);
const localTools = new Set(['bash', 'subagent', 'benchforge_task_code', 'benchforge_scene_preview']);
const writes = new Set(['write', 'edit', 'str_replace_editor']);
const inspections = new Set(['guide', 'capabilities', 'status', 'catalog', 'assets', 'wait', 'download']);

/** 判断写入是否仅影响允许修改的任务草稿，防止修改已冻结的复核与操作记录。 */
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

/** 在复核门禁有效时允许读取、草稿编辑及停止操作，返回其他推进操作的拒绝原因。 */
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
  if (exec.name === 'benchforge_stage_review' &&
      ['status', 'wait', 'pause', 'acknowledge', 'open', 'retry'].includes(args.action || 'status')) return;
  if (exec.name === 'benchforge_isaac_sim' && (inspections.has(args.action) || args.action === 'cancel')) return;
  const progress = review.state === 'check_failed'
    ? `产物自检失败：${review.check_failure?.error || '读取检查结果并修复后 retry'}。`
    : review.state === 'paused' ? '用户已暂停，须用户继续后才能推进。'
    : review.state === 'needs_input' ? '有待处理的用户指令，落实后再 acknowledge。'
    : review.continuation_mode==='manual' ? '展示当前产物，等待用户在工作台选择继续。'
    : review.continuation_mode==='automatic' ? '产物检查通过后由后端立即继续。'
    : `已完成自检 ${review.checks_completed || 0}/3、等待 ${review.waits_completed || 0}/3，本轮剩余 ${review.remaining_seconds || 0} 秒；三轮通过后由后端自动继续。`;
  return {
    reason: `${review.stage} ${stageName(review.stage)} 的审核尚未结束（${review.state}）。${progress}展示真实产物并用 benchforge_stage_review 读取、等待或处理用户指令。可读取和编辑 tasks/ 下的准备稿，依赖该阶段的正式提交须等放行。`,
    info: {name: 'ProductionReviewError', code: 'STAGE_REVIEW_PENDING'},
  };
}

/** 沿父会话链读取实际生产负责人的复核状态，同时保留执行子会话自己的草稿归属。 */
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
      return {reason: 'The stage review service is temporarily unavailable. Retry the formal submission after it recovers.',
        info:{name:'StageReviewStorageError',code:error.code||'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE'}};
    }
  };
}

/** 在异步工具执行边界安装复核策略，使用最新状态拦截暂停期间的生产推进。 */
export function apply(ctx,config) {
  const environment=launchEnvironmentOf(ctx);
  const reader=createStageReviewReader({...config,/** 从可信宿主启动环境中读取复核服务配置引用。 */ getEnvironmentValue:name=>environment.get(name)?.value});
  const review=createReviewPolicy({
    readReview:reader.latest, agents:ctx.get('agents'), sessions:ctx.get('sessions'), access:ctx.benchforgeAccess,
    localReview: id => ctx.get('benchforgeSessions')?.localReview?.(id),
  });
  // Tool guards are synchronous. Read at the async dispatch boundary, after
  // approval, so a paused review cannot be bypassed by a cached decision.
  ctx.on('tools/execute',/** 在原生工具执行前读取复核决定，取消优先并把拒绝原因作为宿主错误返回。 */ async(exec,next)=>{
    const denial=await review(exec);
    exec.signal.throwIfAborted();
    if(denial)throw new HarnessError(denial.reason,denial.info.code);
    return next();
  });
}
