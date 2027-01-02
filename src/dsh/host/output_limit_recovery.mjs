import {z} from 'zod';
import {ProgressState,workProgress} from '../production/work_progress.mjs';

const State = z.object({
  ...ProgressState.shape,
  stoppedAtProgress:z.number().optional(),
  recoveredReason:z.string().optional(),
  stopError:z.string().optional(),
  turn: z.number(),
  stopReason: z.string(),
  stopSeq: z.number(),
  recoveryCount: z.number(),
  queuedStopSeq: z.number(),
});

/** Persistently record output truncation status and auto-resume counts for all DSH sessions. */
export const outputLimitProjection = {
  key: 'dshOutputLimitRecovery',
  stateVersion: 8,
  stateSchema: State,
  init: () => ({turn: 0, stopReason: '', stopSeq: 0, recoveryCount: 0, queuedStopSeq: 0}),
  apply(state, event) {
    state = workProgress(state,event);
    if (event.type === 'turn/start') {
      return {...state, turn: event.data.turn, stopReason: ''};
    }
    if (event.type === 'turn/end') {
      const reason = event.data.reason;
      let stopReason = reason?.kind === 'max-tokens' || reason?.reason?.kind === 'max-tokens'
        ? 'max-tokens' : reason?.kind || '';
      const error = reason?.error;
      if (reason?.kind === 'error' && (error?.code === 'TIMEOUT' ||
          (error?.code === 'PI_AI_ERROR' && /malformed server-sent event JSON/i.test(error.message || ''))))
        stopReason = 'model-transport';
      if (reason?.kind === 'error' && (
          error?.message === "domain 'benchforge_production' is closed" ||
          error?.message === 'cannot get required service "agents" in inactive context'))
        stopReason = 'host-reload';
      return {...state, turn: event.data.turn ?? state.turn, stopReason, stopSeq: event.seq, stopError: error?.code || ''};
    }
    if (event.type === 'user/message') {
      if (event.data.source?.kind === 'dsh/output-limit-continue') {
        return {...state, recoveryCount: event.data.source.attempt, queuedStopSeq: event.data.source.stopSeq,
          stoppedAtProgress:event.data.source.progressSeq || 0,recoveredReason:event.data.source.stopError || 'max-tokens'};
      }
      if (event.data.source?.kind === 'user') {
        return {...state, stopReason: '', recoveryCount: 0, queuedStopSeq: 0};
      }
    }
    return state;
  },
  wire: {viewSchema: State, view: state => state},
};

/** Resume the same request when the model ends due to output budget, enforcing persistent limits on repeated cap hits. */
export function createOutputLimitRecovery({projection, createMessage, maxRecoveries = 4,
  canRecoverTransport = () => true, canRecover = () => true}) {
  const queued = new WeakMap();

  function recover(agent) {
    if (agent.status !== 'idle') return false;
    const state = projection.stateOf(agent.session);
    if (!canRecover(agent, state.stopReason)) return false;
    const transport = state.stopReason === 'model-transport';
    const hostReload = state.stopReason === 'host-reload';
    // A next-step message cannot start an idle driver after its middleware failed.
    // The bounded host recovery wakes that original inbox without replacing it.
    if (agent.inbox?.nextTurn?.length || agent.inbox?.nextStep?.length && !hostReload && !transport) return false;
    const stopError = state.stopError || state.stopReason;
    const same = (state.stoppedAtProgress || 0)===(state.progressSeq || 0) && state.recoveredReason===stopError;
    if ((transport || hostReload ? !canRecoverTransport(agent, state.stopReason) : state.stopReason !== 'max-tokens') || !state.stopSeq ||
        state.queuedStopSeq === state.stopSeq || same && state.recoveryCount >= maxRecoveries) return false;

    if (queued.get(agent.session) === state.stopSeq) return false;
    const attempt = same ? state.recoveryCount + 1 : 1;
    const text = hostReload
      ? 'When the host updates, old stage state connections are closed. Read the last successful receipt, continue unfinished operations along the original session, plan, and job, and preserve completed collections and artifacts.'
      : transport
      ? 'The previous model response stream was interrupted. First read the last successful tool receipt and in-flight job status, then continue from the incomplete step along the original session, plan, and batch. Preserve collected evidence, formal receipts, and original quotas.'
      : 'The previous round was interrupted due to the model output limit. Please continue from after the completed content without repeating completed parts. For long content, complete in segments and save; do not treat the end of this round as the completion of the entire request.';
    agent.followup(createMessage({
      source: {kind: 'dsh/output-limit-continue', attempt, stopSeq: state.stopSeq, stoppedTurn: state.turn, progressSeq:state.progressSeq || 0, stopError},
      content: [{type: 'text', text}],
    }));
    queued.set(agent.session, state.stopSeq);
    return true;
  }

  return {recover};
}
