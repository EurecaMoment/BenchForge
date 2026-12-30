import fs from 'node:fs/promises';
import path from 'node:path';
import {sameWorkspacePath} from '../../production/receipts.mjs';
import {savedPreparationPlan} from '../../tools/benchmark/preparation.mjs';

async function localPath(root, value) {
  if (typeof value !== 'string' || !value) return null;
  try {
    const resolved = await fs.realpath(path.resolve(root, value));
    const relative = path.relative(root, resolved);
    return relative && relative !== '..' && !relative.startsWith('..' + path.sep) &&
      !path.isAbsolute(relative) ? resolved : null;
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ENOTDIR') return null;
    throw error;
  }
}

async function readJSON(file) {
  try { return JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) {
    if (error.code === 'ENOENT' || error instanceof SyntaxError) return null;
    throw error;
  }
}

export async function readSceneDispatch(root, parent, view, signal) {
  const planPath = await localPath(root, view.plan);
  if (!planPath) return null;
  const plan = await readJSON(planPath);
  const scenePlan = plan?.assessment?.scenes;
  if (plan?.production_contract !== 'benchforge.production-stages/v1' ||
      scenePlan?.allow_new_scenes === false || !Array.isArray(scenePlan?.designs) ||
      !scenePlan.designs.length) return null;
  await savedPreparationPlan(root, planPath, parent, signal);
  const family = await localPath(root, plan.stage_review_key) || planPath;
  const planDirectory = path.basename(path.dirname(family));
  const batchKey = `s2-scenes:${parent.id}:${planDirectory}`;
  const run = await localPath(root, view.run || path.join(path.dirname(planPath), 'pipeline_run'));
  const state = run && await readJSON(path.join(run, 'state.json'));
  const accepted = new Set();
  if (sameWorkspacePath(root, state?.source_plan, planPath)) {
    const formal = (plan.steps || []).filter(step => step.uses === 'scene.acceptance');
    const results = formal.length ? formal.map(step => state.steps?.[step.id]) :
      Object.values(state.steps || {}).filter(step => step?.result?.schema === 'benchforge.scene-stage/v1');
    // Reused revisions have the original design IDs. The formal S2 step
    // already reconciles scene count and theme/state quotas for this plan.
    if (results.length && results.every(step => step?.state === 'completed' &&
        step.result?.schema === 'benchforge.scene-stage/v1' && step.result.state === 'completed'))
      return null;
    for (const step of results) {
      if (step?.result?.schema !== 'benchforge.scene-stage/v1') continue;
      for (const receipt of step.result.scenes || []) {
        if (receipt.state === 'accepted' && receipt.authority === 'production-service-task-record')
          accepted.add(receipt.scene_design?.id);
      }
    }
  }
  const questionGroups = plan.assessment.question_groups || plan.question_groups || [];
  return {batchKey, family, planPath, accepted, designs: scenePlan.designs,
    questionGroups: Array.isArray(questionGroups) ? questionGroups : []};
}

function sceneTaskGroups(design, groups) {
  const explicit = Array.isArray(design.priority_task_groups) ? design.priority_task_groups : [];
  const matched = groups.filter(group => group && typeof group === 'object' &&
    (group.scene_design_id === design.id ||
      Array.isArray(group.scene_design_ids) && group.scene_design_ids.includes(design.id)));
  const distinct = new Map();
  for (const group of [...explicit, ...matched]) {
    const requirement = typeof group === 'string' ? {template_id: group} : group;
    if (requirement && typeof requirement === 'object') distinct.set(JSON.stringify(requirement), requirement);
  }
  return [...distinct.values()];
}

