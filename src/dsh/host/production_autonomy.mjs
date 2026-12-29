import {readFileSync, statSync} from 'node:fs';

export function dispatchIsPaused(marker) {
  if (!marker) return false;
  try {
    statSync(marker);
    return true;
  } catch (error) {
    if (error.code === 'ENOENT') return false;
    throw error;
  }
}

const dangerModes = new Set(['danger-access', 'danger-full-access']);
export const isQuestionTool = name => typeof name === 'string' &&
  name.split(/[/:]/).at(-1) === 'ask_user_question';

export function autonomousSessions({manifest, version, workspaceRecord}) {
  let cutoff;
  return id => {
    if (!id) return false;
    if (cutoff === undefined) {
      if (!manifest || !version) return false;
      try {
        const release = JSON.parse(readFileSync(manifest, 'utf8')).followups
          .find(row => row.version === version);
        if (!Number.isSafeInteger(release?.cutoff_ms)) return false;
        cutoff = release.cutoff_ms;
      } catch {
        // A staged Host starts enforcing the policy at the backend cutover.
        return false;
      }
    }
    const seen = new Set();
    try {
      for (let owner = id; owner && !seen.has(owner);) {
        seen.add(owner);
        const row = workspaceRecord(owner);
        if (row?.sessionId !== owner) return false;
        if (!row.parentSessionId) return row.createdAt >= cutoff;
        owner = row.parentSessionId;
      }
    } catch {
      // Unmanaged sessions have no BenchForge workspace binding.
    }
    return false;
  };
}

export function productionAccessDenial({preset, sandbox} = {}) {
  if (dangerModes.has(preset) || dangerModes.has(sandbox)) return {
    reason: 'BenchForge production requires an authorized sandbox. Danger access is disabled for this run.',
    info: {name: 'BenchForgePermissionError', code: 'BENCHFORGE_DANGER_ACCESS_DISABLED'},
  };
}

export async function autonomousToolDecision(exec, next, managed, modes) {
  if (!managed(exec.agent?.id)) return next();
  const current = modes(exec.agent.session);
  const denial = productionAccessDenial(current);
  if (denial) return {kind: 'deny', ...denial};
  // Native filesystem and shell tools may request a wider sandbox inside
  // execute(), after the standard pre-execution approval policy has run.
  const requested = exec.arguments?.sandbox_permissions;
  if (dangerModes.has(requested) || (requested === 'workspace-write' && current?.sandbox === 'read-only')) {
    return {
      kind: 'deny',
      reason: 'Continue in the current sandbox. For accepted media use benchforge_scene_evidence with the assigned task_id and revision. For parent files request an inputFiles snapshot. Use workspace files for local computation.',
      info: {name: 'BenchForgePermissionError', code: dangerModes.has(requested)
        ? 'BENCHFORGE_DANGER_ACCESS_DISABLED' : 'BENCHFORGE_ADDITIONAL_ACCESS_DENIED'},
    };
  }
  const decision = await next();
  if (decision.kind !== 'ask') return decision;
  return {
    kind: 'deny',
    reason: 'This production tool needs additional authorization. Use a permitted alternative. If no lawful path remains, record the exact blocked work and continue other shards.',
    info: {name: 'BenchForgePermissionError', code: 'BENCHFORGE_ADDITIONAL_ACCESS_DENIED'},
  };
}
