/** Own the workbench queries and their dependency-derived refresh keys. */
export function createWorkbenchData({useWorkbenchRecord, productionProductsRevision, pipelineForStage, sceneForStage}) {
  return function useWorkbenchData({requestWorkbench, workspacePath, sessionId, revision, visible,
    conversationRunning, route, renderTimeline, filters}) {
    const {catalogQuery, capability, catalogPage, sceneQuery, sceneOrigin, scenePage} = filters;
    const useRecord = (params, revision, interval, active) =>
      useWorkbenchRecord(requestWorkbench, params, revision, interval, active);
    const progress = useRecord(workspacePath ? {view: 'progress', workspace_path: workspacePath, session_id: sessionId} : null, revision, 3000, visible);
    const receiptsRevision = revision + ':' + productionProductsRevision(progress.value);
    const summary = useRecord(workspacePath ? {view: 'summary', workspace_path: workspacePath, session_id: sessionId} : null, receiptsRevision, 30000, visible);
    const rows = summary.value?.runs || [];
    const example = summary.value?.example || progress.value?.example;
    const pipelines = progress.value?.pipelines || [];
    const explicitRunId = rows.find((row) => row.id === route.run)?.id || pipelines.find((row) => row.id === route.run)?.id;
    const selectedRunId = example ? rows[0]?.id || '' : route.production && !route.run ? '' : explicitRunId ||
      pipelineForStage(route.stage, pipelines)?.id || (['S2', 'S3'].includes(route.stage) ? '' : rows[0]?.id || pipelines[0]?.id || '');
    const datasetRunId = route.production && !route.run ? '' : explicitRunId || pipelineForStage('S4', pipelines)?.id || selectedRunId;
    const datasets = (summary.value?.datasets || []).filter((row) => datasetRunId ? row.run_id === datasetRunId : !row.run_id);
    const selectedDataset = datasets.find((row) => row.id === route.dataset);
    const sceneJobs = progress.value?.scenes?.runs || [];
    const scene = route.production ? sceneJobs.find((row) => row.run_id === route.production) :
      sceneForStage(route.stage, sceneJobs) || sceneForStage('S2', sceneJobs);
    const sourceScene = selectedRunId ? null : scene;
    const run = useRecord(workspacePath && selectedRunId ? {view: 'run', run: selectedRunId, workspace_path: workspacePath, session_id: sessionId} : null, receiptsRevision, 10000, visible);
    const automaticScene = !route.run && !route.production ? sceneForStage('S2', sceneJobs) : null;
    const acceptedSceneIds = run.value?.id === selectedRunId ? run.value.scene_ids || [] : [];
    const artifactScene = route.production || acceptedSceneIds[0] || sourceScene?.run_id || automaticScene?.run_id;
    const artifactRunId = acceptedSceneIds.includes(artifactScene) ? selectedRunId : '';
    const observedScene = sceneJobs.find((row) => row.run_id === artifactScene);
    const activePreview = route.stage === 'S2' && observedScene && !observedScene.terminal;
    const sceneArtifacts = useRecord(workspacePath && artifactScene ?
      {view: 'stage_artifacts', scene: artifactScene, run: artifactRunId, session_id: sessionId, workspace_path: workspacePath} : null,
      receiptsRevision, activePreview ? 3000 : 0, visible && Boolean(activePreview));
    const catalog = useRecord(route.stage === 'S1'
      ? {view: 'catalog', q: catalogQuery, capability, page: catalogPage, page_size: 12} : null, revision);
    const dataset = useRecord(workspacePath && ['S4', 'S5'].includes(route.stage) && selectedDataset ?
      {view: 'dataset', dataset: route.dataset, template: route.template, split: route.split, q: route.q, page: route.page, page_size: route.size, workspace_path: workspacePath, session_id: sessionId} : null, receiptsRevision, 30000, visible);
    const sceneLibrary = useRecord(workspacePath && (!renderTimeline || route.stage === 'S1') ? {view: 'scene_library', workspace_path: workspacePath, session_id: sessionId,
      q: sceneQuery, origin: sceneOrigin, page: scenePage} : null, receiptsRevision, 30000, visible);
    const planSceneLibrary=useRecord(workspacePath && route.stage==='S1' ? {view:'scene_library',workspace_path:workspacePath,session_id:sessionId,
      origin:'selected',page_size:24} : null,receiptsRevision,30000,visible);
    const reviewRecord = useRecord(workspacePath ?
      {view:'stage_review',workspace_path:workspacePath,session_id:sessionId} : null, revision, 3000,
      (record) => visible && (conversationRunning ||
        ['waiting_user', 'paused', 'needs_input', 'check_failed'].includes(record.value?.state)));
    return {progress, receiptsRevision, summary, rows, example, pipelines, selectedRunId, datasetRunId,
      datasets, selectedDataset, sceneJobs, scene, sourceScene, run, artifactScene, observedScene,
      sceneArtifacts, catalog, dataset, sceneLibrary, planSceneLibrary, reviewRecord, activePreview, acceptedSceneIds, artifactRunId};
  };
}
