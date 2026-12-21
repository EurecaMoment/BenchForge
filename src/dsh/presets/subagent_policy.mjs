import Schema from '@deepseek-ai/schemastery';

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
export const inject = ['systemPrompt', 'tools'];
export const Config = Schema.object({
  persona: Schema.string().required(),
  parentTools: Schema.array(Schema.string()).required(),
});

/** 为子 Agent 注入角色提示，并拦截只有父 Agent 才能执行的生产操作。 */
export function apply(ctx, {persona, parentTools}) {
  /** 根据原生会话来源识别子 Agent。 */
  const isSubagent = agent => agent?.session?.header?.origin === 'subagent';
  const parentOnly = new Set(parentTools);
  for (const tool of parentTools) parentOnly.add(tool.replace(/^benchforge_/, ''));
  ctx.systemPrompt.section({
    name,
    order: 500,
    /** 仅在当前作用域属于子 Agent 时提供对应角色提示。 */
    text: ({scope}) => {
      const assignment = assignedScene(scope, ctx.get('benchforgeAccess'));
      return assignment
        ? '你独立负责一个正式 S2 场景。读取快照，构造、发布、预检、原生采集、检查正式回执，必要时修订至可入库。'
          + 'SceneProgram 的 scene_plan 引用使用原计划标识与设计 ID。当前场景授权：' + JSON.stringify(assignment)
        : isSubagent(scope) ? persona : '';
    },
  });
  ctx.tools.guard(call => {
    if (!isSubagent(call.agent) || !parentOnly.has(call.name) || childPreview(call)) return;
    if (assignedSceneTool(call, ctx.get('benchforgeAccess'))) return;
    return 'The parent agent owns this production operation.';
  });
}
