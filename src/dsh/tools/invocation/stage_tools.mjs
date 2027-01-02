// Preset, access and session modules can be replaced independently.
const scopes = globalThis[Symbol.for('benchforge.stageTools.v1')] ??= new WeakMap();
// Existing conversations keep their previous menu and history policy at rollout.
// Do not retain the agent or its journal after eviction.
const enrolled = globalThis[Symbol.for('benchforge.enrolledMenus.v1')] ??= new WeakSet();
const retained = globalThis[Symbol.for('benchforge.retainedMenus.v1')] ??= new WeakSet();

export function retainMenu(agent) {
  // A later rolling update must preserve the reader of an already segmented session.
  if (enrolled.has(agent) || scopes.has(agent)) return;
  retained.add(agent);
  scopes.delete(agent);
}

export function retainedMenu(agent) {
  return retained.has(agent);
}

const common = new Set(['pipeline_status', 'pipeline_run', 'pipeline_artifacts', 'pipeline_catalog',
  'prepare', 'stage_review', 'task_code', 'tool_schema', 'workflow_guide', 'history_result',
  'segment_read', 'records', 'wait', 'cancel', 'retry', 'model_infer']);
const stageTools = {
  S1: ['pipeline_plan', 'pipeline_repair_plan', 'scene_catalog', 'template_review', 'template_play', 'spatial_catalog'],
  S2: ['scene_catalog', 'scene_status', 'scene_preflight', 'scene_acceptance', 'scene_blocker',
    'scene_collaboration', 'scene_preview', 'scene_evidence', 'capture', 'refine', 'extend',
    'layout', 'first_build_review', 'mesh_import', 'asset', 'depth', 'diffusion', 'trellis', 'scene_sam3', 'isaac_sim'],
  S3: ['scene_evidence', 'scene_status', 'scene_catalog', 'scene_acceptance', 'isaac_sim', 'capture', 'preview'],
  S4: ['scene_evidence', 'template_review', 'template_play', 'isaac_sim', 'preview'],
  S5: ['pipeline_evaluate', 'template_review', 'template_play', 'scene_evidence', 'isaac_sim'],
};

export function stageFocus(agent, view, assignment) {
  if (retainedMenu(agent)) return;
  enrolled.add(agent);
  const stage = assignment?.design_id ? 'S2' : assignment?.assignment ? 'S3' :
    view?.stage || (view?.active && !view.plan ? 'S1' : undefined);
  if (!Object.hasOwn(stageTools, stage) || (!assignment && (!view?.active || view.state === 'completed'))) {
    scopes.delete(agent);
    return;
  }
  const key = JSON.stringify([stage, view?.run, view?.plan, view?.decision?.contract_rev, assignment]);
  const prior = scopes.get(agent);
  const requested = prior?.key === key ? prior.requested : new Set();
  const suggested = new Set((view?.evidenceWork?.actions || []).map(action => action.tool));
  for (const task of view?.decision?.recovery_work?.tasks || []) {
    for (const action of task.completion?.source_actions || []) suggested.add(action.tool);
    if (typeof task.completion?.tool === 'string') {
      const tool = task.completion.tool;
      suggested.add(tool.startsWith('benchforge_') ? tool : 'benchforge_' + tool);
    }
    if (task.completion?.dispatch_batch) suggested.add('benchforge_isaac_sim');
  }
  const revision = view?.decision?.state_rev ?? assignment?.revision ??
    (stage === 'S1' ? view?.productionStartedAt : undefined);
  scopes.set(agent, {stage, key, requested, suggested, revision});
}

export function rememberTool(agent, name) {
  const scope = scopes.get(agent);
  if (!scope || !name?.startsWith('benchforge_')) return;
  scope.requested.add(name);
}

// Filter presentation only. Native resolution and authorization still use
// the step's admitted definitions, including any off-stage dependencies.
export function stageSchemas(agent, tools, describe) {
  const scope = scopes.get(agent);
  if (!scope || !tools.some(tool => tool.name === 'benchforge_tool_schema')) return tools.map(describe);
  const deferred = [];
  const result = [];
  for (const tool of tools) {
    const {name} = tool;
    const short = name.slice('benchforge_'.length);
    if (name.startsWith('benchforge_') && !common.has(short) && !stageTools[scope.stage].includes(short)
        && !scope.requested.has(name) && !scope.suggested.has(name)) deferred.push(name);
    else result.push(describe(tool));
  }
  const index = result.findIndex(tool => tool.name === 'benchforge_tool_schema');
  const lookup = result[index] = {...result[index]};
  if (deferred.length) lookup.description += ' Other authorized tools for ' + scope.stage +
    ' are available by exact name. Look up a name to pin it for this stage: ' + deferred.join(', ');
  return result;
}

export function receiptKey(agent) {
  const scope = scopes.get(agent);
  if (Number.isSafeInteger(scope?.revision)) return JSON.stringify([scope.key, scope.revision]);
}
