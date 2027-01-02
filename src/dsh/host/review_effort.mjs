import fs from 'node:fs/promises';
import path from 'node:path';

// Use the immutable Host grant to distinguish a single static public packet
// from collection, authoring, and long-horizon interactive child sessions.
export async function staticReview(access, header) {
  if (!access || header.origin !== 'subagent' || !header.parentSession) return null;
  const binding = access.get(header.id);
  if (binding?.parentSessionId !== header.parentSession) return null;
  const packets = binding.grants?.filter(grant => grant.kind === 'input' &&
    grant.parentSessionId === header.parentSession &&
    /[/\\]synthesis[/\\]item-quality-[a-f0-9]{32}(?:-retry-[12])?(?:-format)?[/\\]item\.json$/.test(grant.source));
  if (packets?.length !== 1) return null;
  const file = packets[0].path;
  if (!path.isAbsolute(file) || await fs.realpath(file) !== file ||
      (await fs.stat(file)).size > 2 * 1024 * 1024) return null;
  const packet = JSON.parse(await fs.readFile(file, 'utf8'));
  if (packet.episode || packet.interaction || !Array.isArray(packet.attachments)) return null;
  return {media: packet.attachments.length, cursor: 0, turns: 0, tokens: 0, activeMs: 0};
}

export function reviewEffort(session, state) {
  // Rebuild counters on adoption, preserving completed steps across compaction.
  while (state.cursor < session.seq) {
    const event = session.eventAt(state.cursor++);
    if (!event) continue;
    if (event.type === 'step/start') state.start = event.time;
    if (event.type === 'assistant/message') {
      state.turns++;
      const usage = event.data.usage || {};
      state.tokens += usage.totalTokens ?? ((usage.inputTokens || 0) + (usage.outputTokens || 0));
      if (state.start != null) state.activeMs += Math.max(0, event.time - state.start);
      state.start = null;
    }
  }
  const views = Math.max(1, state.media);
  const progress = Math.max(state.turns / (10 + 2 * views),
    state.tokens / (450000 + 125000 * views), state.activeMs / (120000 + 30000 * views));
  if (state.finalAt != null) return state.turns >= state.finalAt + 5 ? 'exhausted' : null;
  if (progress >= 1.35 && state.turns >= 6) {
    state.finalAt = state.turns;
    return 'finish';
  }
  if (progress >= 0.75 && state.turns >= 4 && !state.prompted) {
    state.prompted = true;
    return 'focus';
  }
  return null;
}

export function reviewGuidance(action) {
  const instruction = action === 'focus'
    ? 'Use any remaining checks for a specific unresolved distinction. Prefer one targeted comparison of the frozen public views. Avoid repeated crops, environment setup, or re-reading the same evidence.'
    : 'Use the next five responses to finalize review.json and manifest.json. Cite the decisive public facts or the concrete ambiguity. Do not guess or treat time spent as evidence.';
  return instruction + ' If multiple answers remain consistent with the public packet, report underdetermined with the alternatives and the missing visible fact. Otherwise submit the independently derived answer in the original format.';
}
