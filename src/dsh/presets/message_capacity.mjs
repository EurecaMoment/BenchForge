const capacityCode = 'ACTIVATION_LIMIT_REACHED';

// Keep the tool call open until its native inbox accepts the message. A bounded
// wait also lets a sender release its own slot if its whole tree is waiting.
export async function sendWhenCapacityReturns(runtime, sender, args, signal, full, waitMs = 15000) {
  signal.throwIfAborted();
  const root = runtime.rootOf(sender);
  const target = await runtime.resolveName(sender, args.agent, signal);
  const content = [{type: 'text', text: args.message}];
  const waiting = AbortSignal.any([signal, AbortSignal.timeout(waitMs)]);
  let wake = Promise.withResolvers();
  // Native lifecycle events are scoped to the root of the activation pool.
  const dispose = root.ctx.on('subagent/end', () => wake.resolve());
  const onAbort = () => wake.resolve();
  waiting.addEventListener('abort', onAbort, {once: true});
  try {
    while (!waiting.aborted) {
      const slotReleased = wake.promise;
      try {
        // Try as soon as the listener is armed to cover an earlier release.
        const messageId = await runtime.sendMessage(sender, target, content, {signal: waiting});
        return {isError: false, value: {messageId}};
      } catch (error) {
        if (waiting.aborted && (error === waiting.reason || error.name === 'AbortError')) break;
        if (error.code !== capacityCode) throw error;
      }
      await slotReleased;
      wake = Promise.withResolvers();
    }
    signal.throwIfAborted();
    return {...full, content: [{type: 'text', text: full.error.message +
      '. The message was not accepted within the wait window. Retry after a child finishes.'}]};
  } finally {
    waiting.removeEventListener('abort', onAbort);
    dispose();
  }
}

export function installMessageCapacityRecovery(ctx) {
  ctx.on('tools/execute', async (exec, next) => {
    const result = await next();
    if (exec.name !== 'send_message' || !exec.agent || !result.isError ||
        result.error?.info?.code !== capacityCode) return result;
    return sendWhenCapacityReturns(ctx.get('subagents'), exec.agent, exec.arguments, exec.signal, result);
  });
}
