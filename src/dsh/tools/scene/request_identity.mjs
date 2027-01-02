/** Prefer explicit idempotency keys; otherwise, generate stable request keys using native session and call identifiers. */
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

/** Resolve the exact input snapshot the host granted to this scene worker. */
export function assignedLayoutPlan(args, assignment, grants) {
  if (!assignment) return args;
  const snapshot = grants.find(grant => grant.kind === 'input' &&
    grant.parentSessionId === assignment.parent_session_id && grant.source === assignment.plan_path);
  if (args.plan_path !== undefined && args.plan_path !== snapshot?.path) return args;
  return {...args, plan_path: assignment.plan_path,
    scene_design_id: args.scene_design_id ?? assignment.design_id};
}
