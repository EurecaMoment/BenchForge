
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import path from 'node:path';

async function owned(root, value) {
  if (typeof value !== 'string') throw new Error('A formal S5 receipt path is required');
  const resolved = path.resolve(root, value);
  if (!resolved.startsWith(root + path.sep) || await fs.realpath(resolved) !== resolved)
    throw new Error('S5 review work must belong to the managed workspace');
  return resolved;
}

async function json(root, value) {
  return JSON.parse(await fs.readFile(await owned(root, value), 'utf8'));
}

const queueSchema = 'benchforge.s5-review-queue/v1';
const queueFilename = '.benchforge-s5-review-queue.json';

export function nextReadyQueueRetry(queue, now = Date.now()) {
  const deadlines = Object.values(queue?.items || {})
    .filter(item => item?.state === 'waiting' && item.retryable === true)
    .map(item => typeof item.retry_at === 'number' ? item.retry_at : Date.parse(item.retry_at))
    .filter(Number.isFinite);
  const retryAt = deadlines.length ? Math.min(...deadlines) : null;
  return {retryAt, due: retryAt !== null && retryAt <= now};
}

function targetKey(root, target, run) {
  return JSON.stringify({run, plan:path.resolve(root, target.plan)});
}

async function queueFile(root, target) {
  const run = await owned(root, target.run);
  const file = path.join(run, queueFilename);
  try {
    const info = await fs.lstat(file);
    if (!info.isFile() || info.isSymbolicLink()) throw new Error('S5 queue state is not a regular file');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  return {run, file};
}

export async function loadReviewQueueState(root, target) {
  const {run, file} = await queueFile(root, target);
  let saved;
  try { saved = JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return {jobs:[], seals:0, attempts:0, nextAdvance:0, advancePending:false}; throw error; }
  if (saved.schema !== queueSchema) throw new Error('S5 queue state schema is unsupported');
  if (saved.targetKey !== targetKey(root, target, run)) return {jobs:[], seals:0, attempts:0, nextAdvance:0, advancePending:false};
  if (!Array.isArray(saved.jobs)) throw new Error('S5 queue state jobs are invalid');
  return {jobs:saved.jobs, seals:Number.isSafeInteger(saved.seals) ? saved.seals : 0,
    attempts:Number.isSafeInteger(saved.attempts) ? saved.attempts : 0,
    nextAdvance:Number.isFinite(saved.nextAdvance) ? saved.nextAdvance : 0,
    advancePending:saved.advancePending === true};
}

export async function saveReviewQueueState(root, target, record) {
  const {run, file} = await queueFile(root, target);
  const jobs = [...record.jobs].map(([key, job]) => [key, {
    state:job.state, reportRevision:job.reportRevision, child_id:job.child_id, retryAfter:job.retryAfter,
    activationAt:job.activationAt, acceptedAt:job.acceptedAt, submittedAt:job.submittedAt, sealedAt:job.sealedAt,
    reason:job.reason, stop:job.stop, attempts:job.attempts, exhausted:job.exhausted,
    exhaustionReported:job.exhaustionReported,
    startedAt:job.startedAt, finishedAt:job.finishedAt, durationMs:job.durationMs,
  }]);
  const saved = {schema:queueSchema, targetKey:targetKey(root, target, run), updatedAt:new Date().toISOString(),
    seals:record.seals || 0, attempts:record.attempts || 0, nextAdvance:record.nextAdvance || 0,
    advancePending:record.advancePending === true, jobs};
  const temporary = file + '.' + randomUUID() + '.tmp';
  try {
    await fs.writeFile(temporary, JSON.stringify(saved), {flag:'wx', mode:0o600});
    await fs.rename(temporary, file);
  } finally {
    await fs.unlink(temporary).catch(error=>{if(error.code!=='ENOENT')throw error;});
  }
}

export async function reviewWork(root, target) {
  const run = await owned(root, target.run);
  const state = await json(root, path.join(run, 'state.json'));
  if (state.state === 'completed' || state.execution_mode !== 'production' ||
      path.resolve(root, state.source_plan || '') !== path.resolve(root, target.plan) ||
      path.resolve(root, state.run_path || '') !== run) return [];
  const groups = [];
  for (const [name, value] of Object.entries(state.steps || {})) {
    if (!['needs_input', 'needs_evidence'].includes(value.state) || !value.result?.item_quality) continue;
    const defaultDataset = await owned(root, value.result.dataset);
    const reportFile = await owned(root, value.result.item_quality);
    // The compact run projection intentionally omits per-item review routing.
    // The committed package receipt records which dataset owns each sealed
    // item: an unchanged item retains its original S4 identity after repairs.
    let routes = value.result.item_review_datasets || {};
    if (/^[A-Za-z0-9_-]+$/.test(name)) {
      const full = await json(root, path.join(run, 'steps', name, 'result.json')).catch(error => {
        if (error.code === 'ENOENT') return null;
        throw error;
      });
      if (full && path.resolve(root, full.item_quality || '') === reportFile)
        routes = full.item_review_datasets || routes;
    }
    const datasets = new Map([[defaultDataset, defaultDataset]]);
    const report = await json(root, reportFile);
    const stat = await fs.stat(reportFile, {bigint:true});
    const reportRevision = `${stat.mtimeNs}:${stat.size}`;
    if (report.schema !== 'benchforge.delivery-quality/batch-v5') continue;
    const jobs = [];
    for (const issue of report.issues || []) {
      if (!['independent_review','blind_answer_disagreement'].includes(issue.check) ||
          !/^item_[0-9]+$/.test(issue.item_id)) continue;
      const declared = routes[issue.item_id] || defaultDataset;
      if (!datasets.has(declared)) datasets.set(declared, await owned(root, declared));
      const dataset = datasets.get(declared);
      const required=issue.check==='blind_answer_disagreement' ? ['full'] : (issue.required || []);
      for (const entry of required) {
        const omitted = Number.isSafeInteger(entry) && entry >= 0 ? entry
          : typeof entry === 'string' && /^omit:(\d+)$/.test(entry) ? Number(entry.slice(5)) : null;
        if (entry !== 'full' && omitted === null) continue;
        jobs.push({dataset, item_id: issue.item_id, ...(omitted !== null ? {omit: omitted} : {}), reportRevision});
      }
    }
    if (jobs.length) groups.push({jobs, otherIssues: (report.issues || []).filter(
      issue => !['independent_review','blind_answer_disagreement'].includes(issue.check)).length});
  }
  // Complete deliverable shards as soon as their last real review returns.
  // Keep all review work, prioritizing shards with no other unmet checks.
  groups.sort((a,b)=>(Number(a.otherIssues>0)-Number(b.otherIssues>0)) || a.jobs.length-b.jobs.length);
  return [...new Map(groups.flatMap(group=>group.jobs).map(job=>[jobKey(job),job])).values()];
}

// Join only the outstanding jobs in the current formal report. Historical
// queue rows may describe an earlier public packet or a different plan.
export async function reviewProgress(root, target) {
  if (!target) return {state:'no_active_review', next:'Check the current production receipt.'};
  const work = await reviewWork(root, target);
  const queue = await loadReviewQueueState(root, target);
  const saved = new Map(queue.jobs);
  const counts = {};
  const attention = [];
  for (const job of work) {
    const entry = saved.get(jobKey(job));
    const state = entry?.reportRevision === job.reportRevision ? entry.state : 'pending';
    counts[state] = (counts[state] || 0) + 1;
    if (['review_retry_exhausted','review_missing','review_format_invalid','failed'].includes(state)
        && attention.length < 8) {
      attention.push({item_id:job.item_id, omit:job.omit, state, reason:entry.reason,
        attempts:entry.attempts, exhausted:entry.exhausted});
    }
  }
  return {state:'review_snapshot', outstanding:work.length, counts, attention,
    advance_pending:queue.advancePending, next:attention.length
      ? 'Inspect the listed findings in the current package receipt before choosing a repair.'
      : work.length ? 'The host collects independent reviews and rechecks the package. Continue other ready work or await its receipt.'
        : 'Use the pipeline receipt for other checks and formal delivery.'};
}

function jobKey({dataset, item_id, omit}) {
  return JSON.stringify({dataset, item_id, omit});
}

function exhaustedReview(job) {
  return job?.state === 'review_retry_exhausted' ||
    (job?.exhausted === true && ['review_missing', 'review_format_invalid'].includes(job.state));
}

export function attachReviewQueue(ctx, {review, advance, scopeFor,
  targetFor = session => ctx.get('benchforgeSessions')?.qualityTarget?.(session),
  limit = 8, globalReviewLimit = 8, sealBatchSize = 4, dispatchParallel = 4, onProgress}) {
  const parents = new Map();
  const writes = new Set();
  const activeReviews = new Set();
  const logger = ctx.logger('benchforge-s5-review');
  const lifetime = new AbortController();
  const terminals = new Set(['reviewed', 'already_reviewed', 'review_missing', 'review_format_invalid', 'review_retry_exhausted', 'failed']);
  const status = new Set(['idle', 'completed', 'inactive', 'terminated']);
  const isActive = id => {
    const agent = id && ctx.agents.get(id);
    return Boolean(agent && (agent.status === 'running' || agent.inbox?.nextTurn?.length || agent.inbox?.nextStep?.length));
  };
  const scheduleDelayMs = 750;

  // Dispatch and replay can finish concurrently. Commit snapshots in order
  // so an older write cannot restore an already reconciled job on restart.
  function persist(root, target, record) {
    if (lifetime.signal.aborted) return Promise.resolve();
    const write = () => saveReviewQueueState(root, target, record);
    const saving = record.saving ? record.saving.then(write, write) : write();
    record.saving = saving;
    writes.add(saving);
    const settled = () => writes.delete(saving);
    saving.then(settled, settled);
    return saving;
  }

  function replayReady(parent, record, root, target, scope, signal, due = false, exhausted = []) {
    if (record.advancing || (!record.seals && !due && !exhausted.length && !record.advancePending) || signal.aborted ||
        Date.now() < (record.nextAdvance || 0)) return;
    const seals = record.seals;
    record.advancePending = true;
    record.advancing = Promise.resolve().then(async () => {
      await persist(root, target, record);
      if (signal.aborted || parents.get(parent.id) !== record) return;
      const result = await advance(root,target,parent,signal,scope);
      if (!result?.executor_active) {
        record.seals = Math.max(0, record.seals - seals);
        for (const entry of exhausted) entry.exhaustionReported = true;
        record.advancePending = false;
        record.nextAdvance = 0;
      } else record.nextAdvance = Date.now() + 5000;
    }).catch(error => {
      if (!signal.aborted) {
        record.seals = Math.max(record.seals, seals);
        record.advancePending = true;
        record.nextAdvance = Date.now() + 10000;
        logger.warn(error);
      }
    }).finally(async () => {
      record.advancing = null;
      if (!signal.aborted && parents.get(parent.id) === record) {
        await persist(root, target, record).catch(error=>logger.warn(error));
        schedule(parent);
      }
    });
  }

  function schedule(parent, child, delayMs = scheduleDelayMs, immediate = false) {
    if (lifetime.signal.aborted || !parent) return;
    const target = targetFor(parent.session);
    if (!target) return;
    const key = JSON.stringify(target);
    let record = parents.get(parent.id);
    if (!record || record.key !== key) {
      record = {key, jobs: new Map(), children: new Set(), seals: 0, ready: true, attempts: 0,
        nextAdvance:0, nextRetryAt:null, restored:false, advancePending:false};
      parents.set(parent.id, record);
    }
    if (child?.id) record.children.add(child.id);
    else record.ready = true;
    if (record.timer) {
      if (!immediate) return;
      clearTimeout(record.timer);
      record.timer = null;
    }
    if (record.running) {
      if (immediate) record.ready = true;
      return;
    }
    record.timer = setTimeout(async () => {
      record.timer = null;
      record.running = true;
      let root;
      try {
        if (lifetime.signal.aborted || parents.get(parent.id) !== record) return;
        const current = targetFor(parent.session);
        if (JSON.stringify(current) !== key) return;
        const {signal} = lifetime;
        const scope = await scopeFor(parent.session.header);
        if (scope.session_id !== parent.id) throw new Error('Blind review scope differs from the current parent');
        root = await fs.realpath(scope.root_path);
        if (!record.restored) {
          const saved = await loadReviewQueueState(root, target);
          record.jobs = new Map([...saved.jobs, ...record.jobs]);
          record.seals = Math.max(record.seals, saved.seals);
          record.attempts = Math.max(record.attempts, saved.attempts);
          record.nextAdvance = Math.max(record.nextAdvance, saved.nextAdvance || 0);
          record.advancePending = saved.advancePending;
          record.restored = true;
          for (const job of record.jobs.values()) if (job.child_id && isActive(job.child_id)) activeReviews.add(job.child_id);
        }
        const jobs = await reviewWork(root, target);
        const pipelineState = await json(root, path.join(target.run, 'state.json'));
        const retry = nextReadyQueueRetry(pipelineState.ready_queue);
        record.nextRetryAt = retry.retryAt;
        await onProgress?.(parent.id,{phase:'selecting',required:jobs.length,
          active:[...record.jobs.values()].filter(job=>isActive(job.child_id)).length,
          waiting:[...record.jobs.values()].filter(job=>job.state==='waiting').length,
          collected:record.seals,advancing:Boolean(record.advancing),processed:0});
        const settled = new Set(record.children);
        record.children.clear();
        record.ready = false;
        const available = jobs.filter(job=>{
          const latest = record.jobs.get(jobKey(job));
          // A repaired public packet may reuse its item ID and dataset path.
          // The verifier checks the actual packet and its own attempt budget.
          return !latest || (terminals.has(latest.state) ? latest.reportRevision !== job.reportRevision
            || latest.state === 'failed' && Date.now() >= latest.retryAfter
            : settled.has(latest.child_id) || !isActive(latest.child_id));
        });
        // Do not fill the entire child queue when a parent already has reviews in flight.
        const waiting = [...record.jobs.values()].filter(job=>job.child_id && !terminals.has(job.state) &&
          isActive(job.child_id)).length;
        const globalActive = [...activeReviews].filter(isActive).length;
        // Completed reviews can be reclaimed without consuming new worker slots.
        // Process every just-settled child before considering additional dispatch.
        const readyToCollect = job => {
          const previous = record.jobs.get(jobKey(job));
          return previous?.child_id && (settled.has(previous.child_id) ||
            previous.state === 'accepted' && !isActive(previous.child_id));
        };
        const completed = available.filter(readyToCollect);
        const pending = available.filter(job=>!readyToCollect(job));
        const capacity = Math.max(0, Math.min(limit - waiting, globalReviewLimit - globalActive));
        const batch = [...completed, ...pending.slice(0, capacity)];
        const dispatch = async job => {
          signal.throwIfAborted();
          if (JSON.stringify(targetFor(parent.session)) !== key) return;
          const startedAt = new Date().toISOString();
          const started = Date.now();
          try {
            const {reportRevision, ...request} = job;
            const result = await review({...request, action:'quality_auto'}, parent, signal, scope);
            const previous = record.jobs.get(jobKey(job));
            record.jobs.set(jobKey(job), {...result, reportRevision, startedAt,
              ...(exhaustedReview(result) && previous?.exhaustionReported && {exhaustionReported:true}),
              finishedAt:new Date().toISOString(), durationMs:Date.now()-started});
            if (result.child_id && !terminals.has(result.state)) activeReviews.add(result.child_id);
            else if (result.child_id) activeReviews.delete(result.child_id);
            if (result.state === 'reviewed' || result.state === 'already_reviewed') record.seals++;
          } catch (error) {
            if (signal.aborted) throw error;
            record.jobs.set(jobKey(job), {state:'failed', reportRevision:job.reportRevision,
              startedAt, finishedAt:new Date().toISOString(), durationMs:Date.now()-started,
              retryAfter:Date.now()+30000});
            logger.warn({item_id:job.item_id, error:error.message});
          }
        };
        const activeCount = () => [...record.jobs.values()].filter(job=>job.child_id &&
          !terminals.has(job.state) && isActive(job.child_id)).length;
        const progress = processed => onProgress?.(parent.id, {phase:'running',required:jobs.length, active:activeCount(),
          waiting:[...record.jobs.values()].filter(job=>job.state==='waiting').length,
          collected:record.seals,advancing:Boolean(record.advancing),processed});
        // Review packets are disjoint; the native preparation service serializes
        // durable child activation and enforces the tree capacity.
        for (let offset=0; offset<batch.length; offset+=dispatchParallel) {
          const group=batch.slice(offset,offset+dispatchParallel);
          for (const job of group) record.jobs.set(jobKey(job), {
            ...record.jobs.get(jobKey(job)), state:'dispatching', reportRevision:job.reportRevision,
            startedAt:new Date().toISOString(),
          });
          await persist(root, target, record);
          await Promise.all(group.map(dispatch));
          await persist(root, target, record);
          await progress(offset+group.length);
          if (record.seals >= sealBatchSize) replayReady(parent,record,root,target,scope,signal);
        }
        const stillActive = activeCount() > 0;
        // Stage-level replay is coalesced. The runner reuses the unchanged item audit journal.
        // Reconcile a failed independent packet once, including after a Host
        // restart. Only matching report revisions can authorize a repair.
        const exhausted = jobs.flatMap(job => {
          const entry = record.jobs.get(jobKey(job));
          return entry?.reportRevision === job.reportRevision && exhaustedReview(entry) &&
            !entry.exhaustionReported ? [entry] : [];
        });
        if (exhausted.length || !stillActive && (retry.due || available.length <= batch.length))
          replayReady(parent,record,root,target,scope,signal,retry.due,exhausted);
        if (retry.retryAt !== null) {
          const resumeAt = retry.due ? Date.now() + 5000 : retry.retryAt;
          record.nextRetryAt = Math.max(resumeAt, record.nextAdvance || 0);
        } else {
          record.nextRetryAt = record.nextAdvance > Date.now() ? record.nextAdvance : null;
        }
        await progress(batch.length);
        record.attempts = 0;
        await persist(root, target, record);
        if (available.length > batch.length && !stillActive && capacity > 0 &&
            batch.some(job=>terminals.has(record.jobs.get(jobKey(job))?.state))) record.ready = true;
      } catch (error) {
        if (!lifetime.signal.aborted) {
          logger.warn(error);
          await onProgress?.(parent.id,{phase:'error',message:error.message,
            waiting:[...record.jobs.values()].filter(job=>job.state==='waiting').length,
            collected:record.seals,processed:0}).catch(()=>{});
          if (++record.attempts < 3) record.ready = true;
        }
      } finally {
        if (root) await persist(root, target, record).catch(error=>logger.warn(error));
        record.running = false;
        if (!lifetime.signal.aborted && (record.ready || record.children.size)) schedule(parent);
        else if (!lifetime.signal.aborted && Number.isFinite(record.nextRetryAt))
          schedule(parent, undefined, Math.max(scheduleDelayMs, record.nextRetryAt - Date.now()));
      }
    }, delayMs);
    record.timer.unref?.();
  }
  ctx.on('agent/status', ({agent, status:state})=>{
    if (status.has(state)) activeReviews.delete(agent.id);
    if (!status.has(state)) return;
    const pid = agent.session.header.parentSession;
    if (pid) schedule(ctx.agents.get(pid), agent, 0, true);
    else schedule(agent, undefined, 0, true);
    for (const id of parents.keys()) if (id !== pid && id !== agent.id)
      schedule(ctx.agents.get(id), undefined, 0, true);
  });
  ctx.on('session/event', (session,event)=>{
    if (event.type !== 'tool/result' || !event.data?.benchforgeReceipt && !event.data?.meta?.benchforgeReceipt &&
        event.data?.message?.toolName !== 'benchforge_pipeline_run') return;
    schedule(ctx.agents.get(session.header.id), undefined, 0, true);
  });
  for (const parent of ctx.agents.list()) if (!parent.session?.header?.parentSession) schedule(parent);
  // Waiting preparation records do not emit an agent event until a slot admits
  // them. Recheck the scoped queue periodically, including after a Host reload.
  const retryTimer = setInterval(() => {
    // A production view may be temporarily waiting or paused during reload.
    // Discover it again when its actual original parent becomes eligible.
    for (const parent of ctx.agents.list()) if (!parent.session?.header?.parentSession) schedule(parent);
  }, 12000);
  retryTimer.unref?.();
  ctx.effect(()=>async ()=>{
    clearInterval(retryTimer);
    lifetime.abort();
    for (const record of parents.values()) clearTimeout(record.timer);
    const advances = [...parents.values()].map(record=>record.advancing).filter(Boolean);
    parents.clear();
    // Do not hand the workspace to the next host while an earlier journal
    // rename or an admitted runner invocation can still write into it.
    await Promise.allSettled([...writes, ...advances]);
  });
  return schedule;
}
