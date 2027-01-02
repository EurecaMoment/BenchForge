import fs from 'node:fs/promises';
import Schema from '@deepseek-ai/schemastery';
import {createTemplateReviewRuntime, attachScopedQualityReviewQueue} from '../tools/benchmark/review_runtime.mjs';
import {createSynthesisSessions} from '../workbench/sessions/synthesis.mjs';

export const name = 'benchforge-quality-review-queue';
export const inject = ['benchforgeSessions', 'benchforgeAccess', 'agents', 'subprocess'];
export const Config = Schema.object({
  python: Schema.string().default('python3'),
  serviceConfig: Schema.string().required(),
  configPath: Schema.string().default(''),
  environment: Schema.dict(Schema.string()).default({}),
  sessionIds: Schema.array(Schema.string()).default([]),
  receiptPath: Schema.string().default(''),
  maxReviewConcurrency: Schema.number().default(8),
});

/** A detached Host queue retains each active user's original production scope. */
export async function apply(ctx, config) {
  const eligible = new Set(config.sessionIds);
  const targetFor = session => {
    if (!session?.header || eligible.size && !eligible.has(session.header.id)) return null;
    return ctx.benchforgeSessions.qualityTarget(session);
  };
  const limit = config.maxReviewConcurrency;
  if (!Number.isSafeInteger(limit) || limit < 1) throw new Error('Invalid S5 review concurrency');
  const runtimes = new Map();
  const runtime = createTemplateReviewRuntime(ctx, config, workspace => {
    if (!runtimes.has(workspace)) runtimes.set(workspace,createSynthesisSessions({
      ctx,workspacePath:workspace,batchSize:Math.min(limit,3),maxConcurrent:limit,
    }));
    return runtimes.get(workspace);
  });
  const receipt = {state:'ready',sessionIds:[...eligible],pid:process.pid,startedAt:Date.now(),
    maxReviewConcurrency:limit,parents:{},
    initialTargets:ctx.agents.list().filter(agent=>eligible.has(agent.id)).map(agent=>({
      id:agent.id,status:agent.status,target: Boolean(targetFor(agent.session)),
      reviewState:ctx.benchforgeSessions.localReview?.(agent.id)?.state || null,
    }))};
  let published=Promise.resolve();
  const publish = () => {
    const snapshot=JSON.stringify(receipt);
    published=published.catch(()=>{}).then(async ()=>{
      if (config.receiptPath) await fs.writeFile(config.receiptPath,snapshot,{mode:0o600});
    });
    return published;
  };
  const start = attachScopedQualityReviewQueue(ctx, config, runtime.review, targetFor, {
    limit,globalReviewLimit:limit,sealBatchSize:3,dispatchParallel:8,
    onProgress:async (id,progress)=>{
      receipt.parents[id]={...progress,updatedAt:Date.now()};
      await publish();
    },
  });
  ctx.provide('benchforgeQualityReviewQueue', start);
  await publish();
}
