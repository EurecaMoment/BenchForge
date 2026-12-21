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
  const acceptance = Object.values(state?.steps || {}).find(step =>
    step.result?.schema === 'benchforge.scene-stage/v1')?.result;
  const accepted = new Set();
  if (sameWorkspacePath(root, state?.source_plan, planPath)) {
    for (const receipt of acceptance?.scenes || []) {
      if (receipt.state === 'accepted' && receipt.authority === 'production-service-task-record')
        accepted.add(receipt.scene_design?.id);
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
        `构造原 S1 计划中 design.id=${JSON.stringify(design.id)} 的完整场景。只负责这一场景。已授权材料：${inputFiles.join('、') || '冻结 S1 设计'}。`,
        `本场景冻结设计：${JSON.stringify(design)}`,
        ...(taskGroups.length ? [
          `本场景优先支持的题族及证据需求：${JSON.stringify(taskGroups)}`,
          '合并这些题族所需的对象、关系、可编辑状态和候选机位，围绕同一完整场景创作。布局、造型、材质、照明和实现方式由你决定。题族匹配、参数求解和证据复用由正式工具处理。',
        ] : []),
        '有原稿就接着做，保留已有合格资产、对象身份和机位。调用 benchforge_layout 时由宿主绑定原计划和场景 ID。用 Three.js 与 PBR 材质搭建完整场景。',
        '在子会话实际渲染预览并读图，把明显的形状、材质、曝光、边界和机位问题集中修正。',
        '用 benchforge_task_code 发布 Three.js 工程。保留原 S1 对象 ID，旧稿不同时用 scene_brief_object_bindings 对齐。首建通过后，预检和正式采集用原 design_task_id 与 first_build_review_id，服务直接读取冻结程序并登记原 GLB。',
        '独立完成布局回执、首建审查、预检、正式 Isaac 采集和逐图审查。失败时按真实回执局部修订，同一原生作业可续接即续接。',
        '取得 production_acceptance.passed 和 enforced 后调用 benchforge_scene_acceptance，保存 task_id、revision、scene_id、scene_version_id、场景能力清单及回执引用。场景库从正式回执登记，后续题族共享这一场景版本。',
      ].join('\n')});
  }
  return {parentId, batchKey, planPath, tasks};
}
