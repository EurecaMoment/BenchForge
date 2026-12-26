/** Read a legacy view preference for migration into the native session store. */
function legacyPreference(key) {
  try { return JSON.parse(localStorage.getItem(key) || 'null'); }
  catch { return null; }
}

import {qualifyToolNames, toolName} from '../../dsh/tools/benchmark/names.mjs';
import {stageSummary, COLLECTION_OPERATIONS} from '../../dsh/production/stages.mjs';

/** Create workbench state derivation functions, unifying stage selection, quantity progress, public artifacts, and local persistence defaults. */
export function createWorkbenchState({STAGES, sceneName}) {
  /** Read saved browsing positions per session, using current version defaults for backward compatibility. */
  function initialState(sessionId) {
    const fallback = {version: 3, stage: 'S1', run: '', production: '', dataset: '', template: '', split: '', q: '', page: 1, size: 24, layout: 'grid',
      runFilter: '', runListPage: 1, runListSize: 12, versionFilter: '', versionListPage: 1, versionListSize: 12};
    const saved = legacyPreference('bfw:benchforge:' + sessionId);
    if (saved?.version === 3) {
      const {tab, ...route} = saved;
      const stage = ({overview: 'S1', runs: 'S1', datasets: 'S4', quality: 'S5'})[tab] || saved.stage;
      return {...fallback, ...route, stage: STAGES.some((row) => row.id === stage) ? stage : 'S1', size: [24, 48, 96].includes(saved.size) ? saved.size : 24,
        page: Number.isSafeInteger(saved.page) && saved.page > 0 ? saved.page : 1,
        runListPage: Number.isSafeInteger(saved.runListPage) && saved.runListPage > 0 ? saved.runListPage : 1,
        versionListPage: Number.isSafeInteger(saved.versionListPage) && saved.versionListPage > 0 ? saved.versionListPage : 1,
        runListSize: [12, 24, 48].includes(saved.runListSize) ? saved.runListSize : 12,
        versionListSize: [12, 24, 48].includes(saved.versionListSize) ? saved.versionListSize : 12,
        layout: saved.layout === 'grid' ? 'grid' : 'table'};
    }
    return fallback;
  }
  /** Read session-saved production requirements, using safe defaults if missing or version-mismatched. */
  function initialDemand(sessionId) {
    const fallback = {version: 1, objective: '', count: '100', capability: '', sceneCount: '', storageBudget: '',
      mode: 'new', executionMode: 'production', quantityContract: 'minimum'};
    const saved = legacyPreference('bfw:production-request:' + sessionId);
    if (saved?.version !== 1) return fallback;
    return {...fallback, ...saved,
      executionMode: ['production', 'exploration'].includes(saved.executionMode) ? saved.executionMode : fallback.executionMode,
      quantityContract: ['exact', 'minimum', 'best_effort'].includes(saved.quantityContract) ? saved.quantityContract : fallback.quantityContract};
  }
  /** Convert saved scenario selections into explicit instructions, preserving revision identity and limiting allowed reuse sources. */
  function sceneConstraint(selection) {
    if (!selection) return '';
    return '\nScenario usage constraints (based on saved scenario selection):\n' + JSON.stringify({schema: selection.schema,
      selection_path: selection.selection_path, version: selection.version, selected_scenes: selection.sources || selection.selected,
      allow_new_scenes: selection.allow_new_scenes}, null, 2) +
      '\nOnly reuse scenarios checked in selected_scenes, using the collection, annotation, and scenario programs for the listed task_id and revision. Unchecked existing scenarios must not be used for this task.' +
      (selection.allow_new_scenes ? 'Allow generating new scenarios as needed, registering them uniformly to the scenario library after generation.' : 'Do not allow bypassing selection by creating, copying, or regenerating scenarios.') +
      'If selected scenarios are insufficient to meet requirements, record the gap truthfully and wait for the user to adjust scenario selection.\n';
  }
  /** Generate production requests based on new or append modes, including execution mode, quantity contracts, and scenario constraints. */
  function productionRequest(demand, selection) {
    if (demand.mode === 'append') return [
      'Apply these requirements to the current production task, retaining existing artifacts and failure evidence, and continue actual execution to completion.',
      'production_action=append',
      'execution_mode=' + (demand.executionMode || 'production') + ';quantity_contract=' + (demand.quantityContract || 'minimum') + '.',
      demand.objective.trim(),
    ].join('\n') + sceneConstraint(selection);
    return [
      'Please run a BenchForge dataset production task, fully completing the five stages: ' + stageSummary() + '. S3 collection includes annotations; do not write only the plan.',
      'production_action=new',
      'execution_mode=' + (demand.executionMode || 'production') + ';quantity_contract=' + (demand.quantityContract || 'minimum') + '.',
      'Production requirements: ' + demand.objective.trim(),
      'target_items=' + Number(demand.count) + ' This is the request target; handle shortages according to the quantity contract, and do not describe execution completion as meeting quantity targets or passing quality acceptance.',
      demand.capability.trim() ? 'Capabilities and template requirements: ' + demand.capability.trim() : 'Decompose and select applicable templates from the existing capability graph and question templates based on the above requirements.',
      demand.sceneCount ? 'Target scene count: ' + Number(demand.sceneCount) + '.' : '',
      demand.storageBudget ? 'Storage budget: ' + Number(demand.storageBudget) + ' GB.' : '',
      'Use currently integrated tools. S2 involves selecting or creating and validating a scene; preview does not equal completion of official data collection. S3 involves collecting trajectories, sensor data, and states within the validated scene, including annotation, alignment, and source verification. GT comes only from official, programmatic, or simulation sources; public tasks do not leak answers. Associate real receipts and artifacts from each stage with the current session.',
    ].filter(Boolean).join('\n') + sceneConstraint(selection);
  }
  /** Generate complete production context including five-stage review, plan templates, and scenario usage constraints. */
  function productionContext(selection, template) {
    return sceneConstraint(selection) +
      '\nFive stages: ' + stageSummary() + '. S3 collection includes annotations. Display real artifacts after each stage for backend inspection. The planner and runner issue stage receipts. Read the current stage status with '+toolName('stage_review')+'. Wait for user continuation when human confirmation is required; other production permissions automatically continue after checks pass. Repairs reuse the original stage receipt. During review, materials can be read, previews viewed, and preparation drafts edited, but formal data collection dependent on this stage must not be advanced, nor can scripts be started separately to bypass review.\n' +
      '\nWhen formulating or modifying evaluation plans, the following complete template must be followed; if a complete plan already exists and this request only requires continued execution, reuse the existing plan.\n' +
      qualifyToolNames(template.instructions) + '\n' + qualifyToolNames(template.scene_binding) + '\nSection requirements:\n' + JSON.stringify(template.sections, null, 2) +
      (template.native_episode_contract ? '\nContinuous motion and robot trajectory acceptance contract:\n' + JSON.stringify(template.native_episode_contract, null, 2) : '') +
      (template.annotation_source_contract ? '\nAnnotation source and recalculation contract:\n' + JSON.stringify(template.annotation_source_contract, null, 2) : '') +
      (template.scene_authoring ? '\nScenario title, summary, spatial relationships, and bidirectional revision contract:\n' + JSON.stringify(template.scene_authoring, null, 2) : '') +
      '\nUse the following structure for the assessment field of '+toolName('pipeline_plan')+':\n' + JSON.stringify(template.assessment, null, 2);
  }
  /** Extract short names suitable for UI display from internal paths or run identifiers. */
  function displayRef(value) {
    const parts = String(value || '').split(/[\\/]/).filter(Boolean);
    if (parts[0] === 'operations' && parts[1]) return 'Run' + parts[1].slice(0, 8);
    const visible = parts.filter((part) => !['steps', 'questions', 'dataset', 'pipeline_run'].includes(part));
    return visible[visible.length - 1] || String(value || '—');
  }
  /** Filter the list by searchable text and limit to the current page, returning the paginated slice and total page count. */
  function filteredPage(items, query, page, size, searchable) {
    const needle = String(query || '').trim().toLocaleLowerCase();
    const matches = needle ? items.filter((item) => searchable(item).toLocaleLowerCase().includes(needle)) : items;
    const pages = Math.max(1, Math.ceil(matches.length / size));
    const current = Math.min(Math.max(1, page), pages);
    return {items: matches.slice((current - 1) * size, current * size), total: matches.length, pages, page: current};
  }

  /** Normalize raw service task states to unified workbench lifecycle names. */
  const lifecycle = (value) => ({SUCCEEDED: 'completed', FAILED_FINAL: 'failed', CANCELED: 'canceled',
    READY: 'waiting', PENDING: 'waiting', RUNNING: 'running'}[value] || value || 'unknown');
  /** Infer overall background production status by synthesizing pipeline, parallel task, scenario, and generation task states. */
  function backgroundProductionState(value) {
    if (!value) return 'unknown';
    const states = [
      ...(value.pipelines || []).map((row) => lifecycle(row.state)),
      ...(value.parallel_tasks || []).map((row) => lifecycle(row.state)),
      ...(value.scenes?.runs || []).map((row) => lifecycle(row.state)),
      ...(value.operations || []).map((row) => lifecycle(row.state)),
      value.generation && value.generation.formal_stage_progress !== false
        ? lifecycle(value.generation.state) : null,
    ].filter(Boolean);
    if (states.includes('running')) return 'running';
    return states.length ? 'idle' : 'unknown';
  }
  /** Calculate stable refresh markers from terminal states and public artifact revisions, avoiding invalid artifact refreshes triggered by ordinary progress changes. */
  function productionProductsRevision(value) {
    /** Retain only terminal states such as completed, failed, and canceled as triggers for artifact refresh. */
    const terminal = (state) => ['completed', 'failed', 'canceled'].includes(lifecycle(state)) ? lifecycle(state) : null;
    /** Sort stably by entry identifier to eliminate spurious refreshes caused by service return order changes. */
    const sorted = (rows) => rows.sort((a, b) => String(a[0]).localeCompare(String(b[0])));
    /** Extract counts, revisions, and link versions of public artifacts to form stable artifact change summaries. */
    const artifacts = (row) => [row.artifact_revision ?? null, row.artifact_count ?? null,
      sorted((row.public_artifacts || []).map((file) => [file.url, file.revision ?? file.version ?? null]))];
    // Live counters and observation timestamps do not invalidate saved products.
    return JSON.stringify([
      sorted((value?.operations || []).filter((row) => terminal(row.state)).map((row) => [row.id, terminal(row.state)])),
      sorted((value?.pipelines || []).map((row) => [row.id, terminal(row.state), row.revision ?? null, row.decision?.state_rev, artifacts(row),
        sorted((row.steps || []).filter((step) => terminal(step.state)).map((step) => [step.id, terminal(step.state), step.artifact_revision ?? null]))])),
      sorted((value?.scenes?.runs || []).map((row) => [row.run_id, terminal(row.state),
        sorted((row.tasks || []).map((task) => [task.id, task.revision ?? null, terminal(task.state), artifacts(task)]))])),
      sorted((value?.parallel_tasks || []).filter((row) => terminal(row.state) || row.artifact_revision != null ||
        row.artifact_count > 0 || row.public_artifacts?.length).map((row) => [row.id, row.revision ?? null, terminal(row.state), artifacts(row)])),
      value?.current_collection && [value.current_collection.plan_path, value.current_collection.ledger_version,
        value.current_collection.status, sorted((value.current_collection.rows || []).map((row) => [row.design_id, row.task_id, row.revision]))],
      value?.generation && value.generation.formal_stage_progress !== false &&
        value.generation.state !== 'running' ? [value.generation.run_id || value.generation.plan_path,
        value.generation.state, value.generation.written_count, value.generation.verified_count, value.generation.published_count] : null,
    ]);
  }
  /** Infer the corresponding five-stage position based on task stage and workflow type. */
  const sceneStage = (row) => ['collect', 'collection', 'annotate'].includes(row.phase) ? 'S3' :
    row.workflow === 'scene' ? 'S2' : row.workflow === 'dataset' ? 'S4' :
    ({review: 'S5', publish: 'S5', export: 'S5', dataset: 'S4'}[row.phase] || 'S2');
  /** Prefer the most recent pipeline containing the target stage; collection stages may fall back to the scene production pipeline. */
  function pipelineForStage(id, pipelines) {
    /** Select the most recent pipeline containing the specified stage steps based on update time. */
    const latest = (stage) => pipelines.filter((row) => row.steps?.some((step) => step.stage === stage))
      .sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''))[0];
    return latest(id) || (id === 'S3' ? latest('S2') : null);
  }
  /** Prioritize active or successful records from applicable scenes, skipping cancelled items. */
  function sceneForStage(id, scenes) {
    const candidates = scenes.filter((scene) => scene.tasks?.some((task) => sceneStage(task) === id ||
      id === 'S3' && sceneStage(task) === 'S2'));
    const usable = candidates.filter((scene) => scene.state !== 'CANCELED');
    return usable.find((scene) => !scene.terminal && scene.state !== 'FAILED_FINAL') ||
      usable.find((scene) => scene.state === 'SUCCEEDED') || usable[0] || candidates[0];
  }
  /** Aggregate currently running scenario tasks and deduplicate them to prevent parallel activities from being overwritten by a single historical scenario. */
  function progressSceneForStage(id, selected, scenes = []) {
    const active = scenes.filter((row) => !row.terminal && !['SUCCEEDED', 'FAILED_FINAL', 'CANCELED'].includes(row.state) &&
      row.tasks?.some((task) => sceneStage(task) === id));
    if (!active.length) return selected;
    const seen = new Set();
    const tasks = active.flatMap((row) => row.tasks || []).filter((task) => {
      const key = task.id + ':' + task.revision;
      if (seen.has(key)) return false;
      seen.add(key); return true;
    });
    return {state: active.some((row) => row.state === 'RUNNING') ? 'RUNNING' : active[0].state, tasks};
  }
  /** Calculate scenario collection completion, failures, and gaps based on plan declarations and backend-registered design rows. */
  function registeredCollectionProgress(plan, current) {
    const design = plan?.assessment?.scenes;
    const designs = design?.designs || [];
    const total = Number(design?.target_scene_count ?? plan?.inputs?.target_scene_count) || designs.length;
    const reused = design?.selected_scenes || [];
    const targets = designs.length < total && designs.length + reused.length === total
      ? [...designs, ...reused.map((row) => ({...row, id: (row.task_id || row.id) + '@' + row.revision}))]
      : designs;
    const saved = new Map((current.rows || []).map((row) => [row.design_id, row]));
    const accepted = (current.rows || []).filter((row) => row.state === 'completed').length;
    const trusted = current.status === 'current' && current.target === total && targets.length === total &&
      saved.size === total && targets.every((row) => saved.has(row.id)) && current.accepted === accepted &&
      (current.rows || []).every((row) => ['completed', 'waiting'].includes(row.state));
    const rows = targets.map((target) => {
      const row = trusted ? saved.get(target.id) : null;
      const passed = row?.state === 'completed';
      return {id: target.id, scene_id: row?.scene_id || target.scene_id, run_id: row?.run_id,
        name: row?.name || sceneName(target.name) || 'Scene', state: passed ? 'completed' : 'waiting',
        statusLabel: passed ? 'scenePassed' : 'scenePending', phase: passed ? 'sceneNativeAccepted' : 'scenePending'};
    });
    return {rows, total, passed: trusted ? accepted : 0, state: trusted && accepted === total && total > 0 ? 'completed' : 'waiting',
      identityPending: !trusted, current: true, registrationStatus: current.status,
      notice: current.status === 'pending' ? 'scenePlanPending' : !trusted ? 'sceneSnapshotUnavailable' : null};
  }
  /** Strictly validate generation counts and states associated with the current plan, rejecting out-of-bounds or unattributed data. */
  function currentGeneration(value) {
    if (!value || value.formal_stage_progress === false || value.authority === 'diagnostic_only' ||
        !['current_applied_plan', 'current_plan_path_after_save'].includes(value.association) ||
        !Number.isSafeInteger(value.target_items) || value.target_items < 1 ||
        !Number.isSafeInteger(value.written_count) || !Number.isSafeInteger(value.verified_count) ||
        value.written_count < 0 || value.verified_count < 0 || value.written_count > value.target_items ||
        value.verified_count > value.target_items) return null;
    const heartbeat = value.heartbeat_at ?? value.updated_at;
    const age = Date.now() / 1000 - heartbeat;
    const fresh = value.fresh === true && Number.isFinite(age) && age >= 0 && age <= 30 && value.process_alive !== false;
    const eligible = value.contract_eligible_count;
    if (eligible != null && (!Number.isSafeInteger(eligible) || eligible < 0 || eligible > value.verified_count)) return null;
    const incomplete = value.state === 'complete' && (value.written_count !== value.target_items || value.verified_count !== value.target_items ||
      eligible != null && eligible !== value.target_items);
    return {...value, fresh, state: incomplete || value.state === 'running' && !fresh ? 'incomplete' : value.state};
  }
  /** Prefer registered collection progress; otherwise, derive production status from plan targets and the latest scene revision. */
  function sceneCollectionProgress(plan, scenes = [], current = null, pipeline = null) {
    const quotas = (pipeline?.steps || []).findLast((row) => row.stage === 'S2' && row.scene_quotas)?.scene_quotas;
    if (plan?.assessment?.scenes?.theme_quotas?.length) {
      if (!quotas) return {rows: [], total: 0, passed: 0, state: 'waiting', current: true,
        identityPending: true, notice: 'sceneSnapshotUnavailable'};
      const total = quotas.themes.reduce((sum, theme) => sum + theme.required_layouts, 0);
      const passed = quotas.themes.reduce((sum, theme) => sum + Math.min(theme.accepted_layouts, theme.required_layouts), 0);
      return {rows: [], total, passed, state: quotas.state, current: true, quotas};
    }
    if (current) return registeredCollectionProgress(plan, current);
    const design = plan?.assessment?.scenes;
    const declared = Number(design?.target_scene_count ?? plan?.inputs?.target_scene_count);
    const total = Number.isInteger(declared) && declared > 0 ? declared :
      design?.designs?.length || design?.selected_scenes?.length || 0;
    const targets = (design?.designs || []).map((row) => ({
      // This is a declared program filename, not a guess from a display name.
      id: row.scene_id || String(row.program_path || row.artifact || '').match(/([^/\\\s]+)\.scene_program\.json\b/)?.[1],
      name: row.name,
    })).filter((row) => row.id);
    const targetIds = new Set(targets.map((row) => row.id));
    const boundPlan = total > 0 && targetIds.size === total;
    /** Support seconds, milliseconds, and date strings, normalizing scene time to millisecond sort values. */
    const timestamp = (value) => {
      if (value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value))) {
        const number = Number(value); return number < 1e12 ? number * 1000 : number;
      }
      return Date.parse(value) || 0;
    };
    const latest = new Map();
    for (const run of scenes) {
      const tasks = (run.tasks || []).filter((task) => task.workflow === 'scene' ||
        sceneStage(task) === 'S2' && task.workflow !== 'asset');
      if (!tasks.length && (run.tasks?.length || !run.scene_id || !run.state)) continue;
      const groups = new Map();
      for (const task of tasks.length ? tasks : [null]) {
        const key = task?.scene_id || run.scene_id || run.run_id;
        if (!key) continue;
        groups.set(key, [...(groups.get(key) || []), task]);
      }
      for (const [key, candidates] of groups) {
        const task = candidates.filter(Boolean).sort((a, b) => (Number(b.revision) || 0) - (Number(a.revision) || 0) ||
          timestamp(b.updated_at || b.created_at) - timestamp(a.updated_at || a.created_at))[0];
        if (!run.state && !task?.state && !task?.queue) continue;
        const sceneId = task?.scene_id || run.scene_id;
        if (boundPlan && sceneId && !targetIds.has(sceneId)) continue;
        const created = timestamp(task?.created_at || run.created_at || run.updated_at || task?.updated_at);
        const updated = timestamp(run.updated_at || task?.updated_at || run.created_at);
        const candidate = {run, task, sceneId, created, updated};
        const prior = latest.get(key);
        if (!prior || created > prior.created || created === prior.created && updated > prior.updated) latest.set(key, candidate);
      }
    }
    const observed = [...latest.values()].map(({run, task, sceneId}) => {
      const nativeState = lifecycle(task?.state || run.state);
      const phase = task?.progress?.stage || task?.phase || run.progress?.stage || '';
      const acceptance = task?.acceptance?.passed ?? task?.acceptance_passed ?? run.acceptance?.passed ?? run.acceptance_passed;
      let state = 'waiting', label = 'scenePending';
      if (nativeState === 'completed' && acceptance !== false) {
        state = 'completed'; label = 'scenePassed';
      } else if (nativeState === 'failed' || acceptance === false && nativeState === 'completed') {
        state = 'failed'; label = 'sceneNeedsRepair';
      } else if (nativeState === 'canceled') {
        state = 'canceled'; label = 'sceneStopped';
      } else if (task?.queue || run.queue || nativeState === 'waiting') {
        state = 'waiting'; label = 'sceneQueued';
      } else if (nativeState === 'running' || lifecycle(run.state) === 'running') {
        state = 'running'; label = /repair|revis|retry/i.test(phase) ? 'sceneRepairing' : 'sceneCapturing';
      }
      return {id: sceneId || run.run_id, scene_id: sceneId, run_id: run.run_id,
        name: task?.name || run.name || sceneId || run.run_id, state, statusLabel: label,
        phase, task, error: task?.failure || task?.progress?.error || run.failure};
    });
    const rows = boundPlan ? [...targets.map((target) => observed.find((row) => row.scene_id === target.id) ||
      {id: target.id, scene_id: target.id, name: target.name || target.id, state: 'waiting', statusLabel: 'scenePending'}),
      ...observed.filter((row) => !row.scene_id)] : observed;
    if (!total && !rows.length) return null;
    const identityPending = rows.some((row) => !row.scene_id) || total > 0 && rows.length > total;
    const passed = rows.filter((row) => row.state === 'completed' && row.scene_id).length;
    const state = total > 0 && !identityPending && rows.length === total && passed === total ? 'completed' :
      rows.some((row) => row.state === 'running') ? 'running' : rows.some((row) => row.state === 'failed') ? 'failed' :
      rows.length && rows.every((row) => row.state === 'canceled') ? 'canceled' : 'waiting';
    return {rows, total, passed, state, identityPending};
  }
  /** Identify S3 JSON as visible annotation artifacts only if they match the same task, revision, and have corresponding images. */
  function annotationProducts(artifacts) {
    return artifacts.filter((row) => row.stage === 'S3' && row.kind === 'json' && artifacts.some((image) =>
      image.kind === 'image' && image.task_id === row.task_id && image.revision === row.revision &&
      image.file === row.file?.replace(/\.json$/, '.png')));
  }
  /** Infer current stage display status by synthesizing actual generation tasks and registered facts. */
  function completedPipelineStage(id, pipeline) {
    if (pipeline?.state !== 'completed') return false;
    const steps = (pipeline.steps || []).filter(row => row.stage === id);
    return steps.length > 0 && steps.every(row => row.state === 'completed') &&
      (id !== 'S3' || steps.some(row => COLLECTION_OPERATIONS.has(row.uses)));
  }
  function stageState(id, pipeline, scene, operations = [], planReceipt = null, artifacts = [], collection = null, generation = null, activity = null) {
    if (completedPipelineStage(id, pipeline)) return 'completed';
    const generated = id === 'S4' ? currentGeneration(generation) : null;
    if (generated?.state === 'running' && generated.fresh) return 'running';
    if (generated?.state === 'failed') return 'failed';
    if (generated?.state === 'incomplete') return 'needs_evidence';
    const recorded = recordedStageState(id, pipeline, scene, operations, planReceipt, artifacts, collection);
    if (recorded === 'unknown' && activity?.stopReason === 'max-tokens' && activity.stage === id) return 'incomplete';
    if (generated?.state === 'complete' && pipeline?.steps?.some((row) => row.stage === id) && recorded !== 'unknown') return recorded;
    return generated?.state === 'complete' && recorded !== 'completed' ? 'waiting' : recorded;
  }
  /** Derive recorded stage completion status based on plan receipts, pipeline steps, scenes, and collection evidence. */
  function recordedStageState(id, pipeline, scene, operations = [], planReceipt = null, artifacts = [], collection = null) {
    if (id === 'S1' && planReceipt) return 'completed';
    if (id === 'S2' && collection) return collection.state;
    const steps = (pipeline?.steps || []).filter((row) => row.stage === id);
    const collectionValidated = steps.some(row => COLLECTION_OPERATIONS.has(row.uses) && row.state === 'completed');
    const current = (scene?.tasks || []).filter((row) => sceneStage(row) === id);
    if (current.length) {
      if (scene.state === 'CANCELED' && current.some((row) => row.state !== 'SUCCEEDED')) return 'canceled';
      if (current.some((row) => row.state === 'FAILED_FINAL')) return 'failed';
      if (current.some((row) => row.queue) && !current.some((row) => row.state === 'RUNNING' && !row.queue)) return 'waiting';
      if (current.every((row) => row.state === 'SUCCEEDED')) {
        const parentSteps = (pipeline?.steps || []).filter((row) => row.stage === id);
        return parentSteps.some((row) => row.state !== 'completed')
          ? stageState(id, pipeline, null, operations, planReceipt, artifacts) :
          id === 'S3' && !collectionValidated ? 'previewable' : 'completed';
      }
      if (current.some((row) => row.state === 'RUNNING')) return 'running';
      return lifecycle(scene.state);
    }
    if (!steps.length) {
      if (id === 'S3' && artifacts.some(row => row.stage === 'S3')) return 'previewable';
      if (pipeline || scene) return 'unknown';
      const recorded = operations.filter((row) => row.stage === id);
      const state = recorded.find((row) => row.state === 'running')?.state || recorded[0]?.state || 'unknown';
      return id === 'S3' && state === 'completed' ? 'previewable' : state;
    }
    if (steps.every((row) => row.state === 'completed')) return id === 'S3' && !collectionValidated ? 'previewable' : 'completed';
    return steps.find((row) => row.state !== 'completed' && row.state !== 'unknown')?.state ||
      (pipeline.current?.stage === id && pipeline.state !== 'completed' ? pipeline.state : 'unknown');
  }
  return {initialState, initialDemand, sceneConstraint, productionRequest, productionContext, displayRef, filteredPage,
    lifecycle, backgroundProductionState, productionProductsRevision, sceneStage, pipelineForStage, sceneForStage, progressSceneForStage,
    registeredCollectionProgress, currentGeneration, sceneCollectionProgress, annotationProducts, stageState,
    recordedStageState, completedPipelineStage};
}
