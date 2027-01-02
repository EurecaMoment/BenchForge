import {retainedMenu} from '../tools/invocation/stage_tools.mjs';
import Schema from '@deepseek-ai/schemastery';
import {isQuestionTool} from '../host/production_autonomy.mjs';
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

const isSubagent = agent => agent?.session?.header?.origin === 'subagent';
const reviewTools = new Set(['benchforge_review_item','benchforge_review_play','benchforge_review_submit']);

function parentNames(parentTools) {
  const names = new Set(parentTools);
  for (const tool of parentTools) names.add(tool.replace(/^benchforge_/, ''));
  return names;
}

function parentDenial(call, parentOnly, access) {
  if (!isSubagent(call.agent) || !parentOnly.has(call.name) || childPreview(call)) return;
  // Task code is scoped and sandboxed by the backend for every authenticated
  // conversation. Annotation and question workers need the same local tools.
  if (['benchforge_task_code', 'task_code'].includes(call.name)) return;
  if (assignedSceneTool(call, access)) return;
  return 'The parent agent owns this production operation. Return the prepared artifact or blocker to the parent; do not resubmit the parent operation here.';
}

// The registry leases presets to existing conversations. Use the same mask
// on the live agent scope when its workspace is restored after a Host update.
export function projectRoleTools(agent, access, parentTools) {
  const tools = agent.ctx?.get?.('tools');
  if (!tools?.restrict) return;
  const parentOnly = parentNames(parentTools);
  const header = agent.session.header;
  const review = isSubagent(agent) && access?.get(header.id)?.grants?.some(grant =>
    grant.kind === 'input' && grant.parentSessionId === header.parentSession &&
    /[/\\]synthesis[/\\]item-quality-[a-f0-9]{32}(?:-retry-[12])?(?:-format)?[/\\]item\.json$/.test(grant.source));
  // The host resolves all parent production decisions from formal receipts.
  // Advertising a human prompt which the host will always defer creates a retry loop.
  const productionParent = !isSubagent(agent) && header.agentPreset === 'benchforge';
  const deny = tools.definitions(agent).map(tool => tool.name)
    .filter(name => (productionParent && (isQuestionTool(name) ||
      (name === 'benchforge_template_play' && !retainedMenu(agent)))) ||
      parentDenial({name, agent}, parentOnly, access) || (!review && reviewTools.has(name)));
  if (deny.length) return tools.restrict({deny});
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
  const parentOnly = parentNames(parentTools);
  ctx.systemPrompt.section({
    name,
    order: 500,
    /** Provide corresponding role prompts only when the current scope belongs to a sub-Agent. */
    text: ({scope}) => {
      const assignment = assignedScene(scope, ctx.get('benchforgeAccess'));
      return assignment
        ? 'You independently own a formal S2 scene. Read the snapshot, construct, publish, pre-check, perform native collection, check formal receipts, and revise as necessary until ready for repository ingestion.'
          + 'SceneProgram The scene_plan references in use original plan identifiers and design IDs. Current scenario authorization:' + JSON.stringify(assignment)
        : isSubagent(scope) ? persona +
          ' Your working directory is isolated. Read the granted input snapshot paths, not the parent directory. ' +
          'If an input is absent, report its exact relative path to the parent for a snapshot. ' +
          'Use your own job IDs and endpoint. Return artifacts to the parent for formal pipeline submission.' : '';
    },
  });
  ctx.tools.guard(call => parentDenial(call, parentOnly, ctx.get('benchforgeAccess')));
  ctx.on('agent/created', ({agent}) => {
    const access = ctx.get('benchforgeAccess');
    if (!access?.projectsRoleTools) projectRoleTools(agent, access, parentTools);
  });
}
