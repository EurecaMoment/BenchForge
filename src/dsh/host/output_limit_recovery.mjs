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

/** 持久记录所有 DSH 会话的输出截断状态和自动续跑次数。 */
export const outputLimitProjection = {
  key: 'dshOutputLimitRecovery',
  stateVersion: 6,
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
      if (reason?.kind === 'error' && /^domain 'benchforge_production' is closed$/.test(error?.message || ''))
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

/** 在模型因输出预算结束后续接同一请求，并以持久次数限制重复触顶。 */
export function createOutputLimitRecovery({projection, createMessage, maxRecoveries = 4,
  canRecoverTransport = () => true, canRecover = () => true}) {
  const queued = new WeakMap();

  function recover(agent) {
    if (agent.status !== 'idle' || !canRecover(agent)) return false;
    const state = projection.stateOf(agent.session);
    const transport = state.stopReason === 'model-transport';
    const hostReload = state.stopReason === 'host-reload';
    // A next-step message cannot start an idle driver after its middleware failed.
    // The bounded host recovery wakes that original inbox without replacing it.
    if (agent.inbox?.nextTurn?.length || agent.inbox?.nextStep?.length && !hostReload) return false;
    const stopError = state.stopError || state.stopReason;
    const same = (state.stoppedAtProgress || 0)===(state.progressSeq || 0) && state.recoveredReason===stopError;
    if ((transport || hostReload ? !canRecoverTransport(agent) : state.stopReason !== 'max-tokens') || !state.stopSeq ||
        state.queuedStopSeq === state.stopSeq || same && state.recoveryCount >= maxRecoveries) return false;

    if (queued.get(agent.session) === state.stopSeq) return false;
    const attempt = same ? state.recoveryCount + 1 : 1;
    const text = hostReload
      ? '宿主更新时旧的阶段状态连接已关闭。读取最后成功的回执，沿原会话、原计划和原作业继续尚未完成的操作，保留已完成采集和产物。'
      : transport
      ? '上一轮模型响应流中断。先读取最后成功的工具回执和在途作业状态，再沿原会话、原计划和原批次从未完成的一步继续。保留已采证据、正式回执和原配额。'
      : '上一轮因模型输出达到上限而中断。请从已经完成的内容之后继续，不重复已完成部分。需要长内容时分段完成并保存；不要把本轮结束当作整个请求已完成。';
    agent.followup(createMessage({
      source: {kind: 'dsh/output-limit-continue', attempt, stopSeq: state.stopSeq, stoppedTurn: state.turn, progressSeq:state.progressSeq || 0, stopError},
      content: [{type: 'text', text}],
    }));
    queued.set(agent.session, state.stopSeq);
    return true;
  }

  return {recover};
}