async function existingDrafts(root, planPath, family) {
  const drafts = new Map();
  const scenes = await localPath(root, 'tasks/s2_scenes/scenes');
  if (!scenes) return drafts;
  for (const entry of await fs.readdir(scenes, {withFileTypes: true})) {
    if (!entry.isDirectory()) continue;
    const directory = path.join(scenes, entry.name);
    const program = await readJSON(path.join(directory, 'scene_program.json'));
    const binding = program?.provenance?.sources?.find(source => source.kind === 'scene_plan' &&
      [planPath, family].some(plan => sameWorkspacePath(root, source.path, plan)));
    if (!binding?.scene_design_id) continue;
    const files = [path.join(directory, 'scene_program.json')];
    const reference = program.provenance.sources.find(source => source.kind === 'reference_image');
    if (reference?.path) files.push(reference.path);
    const project = await readJSON(path.join(directory, 'publish', 'threejs_source.json'));
    if (project?.project && project?.entry) {
      files.push(path.join(project.project, project.entry));
      for (const input of Object.keys(project.inputs || {})) files.push(path.join(project.project, input));
    }
    drafts.set(binding.scene_design_id, files);
  }
  return drafts;
}

async function handoffDirectory(root, segments) {
  let directory = root;
  for (const name of segments) {
    const target = path.join(directory, name);
    await fs.mkdir(target).catch(error => { if (error.code !== 'EEXIST') throw error; });
    directory = await localPath(root, target);
    if (!directory) throw new Error('Scene handoff directory leaves its managed workspace');
  }
  return directory;
}

export async function buildSceneAssignments(root, parentId, dispatch, signal) {
  const {batchKey, family, planPath, accepted, designs, questionGroups = []} = dispatch;
  const remaining = designs.filter(design => !accepted.has(design.id));
  if (!remaining.length) return {parentId, batchKey, planPath, tasks: []};
  const drafts = await existingDrafts(root, planPath, family);
  const tasks = [];
  const batchDirectory = await handoffDirectory(root, ['tasks', 'scene-delegation', encodeURIComponent(batchKey)]);
  for (const [index, design] of designs.entries()) {
    signal?.throwIfAborted();
    if (accepted.has(design.id)) continue;
    const outputDirectory = await handoffDirectory(root, [path.relative(root, batchDirectory), String(index + 1)]);
    const taskGroups = sceneTaskGroups(design, questionGroups);
    const inputFiles = [];
    const candidates = [...(drafts.get(design.id) || []), design.reference_image_path, design.source_path];
    for (const candidate of new Set(candidates)) {
      if (inputFiles.length === 32) break;
      const file = await localPath(root, candidate);
      if (file && (await fs.stat(file)).isFile()) inputFiles.push(file);
    }
    tasks.push({key: design.id, label: design.name || design.id, outputDirectory, inputFiles,
      prompt: [
        `Construct the complete scene for design.id=${JSON.stringify(design.id)} from the original S1 plan. Handle only this scene. Authorized materials: ${inputFiles.join(', ') || 'Frozen S1 design'}.`,
        `Frozen design for this scenario: ${JSON.stringify(design)}`,
        ...(taskGroups.length ? [
          `Task families and evidence requirements prioritized for this scenario: ${JSON.stringify(taskGroups)}`,
          'Merge objects, relations, editable states, and candidate camera positions required for these question families, creating around the same complete scene. Layout, modeling, materials, lighting, and implementation are up to you. Question family matching, parameter solving, and evidence reuse are handled by official tools.',
        ] : []),
        'Continue if a draft exists, preserving existing qualified assets, object identities, and camera positions. When calling benchforge_layout, the host binds the original plan and scene ID. Build the complete scene using Three.js and PBR materials.',
        'Render previews and read images in the sub-session; centrally correct obvious issues with shape, material, exposure, boundaries, and camera position.',
        'Publish the Three.js project using benchforge_task_code. Preserve original S1 object IDs; if the old draft differs, align using scene_brief_object_bindings. After the initial build passes, use the original design_task_id and first_build_review_id for pre-checks and formal collection; the service directly reads the frozen program and registers the original GLB.',
        'Independently complete layout receipt, initial review, pre-check, formal Isaac collection, and per-image review. On failure, locally revise based on actual receipts; resume if the same native job allows continuation.',
        'Write the scene name, title and summary in English. Reuse a matching accepted scene when authorized. Treat new views as observations of that scene and preserve deliberate physical variants.',
        'After obtaining production_acceptance.passed and enforced, call benchforge_scene_acceptance to save task_id, revision, scene_id, scene_version_id, the scene capability manifest, and receipt references. Check inventory tags against the requested measurement. A motion draft still needs a registered trajectory.',
      ].join('\n')});
  }
  return {parentId, batchKey, planPath, tasks};
}
