import fs from 'node:fs/promises';
import path from 'node:path';
import {inside, nonempty, SynthesisError} from './synthesis_contract.mjs';
import {sameWorkspacePath} from '../../production/receipts.mjs';
import {savedPreparationPlan} from '../../tools/benchmark/preparation.mjs';
import {candidateWorkForShard} from './collection_candidates.mjs';

async function workspaceFile(root, value, label) {
  const file = await fs.realpath(path.resolve(root, nonempty(value, label)));
  if (file === root || !inside(root, file) || !(await fs.stat(file)).isFile())
    throw new SynthesisError(label + " must be a file in the current workspace", 403);
  return file;
}
async function readJSON(file) {
  return JSON.parse(await fs.readFile(file, "utf8"));
}
async function handoffDirectory(root, relative) {
  let current = root;
  for (const segment of relative.split(path.sep)) {
    const next = path.join(current, segment);
    await fs.mkdir(next).catch((error) => {
      if (error.code !== "EEXIST") throw error;
    });
    current = await fs.realpath(next);
    if (!inside(root, current) || !(await fs.stat(current)).isDirectory())
      throw new SynthesisError("Collection handoff leaves its workspace", 403);
  }
  return current;
}
function plannedCounts(selections) {
  const result = {};
  for (const selection of selections || []) {
    const ids = selection.template_ids || [];
    if (!ids.length || !Number.isSafeInteger(selection.count)) continue;
    ids.forEach((id, index) => {
      result[id] = (result[id] || 0) + Math.floor(selection.count / ids.length) + Number(index < selection.count % ids.length);
    });
  }
  return result;
}
var collectionSchema = (value) => [
  "benchforge.collection-stage/v1",
  "benchforge.observation-collection/v1",
  "benchforge.annotation-stage/v1"
].includes(value?.schema);
var sceneAccepted = (entry) => entry?.state === "completed" && entry.result?.schema === "benchforge.scene-stage/v1" && entry.result.state === "completed";

function stableObject(_key, value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
  return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]));
}

// A rewritten ledger is not a new collection opportunity. Keep quantities, quota
// gaps, validation categories and the actual accepted revisions in the work key.
function shardProgress([step, missing, accepted, groups, issues, coverage, gaps]) {
  const checks = [...new Set((issues || []).map(item => item?.check || 'validation'))].sort();
  return [step, missing, accepted, groups, checks, coverage, gaps];
}

export function collectionWorkIdentity(shards, sceneSources, split, preserve) {
  const progress = shards.map(shard => shardProgress([shard.step, shard.missing, shard.accepted,
    shard.question_group_ids, shard.issues, shard.coverage, shard.selection_gaps]));
  const lanes = shards.map(shard => candidateWorkForShard(shard).lane);
  const sources = sceneSources.map(row => [row.task_id, row.revision]).sort();
  return JSON.stringify({progress, lanes, sources, split, preserve}, stableObject);
}

export async function sameCollectionWork(root, task, current) {
  const saved = task.collection_identity;
  if (saved === current) return true;
  if (!saved?.startsWith('[')) return false;
  // Old batches recorded versions in the last two columns. Use the original
  // assignment to recover the active candidate lanes and source revisions.
  try {
    const {progress, lanes, sources} = JSON.parse(current);
    const prior = JSON.parse(saved).map(shardProgress);
    if (JSON.stringify(prior, stableObject) !== JSON.stringify(progress, stableObject)) return false;
    const file = await workspaceFile(root, path.join(task.outputDirectory, 'collection-assignment.json'), 'assignment');
    const assignment = await readJSON(file);
    const previous = assignment.scene_sources.map(row => [row.task_id, row.revision]).sort();
    const previousLanes = assignment.candidate_work.map(work => work.lane);
    return JSON.stringify(previous) === JSON.stringify(sources) && JSON.stringify(previousLanes) === JSON.stringify(lanes);
  } catch (error) {
    if (error.code === 'ENOENT' || error instanceof SyntaxError || error instanceof TypeError) return false;
    throw error;
  }
}

