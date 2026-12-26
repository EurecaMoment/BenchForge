import Schema from '@deepseek-ai/schemastery';
import {installMessageCapacityRecovery} from './message_capacity.mjs';

// The backend binds this scratch workspace to the authenticated child and
// mounts the conversation read-only. Its outputs are preparation artifacts.
export function childPreview(call) {
  return call.agent?.session?.header?.origin === 'subagent' &&
    call.name === 'benchforge_scene_preview';
}

const sceneProductionTools = new Set([
  'benchforge_capture', 'benchforge_refine', 'benchforge_retry', 'benchforge_cancel',
  'benchforge_scene_blocker', 'benchforge_task_code', 'benchforge_layout',
  'benchforge_first_build_review',
]);

export function assignedScene(agent, access = agent?.ctx?.get?.('benchforgeAccess')) {
  const header = agent?.session?.header;
  if (header?.origin !== 'subagent' || !header.parentSession || !access) return;
  try {
    const row = access.get(agent.id);
    if (row.rootPath === header.cwd && row.parentSessionId === header.parentSession)
      return row.sceneAssignment;
  } catch (error) {
    if (error.code !== 'BENCHFORGE_WORKSPACE_MIGRATION_REQUIRED') throw error;
  }
}

export function assignedSceneTool(call, access) {
  const name = call.name.startsWith('benchforge_') ? call.name : 'benchforge_' + call.name;
  return sceneProductionTools.has(name) && assignedScene(call.agent, access);
}

export const name = 'benchforge-subagent-policy';
export const inject = ['systemPrompt', 'tools', 'subagents'];
export const Config = Schema.object({
  persona: Schema.string().required(),
  parentTools: Schema.array(Schema.string()).required(),
});

/** Inject role prompts for sub-Agents and intercept production operations that only the parent Agent can execute. */
export function apply(ctx, {persona, parentTools}) {
  installMessageCapacityRecovery(ctx);
  /** Identify sub-agents based on the native session source. */
  const isSubagent = agent => agent?.session?.header?.origin === 'subagent';
  const parentOnly = new Set(parentTools);
  for (const tool of parentTools) parentOnly.add(tool.replace(/^benchforge_/, ''));
  ctx.systemPrompt.section({
    name,
    order: 500,
    /** Provide corresponding role prompts only when the current scope belongs to a sub-Agent. */
    text: ({scope}) => {
      const assignment = assignedScene(scope, ctx.get('benchforgeAccess'));
      return assignment
        ? 'You independently own a formal S2 scene. Read the snapshot, construct, publish, pre-check, perform native collection, check formal receipts, and revise as necessary until ready for repository ingestion.'
          + 'SceneProgram The scene_plan references in use original plan identifiers and design IDs. Current scenario authorization:' + JSON.stringify(assignment)
        : isSubagent(scope) ? persona : '';
    },
  });
  ctx.tools.guard(call => {
    if (!isSubagent(call.agent) || !parentOnly.has(call.name) || childPreview(call)) return;
    // Task code is scoped and sandboxed by the backend for every authenticated
    // conversation. Annotation and question workers need the same local tools.
    if (['benchforge_task_code', 'task_code'].includes(call.name)) return;
    if (assignedSceneTool(call, ctx.get('benchforgeAccess'))) return;
    return 'The parent agent owns this production operation.';
  });
}
