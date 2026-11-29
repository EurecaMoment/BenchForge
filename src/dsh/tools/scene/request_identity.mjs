/** 优先沿用显式幂等键，否则使用原生会话和调用标识生成稳定请求键。 */
export function requestKeyFor(args, exec) {
  return args.request_key ?? `dsh:${exec.agent.session.id}:${exec.callId}`;
}

/** Use the production parent's admitted request even when a child submits the capture. */
export function sceneReviewContext(agent) {
  while (agent?.session.header?.parentSession) {
    const parent = agent.ctx?.get('agents')?.get(agent.session.header.parentSession);
    if (!parent) break;
    agent = parent;
  }
  const route = agent?.session.requestHeader?.()?.config ?? agent?.options;
  if (!route?.provider || !route.model) return;
  return {
    review_provider: route.provider,
    review_model: route.model,
    ...(route.reasoningEffort && {review_effort: route.reasoningEffort}),
  };
}
