/** Enable current conversation collaboration via native team interfaces; existing settings are not rewritten, and global defaults remain unchanged. */
export async function enableProductionTeam(ctx, sessionId, failureMessage) {
  const team = ctx.sessions.binding(sessionId).session.projections.faceOf('agentTeam').getSnapshot();
  if (team?.enabled) return;
  if (!ctx.remote.agentTeams) throw new Error(failureMessage);
  const result = await ctx.remote.agentTeams.setEnabled(sessionId, true);
  if (!result.ok) throw new Error(result.error?.message || failureMessage);
}