export async function readCollectionDispatch(root, parent, { planPath, run, automatic = false }, signal) {
  const binding = await savedPreparationPlan(root, planPath, parent, signal);
  const plan = await readJSON(binding.planPath);
  if (plan.production_contract !== "benchforge.production-stages/v1")
    throw new SynthesisError("Template deficit dispatch requires a frozen production plan");
  const runPath = path.resolve(root, run || path.join(path.dirname(binding.planPath), "pipeline_run"));
  const statePath = await workspaceFile(root, path.join(runPath, "state.json"), "run state");
  const readVersioned = async (file, label) => {
    const before = await fs.stat(file);
    const value = await readJSON(file);
    const stat = await fs.stat(file);
    if (before.size !== stat.size || before.mtimeMs !== stat.mtimeMs || before.ino !== stat.ino)
      throw new SynthesisError(label + " changed while being read; retry the same dispatch", 409);
    return { value, stat };
  };
  const { value: state, stat: stateStat } = await readVersioned(statePath, "Run state");
  if (!sameWorkspacePath(root, state.source_plan, binding.planPath) || state.run_path && !sameWorkspacePath(root, state.run_path, path.dirname(statePath)))
    throw new SynthesisError("Collection run and saved plan do not match", 409);
  const sceneSteps = (plan.steps || []).filter((step) => step.uses === "scene.acceptance");
  const sourcesReady = sceneSteps.length > 0 && sceneSteps.every((step) => sceneAccepted(state.steps?.[step.id]));
  const planned = new Map((plan.steps || []).filter((step) => ["collection.validate", "evidence.validate", "annotations.validate"].includes(step.uses)).map((step) => [step.id, step]));
  if (automatic && plan.collection_dispatch !== "template-deficits/v1" && (!planned.size || [...planned.values()].some((step) => !step.arguments?.evidence_template))) return null;
  // S4 question replay can emit the same envelope as S3 observation validation.
  // Only collection operations own S3 deficits, including on a resumed run.
  const reportSteps = new Set(planned.keys());
  if (!planned.size) {
    const knownSteps = new Set((plan.steps || []).map(step => step.id));
    for (const [id, entry] of Object.entries(state.steps || {})) {
      const result = entry?.result;
      if (!knownSteps.has(id) && collectionSchema(result) && (!result.stage || result.stage === 'S3'))
        reportSteps.add(id);
    }
  }
  const preflightPath = await workspaceFile(
    root,
    path.join(path.dirname(statePath), "s3-preflight.json"),
    "preflight report"
  ).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  const preflightFile = preflightPath ? await readVersioned(preflightPath, "S3 preflight report") : null;
  const preflight = preflightFile?.value;
  if (preflightFile && (preflight?.schema !== "benchforge.s3-preflight-dispatch/v1" || !preflight.report || !Array.isArray(preflight.scene_sources) || !sameWorkspacePath(root, preflight.source_plan, binding.planPath) || !sameWorkspacePath(root, preflight.run_path, path.dirname(statePath))))
    throw new SynthesisError("S3 preflight report does not match the saved plan and run", 409);
  const templateStepCounts = new Map();
  const sharedSelection = Boolean(plan.requirement_contract && planned.size === 1 &&
    ![...planned.values()][0]?.arguments?.evidence_template);
  for (const step of planned.values()) {
    const id = step.arguments?.evidence_template;
    if (id) templateStepCounts.set(id, (templateStepCounts.get(id) || 0) + 1);
  }
  if (preflight && !reportSteps.size) reportSteps.add("s3-preflight");
  const contracts = new Map((plan.template_contracts || []).map((row) => [row.id, row]));
  const counts = plannedCounts(plan.inputs?.selections);
  const split = plan.inputs?.split ?? plan.requirement_contract?.split;
  const preserve = plan.inputs?.preserve_source_splits === true;
  const reports = [], deficits = new Map();
  const sceneSources = new Map();
  for (const step of Object.values(state.steps || {})) {
    for (const row of step.result?.schema === "benchforge.scene-stage/v1" ? step.result.scenes || [] : []) {
      if (row.state === "accepted" && row.authority === "production-service-task-record") {
        if (split && !preserve && row.split && row.split !== split)
          throw new SynthesisError("Accepted scene partition conflicts with the frozen plan. Use a matching scene.", 409);
        sceneSources.set(row.task_id + ":" + row.revision, { task_id: row.task_id, revision: row.revision });
      }
    }
  }
  function add(id, shard) {
    if (!contracts.has(id)) throw new SynthesisError("The deficit report references an unfrozen template: " + id);
    let row = deficits.get(id);
    if (!row) {
      row = { template_id: id, missing: 0, accepted: 0, issues: [], shards: [], candidate_work: [] };
      deficits.set(id, row);
    }
    row.missing += shard.missing;
    row.accepted += shard.accepted;
    row.issues.push(...shard.issues);
    row.shards.push(shard);
    const work = candidateWorkForShard(shard);
    if (!shard.missing && !shard.issues.length) work.target_new_candidates = 0;
    row.candidate_work.push(work);
  }
  for (const stepId of reportSteps) {
    signal?.throwIfAborted();
    const step = planned.get(stepId), saved = state.steps?.[stepId];
    const summary = saved?.result;
    let report2 = collectionSchema(summary) ? summary : null;
    let reportPath = statePath;
    let stat = stateStat;
    const detailed = report2?.collection_path || report2?.annotations_path;
    if (detailed) {
      reportPath = await workspaceFile(root, detailed, "collection report");
      ({ value: report2, stat } = await readVersioned(reportPath, "Collection report"));
      if (!collectionSchema(report2)) throw new SynthesisError("The current collection report has an unsupported schema");
    }
    if (automatic && report2?.candidate_pool?.stopped) continue;
    const templateId = step?.arguments?.evidence_template;
    const preview = preflight?.shards?.[stepId] ?? (!preflight?.scoped && (!templateId || templateStepCounts.get(templateId) === 1) ? preflight?.report : null);
    if (preview && saved?.state !== "completed" && report2?.state !== "completed" && (!detailed || preflightFile.stat.mtimeMs > stat.mtimeMs)) {
      report2 = { ...preview, scene_sources: preflight.scene_sources };
      reportPath = preflightPath;
      stat = preflightFile.stat;
    }
    if (report2) {
      reports.push({ step: stepId, path: reportPath, version: [stat.size, stat.mtimeMs], value: report2 });
      for (const source of report2.scene_sources || []) sceneSources.set(source.task_id + ":" + source.revision, source);
    }
    if (templateId) {
      const question = (plan.steps || []).find((row) => row.uses === "templates.produce" && row.arguments?.evidence === "$" + stepId + ".evidence");
      const allocation = Array.isArray(question?.arguments?.selections) ? plannedCounts(question.arguments.selections) : counts;
      const quantity = step.question_group_count ?? allocation[templateId] ?? counts[templateId] ?? 0;
      const complete = saved?.state === "completed" && collectionSchema(summary) && summary.state === "completed";
      const initial = !report2 && sourcesReady && (!saved || saved.state === "needs_evidence" && summary?.stage === "S3" && !summary?.issue);
      if (!report2 && !initial) continue;
      if (initial) reports.push({ step: stepId, path: statePath, version: [stat.size, stat.mtimeMs], value: { state: "needs_evidence" } });
      const accepted = complete ? summary.per_template?.[templateId] ?? quantity :
        report2?.per_template?.[templateId] ?? report2?.annotations?.per_template?.[templateId] ?? 0;
      const missing = complete ? 0 : Math.max(0, quantity - accepted, report2?.shortfall?.[templateId] ?? 0);
      add(templateId, {
        step: stepId,
        missing,
        accepted,
        candidate_supply: plan.candidate_supply?.[stepId],
        candidate_pool: report2?.candidate_pool,
        question_group_ids: step.question_group_ids,
        slot_start: step.question_group_slot_start || 0,
        issues: complete ? [] : (report2?.issues || []).filter((row) => row.template_id === templateId || !row.template_id),
        coverage: report2?.instance_coverage?.[templateId] || null,
        selection_gaps: report2?.selection_witness?.deficits || null,
        report: reportPath,
        evidence: report2?.submitted_evidence || report2?.evidence
      });
    } else if (report2 || sharedSelection && sourcesReady) {
      const complete = saved?.state === "completed" && collectionSchema(summary) && summary.state === "completed";
      if (!report2) reports.push({step: stepId, path: statePath, version: [stat.size, stat.mtimeMs], value: {state: "needs_evidence"}});
      const ids = new Set([
        ...Object.keys(report2?.shortfall || {}),
        ...Object.keys(report2?.per_template || {}),
        ...(report2?.issues || []).map((row) => row.template_id).filter((id) => contracts.has(id)),
        ...(!report2 ? Object.keys(counts) : [])
      ]);
      for (const id of ids) add(id, {
        step: stepId,
        shared_selection: sharedSelection,
        missing: complete ? 0 : report2 ? report2.shortfall?.[id] || 0 : counts[id],
        accepted: report2?.per_template?.[id] || 0,
        report: reportPath,
        evidence: report2?.submitted_evidence || report2?.evidence,
        issues: complete ? [] : (report2?.issues || []).filter((row) => row.template_id === id || !row.template_id),
        coverage: report2?.instance_coverage?.[id] || null,
        selection_gaps: report2?.selection_witness?.deficits || null
      });
    }
  }
  if (!reports.length) {
    if (automatic) return null;
    throw new SynthesisError("Run the frozen pipeline once to obtain S3 needs_evidence, or use S3 preflight for a submitted ledger", 409);
  }
  const needed = [...deficits.values()].filter((row) => row.missing || row.issues.length).map((row) => {
    if (!Number.isSafeInteger(row.missing) || row.missing < 0)
      throw new SynthesisError("Collection shortfall must contain nonnegative template quantities");
    return {
      ...row,
      contract: contracts.get(row.template_id),
      coverage: row.shards.map((shard) => ({ step: shard.step, ...shard.coverage })),
      question_authoring_required: reports.some((report2) => report2.value.question_authoring_required === true),
      identity: collectionWorkIdentity(row.shards, [...sceneSources.values()], split, preserve)
    };
  }).sort((a, b) => a.template_id.localeCompare(b.template_id));
  const report = {
    split, preserve_source_splits: preserve,
    scene_sources: [...sceneSources.values()],
    question_authoring_required: reports.some((report2) => report2.value.question_authoring_required === true),
    validation_contract: reports.find((report2) => report2.value.validation_contract)?.value.validation_contract,
    require_native_episode: plan.assessment?.annotations?.require_native_episode === true || reports.some((report2) => report2.value.require_native_episode === true)
  };
  const sourceIdentity = JSON.stringify([
    binding.planPath,
    path.dirname(statePath),
    report.question_authoring_required,
    report.require_native_episode,
    needed.map(row => [row.template_id, row.identity])
  ]);
  return {
    ...binding,
    runPath: path.dirname(statePath),
    reportPath: reports[0].path,
    reports,
    report,
    sourceIdentity,
    reportVersion: [reports.reduce((sum, row) => sum + row.version[0], 0), Math.max(...reports.map((row) => row.version[1]))],
    deficits: needed
  };
}
export async function buildCollectionAssignments(root, parentId, dispatch, { batchKey, inputFiles = [] } = {}, signal) {
  const version = dispatch.reportVersion.join("-");
  batchKey ||= "s3-deficits:" + parentId + ":" + path.basename(path.dirname(dispatch.runPath)) + ":" + version;
  if (!dispatch.deficits.length)
    return { parentId, batchKey, planPath: dispatch.planPath, tasks: [] };
  const directory2 = await handoffDirectory(root, path.join("tasks", "collection-delegation", encodeURIComponent(batchKey)));
  if (!Array.isArray(inputFiles)) throw new SynthesisError("input_files must be a list of explicit workspace inputs");
  const explicitInputs = [];
  for (const file of inputFiles) {
    const input = await fs.realpath(path.resolve(root, nonempty(file, "input file")));
    if (input === root || !inside(root, input)) throw new SynthesisError("Collection input leaves the workspace", 403);
    explicitInputs.push(input);
  }
  const tasks = [];
  for (const deficit of dispatch.deficits) {
    signal?.throwIfAborted();
    const outputDirectory = await handoffDirectory(root, path.join(path.relative(root, directory2), encodeURIComponent(deficit.template_id)));
    const assignmentPath = path.join(outputDirectory, "collection-assignment.json");
    const evidencePaths = [...new Set(deficit.shards.map((row) => row.evidence).filter(Boolean))];
    const evidence = await Promise.all(evidencePaths.map((file) => workspaceFile(root, file, "evidence")));
    const reportPaths = [...new Set(deficit.shards.map((row) => row.report))];
    const assignment = {
      schema: "benchforge.collection-shard-handoff/v1",
      plan: dispatch.planPath,
      run: dispatch.runPath,
      report: dispatch.reportPath,
      evidence: evidencePaths,
      evidence_bases: evidence.map((file) => path.dirname(file)),
      report_version: dispatch.reportVersion,
      ...Object.fromEntries(Object.entries(deficit).filter(([key3]) => key3 !== "identity")),
      question_authoring_required: dispatch.report.question_authoring_required === true,
      validation_contract: dispatch.report.validation_contract,
      split: dispatch.report.split,
      preserve_source_splits: dispatch.report.preserve_source_splits,
      scene_sources: dispatch.report.scene_sources || [],
      require_native_episode: dispatch.report.require_native_episode === true
    };
    const text2 = JSON.stringify(assignment, null, 2);
    try {
      await fs.writeFile(assignmentPath, text2, { flag: "wx" });
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      if (await fs.readFile(assignmentPath, "utf8") !== text2)
        throw new SynthesisError("The batch already binds another deficit report; use a new batch key", 409);
    }
    const inputs = [...new Set([assignmentPath, ...reportPaths, ...evidence, ...explicitInputs])];
    tasks.push({
      key: deficit.template_id,
      label: "S3 " + deficit.template_id,
      collection_template_id: deficit.template_id,
      collection_run: dispatch.runPath,
      collection_identity: deficit.identity,
      outputDirectory,
      inputFiles: inputs,
      prompt: [
        "Fill only template " + deficit.template_id + " using the granted snapshot of this frozen assignment: " + assignmentPath + ".",
        "The official preflight admitted " + deficit.accepted + " rows and still needs " + deficit.missing + ".",
        dispatch.report.split && !dispatch.report.preserve_source_splits
          ? "Use only accepted sources in split " + dispatch.report.split + " and retain that split on every row."
          : "Keep the original accepted source partition on every row.",
        "For static RGB, reference the accepted view_index. For trajectory RGB, use each certified batch_id, job_id and view_id in provenance.retained_frames in media order. Only attach native_episode_id for the actual episode. Keep private depth, labels and evidence out of RGB media.",
        "The frozen S1 reserve is recorded in assignment.candidate_work. For each step, produce up to target_new_candidates additional distinct rows in its named lane. Include previously submitted rows for that step in the replacement ledger, then add only the bounded new candidates so the total never exceeds candidate_limit. Fill the primary candidate limit first. When the lane is fallback, include the earlier primary rows plus the bounded fallback rows. Every row still must pass the unchanged formal S3, S4 and S5 checks.",
        "Read selection_gaps along with the assigned template contract, coverage and failed-record diagnostics. Prefer candidates that fill the listed layout, condition or answer gaps. Reuse accepted observations and keep creative scenario choices compatible with the original requirement.",
        "For static center or depth candidates, call benchforge_task_code action=project on the accepted scene first. Use its optical_calibration and center_observation together for center measurements. In a public calibration card that explicitly allows center measurements, use center_basis=projected_native_aabb_center and frames[].center_observations keyed by public labels. RGB-D samples describe the hit surface; check visibility before marking an image.",
        "Write lightweight candidate JSONL with canonical native references, then call benchforge_task_code action=screen with evidence pointing to that file before preparing large attachments. For a draft template, copy the granted frozen plan into your workspace and pass its local path as plan. The screen uses official candidate_identity or observation_identity as appropriate. Follow next_offset for further pages. The parent screens handed-off candidates with its original run to include formally admitted identities.",
        dispatch.report.question_authoring_required ? "This S3 receipt certifies observations before question authoring. Supply the required source, channel and instance bindings; question authoring follows accepted S3 evidence." : "Check provenance, public-image bindings, answer uniqueness and native replay on a small batch before expanding candidates.",
        deficit.shards.some(row=>row.shared_selection) ?
          "Return only your template's new candidate rows for the joint collection. The parent submits new ledgers together in an evidence_by_step array for S3 to merge with retained observations and validate against the joint quotas." :
          "Return candidate rows and dependencies in your assigned directory. The parent binds primary ledgers through candidate_evidence_by_step and fallback ledgers through candidate_fallback_by_step. Keep each step in its declared lane. Fetch accepted evidence using its exact task_id and revision.",
        "If a required file, view, channel or episode is unavailable, save the exact missing source request in manifest.json. The parent coordinates compatible collection and owns its original native jobs. Save reusable evidence and continue independent candidate work.",
        "Use BENCHFORGE_WORKSPACE_ROOT to resolve remapped inputs and BENCHFORGE_TASK_OUTPUT_DIR for task-code outputs. Use action=submit with a stable request_key for long task-code operations and preserve the returned job ID. Save incremental output and a manifest so a resumed worker continues existing files.",
        "Report candidate count, formal duplicate count, replay failures, ready question groups and concrete unresolved inputs in manifest.json. Include each final JSONL path relative to the handoff directory and the exact assigned collection step IDs. The parent passes these files to bindings.evidence_by_step and submits ready shards through formal S3/S4 validation."
      ].join("\n")
    });
  }
  return { parentId, batchKey, planPath: dispatch.planPath, tasks };
}

