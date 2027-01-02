import Schema from '@deepseek-ai/schemastery';
import {setTimeout as delay} from 'node:timers/promises';
import {HarnessError} from '@deepseek-ai/dsh-error';
import {createServiceClient, loadServiceConfig} from '../tools/scene/service_client.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';

// Reserve the same total deadline for connection recovery and bounded backoff; caller cancellation remains immediately effective.
const defaultReviewReadTimeoutMs = 30000;
export const reviewReadConfig = {
  productionConfig: Schema.string().default(''),
  reviewReadTimeoutMs: Schema.number().min(1).default(defaultReviewReadTimeoutMs),
};

/** Only committed backend state may authorize production. No local DB or approval cache. */
/** Create a read-only review interface with timeout and call cancellation constraints, reusing service clients and allowing reconnection after failure. */
export function createStageReviewReader({productionConfig, reviewReadTimeoutMs=defaultReviewReadTimeoutMs,
  service, getEnvironmentValue}={}) {
  let client;
  /** Call the service to read the specified or latest review, validate the returned status, and propagate cancellation and read errors. */
  async function read(workspace, sessionId, reviewId, _now, callerSignal) {
    const signal=AbortSignal.any([AbortSignal.timeout(reviewReadTimeoutMs),...(callerSignal?[callerSignal]:[])]);
    signal.throwIfAborted();
    try {
      if (!client) client=service ? Promise.resolve(service) : loadServiceConfig(productionConfig, {getEnvironmentValue})
        .then(createServiceClient).catch(error=>{client=undefined;throw error;});
      const request=await waitWithSignal(client,signal);
      const args={workspace, session:sessionId, ...(reviewId===undefined?{}:{review_id:reviewId})};
      let value;
      for (let backoff=200;;backoff=Math.min(1500,backoff*2)) {
        try {
          value=await waitWithSignal(request('/stage-review/read',args,signal),signal);
          break;
        } catch (error) {
          signal.throwIfAborted();
          if (!['ECONNREFUSED','ECONNRESET','UND_ERR_SOCKET'].includes(error.cause?.code ?? error.code)
              && ![502,503,504].includes(error.status)) throw error;
          await delay(backoff,undefined,{signal});
        }
      }
      signal.throwIfAborted();
      if (value?.state==='none') return null;
      if (!value || typeof value.state!=='string' || !Number.isInteger(value.review_id))
        throw new HarnessError('The stage review response does not satisfy its contract.',
          'BENCHFORGE_REVIEW_INVALID_RESPONSE');
      return value;
    } catch(error) {
      signal.throwIfAborted();
      if (error instanceof HarnessError) throw error;
      if (error.status >= 400 && error.status < 500) {
        const failure = new HarnessError('The stage review request was rejected: ' + error.message,
          'BENCHFORGE_REVIEW_REQUEST_REJECTED', {cause: error});
        failure.status = error.status;
        throw failure;
      }
      if (error instanceof SyntaxError)
        throw new HarnessError('The stage review response or configuration is invalid.',
          'BENCHFORGE_REVIEW_INVALID_RESPONSE', {cause: error});
      throw new HarnessError('The BenchForge backend could not return the current stage review.',
        'BENCHFORGE_REVIEW_STORAGE_UNAVAILABLE',{cause:error});
    }
  }
  return {
    /** Read the latest stage review for the current workspace and session. */
    latest:(workspace,sessionId,now=Date.now(),signal)=>read(workspace,sessionId,undefined,now,signal),
    /** Read specified snapshots by review ID; preserve the caller's cancellation signal. */
    byId:(workspace,sessionId,reviewId,now=Date.now(),signal)=>read(workspace,sessionId,reviewId,now,signal),
  };
}
