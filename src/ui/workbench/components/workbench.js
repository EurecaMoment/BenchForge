import {historic} from '../../../dsh/production/legacy_input.mjs';

import {createWorkbenchData} from '../workbench-data.js';
/** Compose workbench view components, injecting shared state derivation, native input, and artifact reading capabilities. */
export function createWorkbenchComponent({React, helpers, components}) {
  const h = React.createElement;
  const {status, button, card, empty, json, sceneName, questionText, planValue, planMarkdown,
  planMarkdownView, planEditInstruction, table, select, initialState, productsResourceAddress,
  displayRef, filteredPage, useRecord: useWorkbenchRecord, usePanelVisible, lifecycle,
  productionProductsRevision, sceneStage, pipelineForStage, sceneForStage, progressSceneForStage,
  registeredCollectionProgress, currentGeneration, sceneCollectionProgress, annotationProducts,
  stageState, recordedStageState,
  STAGES, PLAN_SECTIONS, PLAN_FIELDS, styles, workbenchPolish, dictionaries} = helpers;
  const {TemplateCatalog, RunDetails, executionStage, reportedProgress, progressAmount, ParallelProgress,
    StageProgress, PublicObservation, QuestionDialog, firstImage, sceneProjects, SceneGallery, SceneVideo,
    SceneLibrary, PreviewDialog, ArtifactGallery, CaptureGallery, StageReviewPanel, PlanProduct, ReportProduct, Quality} = components;
  const useWorkbenchData = createWorkbenchData({useWorkbenchRecord, productionProductsRevision,
    pipelineForStage, sceneForStage});
  function useSceneSelection({sceneLibrary, requestWorkbench, workspacePath, sessionId, selectionSubmitLock, t}) {
    const [sceneChoice, setSceneChoice] = React.useState(null);
    const [sceneSaving, setSceneSaving] = React.useState(false);
    const [sceneError, setSceneError] = React.useState('');
    const sceneSaveLock = React.useRef(false);
    const pendingSceneChoice = React.useRef(null);
    const inFlightSceneChoice = React.useRef(null);
    const lastSceneLibrary = React.useRef(null);
    if (sceneLibrary.value) lastSceneLibrary.current = {workspacePath, sessionId, value: sceneLibrary.value};
    const sceneLibraryView = sceneLibrary.value ? sceneLibrary : {...sceneLibrary, value: lastSceneLibrary.current?.workspacePath === workspacePath && lastSceneLibrary.current.sessionId === sessionId
      ? lastSceneLibrary.current.value : null};
    const savedSceneSelection = sceneLibraryView.value?.selection;
    const currentSceneSelection = sceneChoice && (!savedSceneSelection || sceneChoice.version >= savedSceneSelection.version)
      ? sceneChoice : savedSceneSelection;
    const chooseScenes = async (update) => {
      if (selectionSubmitLock?.current || !currentSceneSelection) return;
      const draft = update(pendingSceneChoice.current || inFlightSceneChoice.current || currentSceneSelection);
      pendingSceneChoice.current = draft;
      setSceneChoice(draft);
      if (sceneSaveLock.current) return;
      sceneSaveLock.current = true;
      setSceneSaving(true);
      setSceneError('');
      let saved = currentSceneSelection;
      try {
        while (pendingSceneChoice.current) {
          inFlightSceneChoice.current = pendingSceneChoice.current;
          const {selected, allow_new_scenes} = inFlightSceneChoice.current;
          pendingSceneChoice.current = null;
          const value = await requestWorkbench({view: 'scene_selection', workspace_path: workspacePath, session_id: sessionId},
            {body: {version: saved.version, selected, allow_new_scenes}});
          if (value.error) throw new Error(value.error);
          saved = value;
          if (!pendingSceneChoice.current) setSceneChoice(saved);
        }
      } catch (error) {
        pendingSceneChoice.current = null;
        setSceneChoice(saved);
        setSceneError(t('sceneSaveFailed') + ' ' + error.message);
      } finally {
        inFlightSceneChoice.current = null;
        sceneSaveLock.current = false;
        setSceneSaving(false);
      }
    };
    return {sceneLibraryView, currentSceneSelection, sceneSaving, sceneError, chooseScenes, sceneSaveLock, setSceneChoice};
  }

  function SceneLibraryPanel({t, sessionId, useSessions, requestWorkbench}) {
    const panelRef = React.useRef(null);
    const visible = usePanelVisible(panelRef);
    const workspacePath = useSessions((state) => state.byId[sessionId]?.cwd || '');
    const [revision, setRevision] = React.useState(0);
    const [query, search] = React.useState('');
    const [origin, filter] = React.useState('all');
    const [page, setPage] = React.useState(1);
    const [preview, setPreview] = React.useState(null);
    const sceneLibrary = useWorkbenchRecord(requestWorkbench, workspacePath ? {
      view: 'scene_library', workspace_path: workspacePath, session_id: sessionId, q: query, origin, page,
    } : null, revision, 30000, visible);
    const {sceneLibraryView, currentSceneSelection, sceneSaving, sceneError, chooseScenes} =
      useSceneSelection({sceneLibrary, requestWorkbench, workspacePath, sessionId, t});
    return h('div', {ref: panelRef, className:'bfw-root bfw-timeline-detail', 'data-benchforge-workbench':'true'},
      h('style', null, styles), h('style', null, workbenchPolish),
      h('div', {className:'bfw-shell'},
        h(SceneLibrary, {record: sceneLibraryView, selection: currentSceneSelection, saving: sceneSaving,
          error: sceneError, choose: chooseScenes, query, search: value => {search(value); setPage(1);},
          origin, filter: value => {filter(value); setPage(1);}, page: setPage,
          refresh: () => setRevision(value => value + 1), preview: setPreview, t}),
        preview && h(PreviewDialog, {key:preview.url || preview.title, item:preview, close:() => setPreview(null), t})));
  }

  /** Manage the current session's five-stage browsing, scene selection, plan editing, and production continuation, keeping query and native input states consistent. */
  function Workbench({t, embedded = false, focusedTask, timelineRoute, renderTimeline, sessionId, useResource, useSessions, useSession, useProjection, useInput, inputActions, canSubmit = false,
    stopExecution, requestWorkbench, useStore, actions, configureProduction}) {
    /** Bind the workbench requester to the current component, reusing query and polling state hooks. */
    const useRecord = (params, revision, interval, active) =>
      useWorkbenchRecord(requestWorkbench, params, revision, interval, active);
    const panelRef = React.useRef(null);
    const visible = usePanelVisible(panelRef);
    const {route: storedRoute, demand} = useStore((value) => value);
    const route = timelineRoute ? {...storedRoute, ...timelineRoute} : storedRoute;
    const [revision, setRevision] = React.useState(0);
    const [sample, setSample] = React.useState(null);
    const [search, setSearch] = React.useState(route.q);
    const [notice, setNotice] = React.useState('');
    const [catalogQuery, setCatalogQuery] = React.useState('');
    const [catalogPage, setCatalogPage] = React.useState(1);
    const [capability, setCapability] = React.useState('');
    const [preview, setPreview] = React.useState(null);
    const [sending, setSending] = React.useState(false);
    const [demandError, setDemandError] = React.useState('');
    const [sceneQuery, setSceneQuery] = React.useState('');
    const [sceneOrigin, setSceneOrigin] = React.useState('all');
    const [scenePage, setScenePage] = React.useState(1);
    const selectionSubmitLock = React.useRef(false);
    const submitLock = React.useRef(false);
    const pendingSubmission = React.useRef(null);
    const lastSubmitted = React.useRef('');
    const inputState = useInput((state) => state);
    const sessionState = useSession((state) => state);
    const productionActivity = useProjection('benchforgeProduction');
    const update = actions.updateRoute;
    const workspacePath = useSessions((state) => state.byId[sessionId]?.cwd || '');
    const productResource = useResource(visible ? productsResourceAddress(sessionId, workspacePath) : '');
    const conversationProductItems = (productResource.value?.items || []).filter((row) => row.status === 'available')
      .map((row) => ({...row, file: row.name}));
    const unassignedProductItems = conversationProductItems.filter((row) => !row.stage);
    const unavailableProductCount = (productResource.value?.items || []).filter((row) => row.status !== 'available').length;
    const conversationRunning = sessionState.running;
    const attachments = inputState.attachmentIds || [];
    const hasComposerContent = Boolean(inputState.draft || attachments.length);
    const {progress, receiptsRevision, summary, rows, example, pipelines, selectedRunId, datasetRunId,
      datasets, selectedDataset, sceneJobs, scene, sourceScene, run, artifactScene, observedScene,
      sceneArtifacts, catalog, dataset, sceneLibrary, planSceneLibrary, reviewRecord, activePreview, acceptedSceneIds, artifactRunId} = useWorkbenchData({
      requestWorkbench, workspacePath, sessionId, revision, visible, conversationRunning, route,
      renderTimeline, filters: {catalogQuery, capability, catalogPage, sceneQuery, sceneOrigin, scenePage},
    });
    /** Submit operations or instructions to the current review, carrying review identity and triggering UI refresh. */
    const reviewAction = async (action,instruction='') => {
      const reviewId = reviewRecord.value?.review_id;
      const value = await requestWorkbench({view: 'stage_review', workspace_path: workspacePath, session_id: sessionId},
        {body: {action, ...(reviewId ? {review_id: reviewId} : {}), instruction}});
      if (value.error) throw new Error(value.error);
      setRevision(old => old+1);
      return value;
    };
    const {sceneLibraryView, currentSceneSelection, sceneSaving, sceneError, chooseScenes, sceneSaveLock, setSceneChoice}
      = useSceneSelection({sceneLibrary, requestWorkbench, workspacePath, sessionId, selectionSubmitLock, t});
    const sampleId = sample?.row_index;
    const currentSample = sample ? dataset.value?.items.find((row) => row.row_index === sampleId &&
      (row.item_id || row.id) === (sample.item_id || sample.id)) : null;
    const questionSceneTask = /^scene-v1:(sf_[a-zA-Z0-9_-]+\.scene\d+)$/.exec(currentSample?.scene_group_id || '')?.[1];
    const questionSceneRun = questionSceneTask?.split('.')[0];
    const questionRun = selectedDataset?.run_id;
    const questionReferences = useRecord(route.stage === 'S4' && questionRun && questionSceneRun && !example ?
      {view:'stage_artifacts', scene:questionSceneRun, run:questionRun, workspace_path:workspacePath, session_id:sessionId} : null, revision);
    const answer = useRecord(route.stage === 'S4' && renderTimeline && currentSample && !example ?
      {view:'question_answer', dataset:route.dataset, item:String(currentSample.row_index + 1),
        item_id:currentSample.item_id || currentSample.id, workspace_path:workspacePath, session_id:sessionId} : null, revision);
    React.useEffect(/** Close old questions after switching datasets, pagination, or sample filters to avoid displaying content not belonging to the current list. */ () => { setSample(null); }, [route.dataset, route.page, route.size, route.template, route.split, route.q]);
    React.useEffect(/** Close old artifact previews when switching running or source scenarios; independent scenario library previews may remain. */ () => {setPreview((current) => current?.library ? current : null);}, [selectedRunId, sourceScene?.run_id]);
    React.useEffect(/** Adjust the current page to the last existing page if dataset updates reduce the total page count. */ () => {
      if (dataset.value && route.page > Math.max(1, dataset.value.pages)) update({page: Math.max(1, dataset.value.pages)});
    }, [dataset.value, route.page]);
    React.useEffect(/** Close the dialog and indicate the sample has been removed if the current preview sample is no longer in the latest data. */ () => {
      if (sample && dataset.value && !currentSample) {setSample(null); setNotice(t('sampleRemoved'));}
    }, [dataset.value, sample, currentSample]);
    React.useEffect(/** Close sample details when leaving the dataset stage; keep previews consistent with the current stage. */ () => {
      if (route.stage !== 'S4') setSample(null);
    }, [sampleId, route.stage]);
    React.useEffect(/** Clear vanished runs after summary refresh, and select the first available dataset if the current dataset becomes invalid. */ () => {
      if (!summary.value) return;
      const patch = {};
      if (route.run && !rows.some((row) => row.id === route.run)) patch.run = '';
      if (!selectedDataset && (route.dataset || datasets.length)) Object.assign(patch, {dataset: datasets[0]?.id || '', template: '', split: '', q: '', page: 1});
      if (Object.keys(patch).length) update(patch);
    }, [summary.value, selectedRunId, route.run, route.dataset]);
    const runListing = filteredPage(rows, route.runFilter, route.runListPage, route.runListSize,
      (row) => [row.label, row.id, row.state].join(' '));
    const versionListing = filteredPage(datasets, route.versionFilter, route.versionListPage, route.versionListSize,
      (row) => [row.workspace, row.version, row.run_id, row.state].join(' '));
    const stage = STAGES.find((step) => step.id === route.stage) || STAGES[0];
    const pipeline = pipelines.find((row) => row.id === selectedRunId);
    const sceneFiles = sceneArtifacts.value?.items || [];
    const authoritativeStages = new Set(sceneFiles.map(row => row.stage));
    const conversationFiles = example ? [] : conversationProductItems.filter(row =>
      !authoritativeStages.has(row.stage) &&
      (!route.production || row.run_id === route.production || observedScene?.tasks?.some(task => task.id === row.task_id)));
    const allStageFiles = [...(sourceScene ? [] : run.value?.stage_artifacts || []), ...sceneFiles, ...conversationFiles];
    const stageFiles = allStageFiles.filter((row) => row.stage === stage.id).map((row) => ({...row,
      image_url: row.stage === 'S3' && row.kind === 'json' ? allStageFiles.find((image) => image.kind === 'image' &&
        image.task_id === row.task_id && image.revision === row.revision && image.file === row.file?.replace(/\.json$/, '.png'))?.url : undefined}));
    const activePipeline = sourceScene ? null : pipeline;
    /** Select the pipeline corresponding to navigation based on explicit run selection or stage context. */
    const navigationPipeline = (id) => !route.run && !route.production
      ? pipelineForStage(id, pipelines) || (['S2', 'S3'].includes(id) ? null : activePipeline) : activePipeline;
    /** Explicit runs prioritize their source scenario; otherwise, select the applicable scenario for the current stage. */
    const navigationScene = (id) => route.run || route.production ? sourceScene :
      navigationPipeline(id) ? null : sceneForStage(id, sceneJobs);
    /** Insert operation instructions into the native input box and enable append production configuration, prompting the user to continue in the input box. */
    const prepare = (text = '') => {
      if (typeof inputActions?.submit !== 'function') {setNotice(t('noSendInterface')); return;}
      if (typeof text === 'string' && text.trim()) {
        const span = inputActions.captureInsertion();
        if (!inputActions.insertText(text + '\n', {...span, end: span.start})) {setNotice(t('draftBusy')); return;}
      }
      try {configureProduction({...demand, mode: 'append'}, true);}
      catch (error) {setNotice(error.message); return;}
      actions.requestChange();
      setNotice(t('continueInComposer'));
    };
    /** Verify permissions, input idleness, and pending content, avoiding duplicate submissions or overwriting unsent user drafts. */
    const submitRequest = (payload, setError) => {
      if (submitLock.current || payload.submitted || lastSubmitted.current === payload.text) return false;
      if (!canSubmit) {setError(t('permissionsPending')); return false;}
      if (typeof inputActions?.submit !== 'function') {setError(t('noSendInterface')); return false;}
      if (!payload.text.trim()) {setError(t('requestRequired')); return false;}
      if (inputState.phase !== 'plain' || inputState.claim) {setError(t('sendBusy')); return false;}
      if (pendingSubmission.current?.inserted && pendingSubmission.current.text !== payload.text) {
        setError(t('previousUnsentRequest')); return false;
      }
      if (hasComposerContent && !pendingSubmission.current?.inserted) {
        prepare(); setError(t('continueInComposer')); return false;
      }
      payload = pendingSubmission.current?.inserted ? pendingSubmission.current : payload;
      submitLock.current = true; setSending(true); setError('');
      try {
        if (!payload.inserted) {
          const span = inputActions.captureInsertion();
          if (!inputActions.insertText('\n' + payload.text + '\n', {...span, end: span.start})) {
            setError(t('draftBusy')); return false;
          }
          payload.inserted = true;
          pendingSubmission.current = payload;
        }
        inputActions.submit();
        payload.submitted = true;
        lastSubmitted.current = payload.text;
        pendingSubmission.current = null;
        setNotice(t('sent'));
        return true;
      } catch (error) {
        setError(t('sendFailed') + ' ' + error.message);
        return false;
      } finally {submitLock.current = false; setSending(false);}
    };
    /** Save and validate scenario constraints before sending, coordinating review instructions and run stops to prevent concurrent sends. */
    const submitWithScenes = async (payload, setError) => {
      if (selectionSubmitLock.current || submitLock.current || sceneSaveLock.current) return false;
      if (!canSubmit) {setError(t('permissionsPending')); return false;}
      if (hasComposerContent && !pendingSubmission.current?.inserted) {prepare(); setError(t('continueInComposer')); return false;}
      selectionSubmitLock.current = true; setSending(true); setError('');
      let readError = 'sceneSelectionReadFailed';
      try {
        if (!payload.reviewContinued && ['waiting_user','paused','needs_input','check_failed'].includes(reviewRecord.value?.state)) {
          await reviewAction('instruction',payload.text);
          if (conversationRunning) await stopExecution();
          payload={...payload,text:'User instructions during stage waiting have been saved. First read stage_review(action=status), apply the following requirements, then process subsequent stages; do not bypass waiting gates.\n'+payload.text};
        }
        const value = await requestWorkbench({view: 'scene_selection', workspace_path: workspacePath, session_id: sessionId});
        if (value.error) throw new Error(value.error);
        if (currentSceneSelection && value.version !== currentSceneSelection.version) {
          setSceneChoice(value); setError(t('sceneChanged')); return false;
        }
        if (!value.sources?.length && !value.allow_new_scenes) {setError(t('chooseSceneRequired')); return false;}
        readError = 'templateReadFailed';
        const template = await requestWorkbench({view: 'plan_template', workspace_path: workspacePath, session_id: sessionId});
        if (template.schema !== 'benchforge.assessment-template/v1' || !template.assessment) {
          setError(t('templateReadFailed')); return false;
        }
        return submitRequest({...payload, text: payload.text + helpers.productionContext(value, template)}, setError);
      } catch (error) {setError(t(readError) + ' ' + error.message); return false;}
      finally {selectionSubmitLock.current = false; setSending(false);}
    };
    /** Save the current session plan revision; clear old run positioning and refresh artifacts when actual changes occur. */
    const savePlan=async(edit)=>{
      const value = await requestWorkbench({view: 'plan_edit', workspace_path: workspacePath, session_id: sessionId},
        {body: edit});
      if (value.error) throw new Error(value.error);
      if(value.state!=='unchanged'){update({run:'',production:''});setRevision((value)=>value+1);}
      return value;
    };
    /** Stop the currently executing session first, then submit precise apply instructions for the saved plan revision. */
    const applyPlanEdit=async(path,setError)=>{
      if(conversationRunning)await stopExecution();
      return submitWithScenes({text:planEditInstruction(path),
        inserted:false,reviewContinued:true},setError);
    };
    /** Switch to the pipeline run selected by the user. */
    const openRun = (id) => update({run: id});
    /** Switch dataset and reset sample filtering, pagination, and search drafts. */
    const changeDataset = (id) => { update({dataset: id, template: '', split: '', q: '', page: 1}); setSearch(''); };
    /** Switch to the target dataset and navigate to the dataset production stage. */
    const openDataset = (id) => {changeDataset(id); update({stage: 'S4'});};
    /** Set selected sample as content of the problem details dialog. */
    const openSample = (item) => setSample(item);
    /** Display query failure prompts and a reload button. */
    const readFailure = () => h('div', {className: 'bfw-empty'}, t('readFailed'), ' ', button(t('retry'), () => setRevision((value) => value + 1)));
    /** Convert the run list into a navigable table containing status, steps, artifact count, and time. */
    const runTable = (items) => items.length ? table([t('workspace'), t('runs'), t('state'), t('steps'), t('artifacts'), t('updated')],
      items.map((item) => [item.workspace, button(displayRef(item.label), () => openRun(item.id), {title: item.label}), status(item.state, t), item.steps, item.artifact_total ?? '—', item.updated_at])) : empty(t('noRuns'));
    const conversationPlan = !route.run && summary.value?.plan_source ? summary.value.plan : null;
    const plan = conversationPlan || run.value?.plan || (!selectedRunId ? summary.value?.plan : null);
    const collectionPlan = summary.value?.plan?.assessment?.scenes ? summary.value.plan : plan;
    /** Read displayable question type names from the current plan's question type contract. */
    const templateName=(id)=>plan?.template_contracts?.find(row=>row.id===id)?.title || 'Question Type';
    const versionOptions = [['', t('chooseDataset')], ...datasets.map((row,index) =>
      [row.id,'Dataset'+(index+1)+' · '+(row.report?.accepted ?? '—')+'Question ·'+(row.updated_at || '').slice(0,10)])];
    /** Generate list search, page size, and pagination controls, displaying the total match count. */
    const listControls = (listing, query, label, onQuery, onPage, pageSize, onPageSize) => h('div', {className: 'bfw-list-controls'},
      h('div', {className: 'bfw-toolbar'},
        h('input', {className: 'bfw-input', type: 'search', 'aria-label': label, placeholder: label, value: query, /** Pass the current value of the list search box to the corresponding filter operation. */ onChange: (e) => onQuery(e.target.value)}),
        select(t('pageSize'), String(pageSize), (value) => onPageSize(Number(value)), [12, 24, 48].map((value) => [String(value), String(value)])),
        h('span', {className: 'bfw-muted'}, t('matches') + ': ' + listing.total)),
      h('div', {className: 'bfw-pagination'},
        button(t('previous'), () => onPage(listing.page - 1), {disabled: listing.page <= 1}),
        h('span', null, t('page') + ' ' + listing.page + ' / ' + listing.pages),
        button(t('nextPage'), () => onPage(listing.page + 1), {disabled: listing.page >= listing.pages})));
    const data = dataset.value;
    const runHistory = h('details', {'data-run-history': true}, h('summary', null, t('runHistory')),
      h('small', {className: 'bfw-hint'}, t('scope')),
      h('div', {className: 'bfw-counts'}, h('span', null, t('runCount') + ': ' + (summary.value ? rows.length : '—')),
        h('span', null, t('datasetCount') + ': ' + (summary.value ? datasets.length : '—'))),
      listControls(runListing, route.runFilter, t('runFilter'),
        /** Generate list search, page size, and pagination controls, displaying the total match count. */
        (value) => update({runFilter: value, runListPage: 1}), /** Generate list search, page size, and pagination controls, displaying the total match count. */ (page) => update({runListPage: page}),
        route.runListSize, /** Generate list search, page size, and pagination controls, displaying the total match count. */ (size) => update({runListSize: size, runListPage: 1})),
      summary.loading ? empty(t('loading')) : summary.error && !summary.value ? readFailure() :
        runListing.total ? runTable(runListing.items) : empty(rows.length ? t('noMatchingRuns') : t('noRuns')));
    const datasetDirectory = h('details', {'data-dataset-directory': true, open: !route.dataset},
      h('summary', null, t('directory')), h('small', {className: 'bfw-hint'}, t('datasetNote')),
      summary.loading ? empty(t('loading')) : summary.error && !summary.value ? readFailure() : datasets.length ? h(React.Fragment, null,
        listControls(versionListing, route.versionFilter, t('versionFilter'),
          /** Generate list search, page size, and pagination controls, displaying the total match count. */
          (value) => update({versionFilter: value, versionListPage: 1}), /** Generate list search, page size, and pagination controls, displaying the total match count. */ (page) => update({versionListPage: page}),
          route.versionListSize, /** Generate list search, page size, and pagination controls, displaying the total match count. */ (size) => update({versionListSize: size, versionListPage: 1})),
        versionListing.total ? table([t('workspace'), t('version'), t('generationAccepted'), t('state'), t('open')], versionListing.items.map((row) =>
          [row.workspace, h('span', {className: 'bfw-code bfw-version', title: row.version}, displayRef(row.version)), row.report?.accepted ?? '—',
            status(row.state, t), button(t('browse'), () => openDataset(row.id))])) : empty(t('noMatchingVersions'))) : empty(t('noDatasets')));
    const datasetBrowser = h('div', {'data-dataset-browser': true},
      !renderTimeline && h('small', {className: 'bfw-hint'}, t('publicNote')),
      h('form', {className:'bfw-toolbar bfw-question-filters',
        onSubmit:event => {event.preventDefault(); update({q:search, page:1});}},
        select(t('timelineQuestionType'), route.template, id => update({template:id, page:1}),
          [['', t('timelineAllTemplates')], ...(data?.facets.templates || []).map(id => [id, templateName(id)])]),
        select(t('split'), route.split, id => update({split:id, page:1}),
          [['', t('timelineAllSplits')], ...(data?.facets.splits || []).map(id => [id, id])]),
        h('div', {className:'bfw-question-search'},
          h('input', {className:'bfw-input', type:'search', 'aria-label':t('search'), placeholder:t('search'),
            value:search, onChange:event => setSearch(event.target.value)}),
          h('button', {className:'bfw-button', type:'submit'}, t('apply')))),
      h('div', {className:'bfw-question-results'},
        data && h('span', {className:'bfw-muted bfw-question-count'},
          t('timelineQuestionCount', {count:data.total, total:data.all})),
        select(t('pageSize'), String(route.size), size => update({size:Number(size), page:1}),
          [24, 48, 96].map(count => [String(count), t('timelinePerPage', {count})]))),
      dataset.loading ? empty(t('loading')) : dataset.error && !dataset.value ? readFailure() :
        !data?.items.length ? h('div', {className: 'bfw-empty'}, t('noItems'),
          (route.template || route.split || route.q) && button(t('clearFilters'), () => changeDataset(route.dataset))) :
          h('div', {className: 'bfw-items bfw-question-grid','data-question-grid':true}, data.items.map((item) => h('button', {type: 'button', className: 'bfw-item', key: item.row_index,
            'data-sample-row': String(item.row_index),'aria-label':t('timelineQuestionNumber', {number:item.row_index+1}),/** Open the current sample’s problem statement and public observation preview. */ onClick: () => openSample(item)},
            firstImage(item) ? h(PublicObservation, {src: firstImage(item), compact: true, label:'Question '+(item.row_index+1),t}) :
              h('div',{className:'bfw-question-placeholder'},'Text Problem'),
            h('span', {className: 'bfw-muted'},'Question '+(item.row_index+1)), h('p', {className: 'bfw-question-preview'}, item.question_presentation?.stem || questionText(item.question)),
            h('span', {className: 'bfw-muted'}, templateName(item.template_id) + ' · ' + (item.split || ''))))),
      h('div', {className: 'bfw-pagination'},
        button(t('previous'), () => update({page: route.page - 1}), {disabled: route.page <= 1 || dataset.loading}),
        h('span', null, t('page') + ' ' + route.page + ' / ' + Math.max(1, data?.pages || 1)),
        button(t('nextPage'), () => update({page: route.page + 1}), {disabled: !data || route.page >= data.pages || dataset.loading})),
      route.stage==='S4' && currentSample && h(QuestionDialog,{key:currentSample.row_index,item:currentSample,referenceTask:questionSceneTask,references:questionReferences,answer:renderTimeline && !example ? answer : null,retryAnswer:()=>setRevision(value=>value+1),templateTitle:templateName(currentSample.template_id),/** Close current sample or artifact preview and clear corresponding selection state. */ close:()=>setSample(null),t}));
      const planReceipt = summary.value?.plan || plan ? {id: conversationPlan || !selectedRunId
        ? summary.value?.plan_source?.operation_id || 'saved-plan' : selectedRunId,
        state: 'completed', label: t('persistedPlan')} : null;
      const separatePlan = conversationPlan && JSON.stringify(conversationPlan) !== JSON.stringify(run.value?.plan);
      const plannedItems = plan?.selections?.length ? plan.selections.reduce((total, row) => total + row.count, 0) : plan?.inputs?.target_items;
      const filesError = sceneArtifacts.error || run.error;
      const productFiles = stageFiles.filter((row) => (row.url || row.data) && !(separatePlan &&
        (new RegExp(String.raw`^(?:Evaluation Plan|${historic.evaluationPlan})$`, 'u').test(row.title) && row.stage === 'S1' || new RegExp(String.raw`^(?:Evaluation Configuration|${historic.evaluationSettings})$`, 'u').test(row.title) && row.stage === 'S4')));
      /** Compute navigation state based on facts derived from pipelines, scenarios, and backends associated with the current stage. */
      const navigationState = (id) => example?.stages?.[id] || stageState(id, navigationPipeline(id), progressSceneForStage(id, navigationScene(id), sceneJobs), progress.value?.operations,
        planReceipt, navigationScene(id)?.run_id === artifactScene ? sceneArtifacts.value?.items || [] :
          navigationPipeline(id)?.id === selectedRunId ? allStageFiles : [],
        id === 'S2' && (collectionPlan?.assessment?.scenes || collectionPlan?.inputs?.target_scene_count || progress.value?.current_collection)
          ? sceneCollectionProgress(collectionPlan, sceneJobs, progress.value?.current_collection, navigationPipeline(id)) : null, progress.value?.generation);
      const progressStates = Object.fromEntries(STAGES.map((row) => [row.id, navigationState(row.id)]));
      const progressRunning = conversationRunning || (progress.value?.parallel_tasks || []).some((row) => lifecycle(row.state) === 'running') ||
        currentGeneration(progress.value?.generation)?.state === 'running';
      const liveProgressStage = executionStage(stage, progressStates, conversationRunning, progress.value?.parallel_tasks || [], progress.value?.generation);
      const liveProgressPipeline = liveProgressStage.id === 'execution' ? null : navigationPipeline(liveProgressStage.id);
      const liveProgressScene = liveProgressStage.id === 'execution' ? null : navigationScene(liveProgressStage.id);
      const publishedSteps = new Set((run.value?.steps || []).filter(step => step.state === 'completed' &&
        run.value?.plan?.steps?.some(spec => spec.id === step.id && spec.uses?.split('.').at(-1) === 'package')).map(step => step.id));
      const finalReport = productFiles.find(row => row.file === 'release/collection_report.json') ||
        productFiles.find(row => publishedSteps.has(row.step_id)) ||
        (!renderTimeline && productFiles.find(row => !row.file && row.stage === 'S5' && row.step_id));
      /** Check if the scene's readable name matches the design registered in the current plan. */
      const designMatch=row=>plan?.assessment?.scenes?.designs?.some(design=>sceneName(row.name).startsWith(design.name));
      const planScenes=[...(plan?.assessment?.scenes?.allow_new_scenes ? (sceneLibrary.value?.items || [])
        .filter(row=>row.origin_session===sessionId && row.available && designMatch(row)).map(row=>({...row,planCurrent:true})) : []),
        ...(planSceneLibrary.value?.items || []).filter(row=>plan?.assessment?.scenes?.selected_scenes?.some(selected=>(selected.task_id || selected.id)===row.id && selected.revision===row.revision))]
        .sort((a,b)=>Number(b.planCurrent || false)-Number(a.planCurrent || false) || Number(designMatch(b))-Number(designMatch(a)));
      const uniqueScenes=planScenes.filter((row,index)=>planScenes.findIndex(other=>sceneName(other.name).split(' · ')[0]===sceneName(row.name).split(' · ')[0])===index);
      const captureMedia = productFiles.filter(row => row.image_url || row.purpose === 'trajectory' || ['image','video'].includes(row.kind));
      const captureReceipts = productFiles.filter(row => !captureMedia.includes(row));
      const captureSceneName = observedScene?.tasks?.find(task => task.name)?.name ||
        sceneArtifacts.value?.plan?.scenes?.find(brief => brief.name)?.name;
      const stageReview = reviewRecord.value?.stage === stage.id ? reviewRecord.value : null;
      const deliveryFailures = (navigationPipeline('S5')?.steps || [])
        .filter(row => row.stage === 'S5' && row.error && ['failed','blocked','needs_evidence','needs_input'].includes(row.state))
        .map(row => ({label:row.title || row.uses || row.id, error:row.error}));
      let product;
      if (stage.id === 'S1') product = h(React.Fragment, null,
        h(PlanProduct, {plan, source: conversationPlan || !selectedRunId ? summary.value?.plan_source : run.value?.plan_source,
          artifacts: renderTimeline ? [] : productFiles, preview: setPreview, request: example ? undefined : prepare,
          save: example ? undefined : savePlan, applyEdit: example ? undefined : applyPlanEdit,
          scenes:uniqueScenes, compact: Boolean(renderTimeline),t}),
        !renderTimeline && h(TemplateCatalog, {catalog, catalogQuery, setCatalogQuery, catalogPage, setCatalogPage,
            capability, setCapability, retry: () => setRevision((value) => value + 1), t}), !renderTimeline && runHistory);
      else if ((!renderTimeline && !route.production) && !example && stage.id === 'S2' && (sceneLibraryView.value || sceneLibraryView.error || sceneLibraryView.loading)) product = h(SceneLibrary, {record: sceneLibraryView,
        selection: currentSceneSelection, saving: sceneSaving, submitting: sending, error: sceneError, choose: chooseScenes,
        query: sceneQuery, /** Update the scene search term and return the first page of the scene list. */ search: (query) => {setSceneQuery(query); setScenePage(1);}, origin: sceneOrigin,
        /** Update scene source filters and reset pagination. */
        filter: (origin) => {setSceneOrigin(origin); setScenePage(1);}, page: setScenePage,
        /** Trigger the current workbench query to reload the latest snapshot. */
        refresh: () => setRevision((value) => value + 1), preview: setPreview, t});
      else if (renderTimeline && stage.id === 'S3' && (captureMedia.length || captureReceipts.length)) {
        const collectionReceipt = captureReceipts.find(row => row.file === 'result.json' && row.step_id) ||
          captureReceipts.find(row => new RegExp(String.raw`^(?:collection acceptance receipt|${historic.collectionReceipt})$`, 'iu').test(row.title));
        product = h('div', {className:'bfw-capture-overview'},
          h('div', {className:'bfw-capture-heading'},
            captureSceneName && h('strong', null, sceneName(captureSceneName)),
            captureMedia.some(row=>row.purpose !== 'trajectory') && h('span', {className:'bfw-muted'},
              t('timelineCaptureCount', {count:captureMedia.filter(row=>row.purpose !== 'trajectory').length})),
            collectionReceipt && button(t('timelineCollectionReceipt'), () => setPreview(collectionReceipt))),
          captureMedia.length ? h(CaptureGallery, {items:captureMedia.map(row=>({...row,
              scene_name:row.scene_name || (captureSceneName && sceneName(captureSceneName))})), preview:setPreview, t}) :
            empty(t('timelineNoCaptureMedia')));
      }
      else if (['S2', 'S3'].includes(stage.id)) product = h(React.Fragment, null,
        !renderTimeline && stage.id === 'S3' && h('small', {className: 'bfw-hint'}, t('annotationNote')),
        filesError && h('p', {className: 'bfw-error', role: 'alert'}, t('artifactReadFailed') + ' ' + filesError),
        (sceneArtifacts.loading || run.loading) && !productFiles.length && empty(t('loading')),
        (productFiles.length > 0 || !(sceneArtifacts.loading || run.loading || filesError || focusedTask?.status === 'blocked')) &&
          h(stage.id === 'S2' ? SceneGallery : ArtifactGallery, {items: productFiles.map(row =>
            row.scene_name ? row : {...row, scene_name: sceneArtifacts.value?.plan?.scenes?.find(brief => brief.task_id === row.task_id)?.name}),
          preview: setPreview, compact: Boolean(renderTimeline),
            label: observedScene?.tasks?.find(task => task.name)?.name, t}));
      else if (stage.id === 'S4' && renderTimeline) product = h('div', {className:'bfw-timeline-questions'},
        h('div', {className:'bfw-question-source'},
          datasets.length > 1 && select(t('datasetLabel'), route.dataset, changeDataset, versionOptions),
          selectedDataset?.report?.accepted != null && h('strong', null, t('timelineDatasetSize', {count:selectedDataset.report.accepted})),
          selectedDataset?.report?.per_template && h('span', null,
            t('timelineDatasetTemplates', {count:Object.keys(selectedDataset.report.per_template).length})),
          selectedDataset?.report?.split && h('span', null, selectedDataset.report.split)),
        route.dataset ? datasetBrowser : empty(t(summary.loading ? 'loading' : 'datasetNotSelected')));
      else if (stage.id === 'S4') product = h('div', {className: 'bfw-evaluation-grid'},
        h('section', {className: 'bfw-evaluation-config'}, h('h3', null, t('evaluationConfig')),
          select(t('datasetLabel'), route.dataset, changeDataset, versionOptions),
          h('dl', {className: 'bfw-definition'},
            h('div', null, h('dt', null, t('version')), h('dd', null, selectedDataset ? 'Dataset'+(datasets.indexOf(selectedDataset)+1) : '—')),
            h('div', null, h('dt', null, t('targetItems')), h('dd', null, dataset.value?.report?.requested ?? plannedItems ?? '—')),
            h('div', null, h('dt', null, t('sourceType')), h('dd', null,dataset.value?.report?.source ? 'Capability map template' : '—'))),
          plan?.selections?.length > 0 && h('details',null,h('summary',null,'Question type and quantity allocation ·'+plan.selections.length+'Item'),
            table([t('selectedTemplates'), t('selectionTotal')],plan.selections.map((row) => [row.template_ids.map(templateName).join(', '), row.count]))),
          productFiles.length > 0 && h(ArtifactGallery, {items: productFiles, selected: [], preview: setPreview, t}),
          datasetDirectory),
        h('section', {className: 'bfw-evaluation-questions'}, h('h3', null, t('questionTable')),
          route.dataset ? datasetBrowser : h('div', {className: 'bfw-empty bfw-empty-state', 'data-dataset-unselected': true},
            h('strong', null, t('datasetNotSelected')), h('span', null, t('chooseDatasetHint')))));
      else product = h(React.Fragment, null,
        (!renderTimeline || datasets.length > 1) && select(t('datasetLabel'), route.dataset, changeDataset, versionOptions),
        productResource.status === 'failed' && !productResource.value && h('p', {className: 'bfw-error', role: 'alert'},
          t('artifactReadFailed') + ' ' + (productResource.failure?.message || '')),
        !renderTimeline && unavailableProductCount > 0 && h('p', {className: 'bfw-muted bfw-unavailable-products', role: 'status'}, t('unavailableProducts', {count: unavailableProductCount})),
        dataset.error && h('p', {className: 'bfw-error'}, dataset.error),
        !renderTimeline && !finalReport && (dataset.value?.report || selectedDataset?.report) &&
          h(Quality, {report: dataset.value?.report || selectedDataset?.report,templateName,t}),
        !finalReport && (sceneArtifacts.loading || run.loading) ? empty(t('loading')) :
          !finalReport && filesError ? h('p', {className: 'bfw-error'}, t('artifactReadFailed') + ' ' + filesError) :
            h(ReportProduct, {item: finalReport, observedAt: sourceScene ? sceneArtifacts.updatedAt : run.updatedAt,
              compact:Boolean(renderTimeline), files:[...productFiles, ...unassignedProductItems],
              review:stageReview, failedSteps:deliveryFailures, preview:setPreview, t}),
        !renderTimeline && (productFiles.length > 0 || unassignedProductItems.length > 0) && h('details', null,
          h('summary', null, t('artifactFiles')),
          h(ArtifactGallery, {items: [...productFiles, ...unassignedProductItems], selected: [], preview: setPreview, t})));
      if (!example && stage.id === 'S2' && sceneArtifacts.value?.scene === artifactScene && observedScene &&
          (activePreview || route.production || route.run)) {
        const currentRevision = (row) => observedScene.tasks.some((task) => task.id === row.task_id && task.revision === row.revision);
        const layouts = (sceneArtifacts.value.layouts || []).filter(currentRevision);
        const media = route.production ? [] : (sceneArtifacts.value.items || []).filter((row) => currentRevision(row) && ['image', 'video'].includes(row.kind));
        const showingLibrary = !renderTimeline && (sceneLibraryView.value || sceneLibraryView.error || sceneLibraryView.loading);
        const layoutProducts = layouts.map(layout => h(components.SceneLayout, {key: layout.task_id, layout, t}));
        if (layouts.length || (showingLibrary && media.length)) product = h(React.Fragment, null,
          renderTimeline && product,
          renderTimeline && layouts.length ? h('details', null,
            h('summary', null, t('timelineLayout')), layoutProducts) : layoutProducts,
          showingLibrary && media.length > 0 && h(SceneGallery, {items: media, preview: setPreview, t}),
          !renderTimeline && product);
      }
    const productBody = h('section', {className:'bfw-product','data-stage-product':stage.id,
      'aria-label':t('keyProduct') + ' · ' + t(stage.key)}, product);
    const body = h(React.Fragment, null, productBody,
        focusedTask && route.production && observedScene && h('details', {className: 'bfw-receipt'},
          h('summary', null, t('timelineReceipt')), h('dl', {className: 'bfw-definition'},
            h('dt', null, t('timelineJobs')), h('dd', null, observedScene.run_id),
            h('dt', null, t('state')), h('dd', null, observedScene.state),
            ...(observedScene.tasks || []).flatMap(job => [
              h('dt', {key: job.id + '-name'}, job.name || job.id),
              h('dd', {key: job.id + '-state'}, [job.phase, job.state, job.revision != null && 'r' + job.revision].filter(Boolean).join(' · ')),
            ]))),
        focusedTask && route.production && stage.id === 'S2' && productFiles.length > 0 &&
          h('details', null, h('summary', null, t('artifactFiles') + ' · ' + productFiles.length),
            h(ArtifactGallery, {items: productFiles, preview: setPreview, selected: [], t})),
        !sourceScene && run.value && h('details', {'data-run-details': true}, h('summary', null, t('runDetails')),
          h(RunDetails, {record: run.value, t})),
        !renderTimeline && !focusedTask && h('div', {className: 'bfw-stage-footer'},
          button(t('requestChange'), prepare, {className: 'bfw-button bfw-action', 'data-request-stage': stage.id}), button(t('previousStep'), () => update({stage: STAGES[STAGES.indexOf(stage) - 1].id}), {disabled: stage.id === 'S1'}),
          button(t('nextStep'), () => update({stage: STAGES[STAGES.indexOf(stage) + 1].id}), {disabled: stage.id === 'S5'})));
    const reviewPanel = h(StageReviewPanel,{value:reviewRecord.value,t,/** Enter the append-requirement editing flow in the native input box. */ change:() => prepare(''),/** Handle review pause or resume operations; stop execution if necessary, or submit production instructions for resume actions not taken over by the host. */ act:async (action) => {
        try {
          const result=await reviewAction(action);
          if (action === 'pause' && conversationRunning) await stopExecution();
          if (action === 'continue' && result.can_continue && !result.continuation_managed && !conversationRunning) {
            await submitWithScenes({text:'User has clicked ’Continue Immediately’. Read the stage status from benchforge_stage_review, and reuse the current plan and artifacts to continue production.',inserted:false,reviewContinued:true},setDemandError);
          }
        }
        catch(error) {setNotice(error.message);}
      }});
    if (renderTimeline) {
      const stageState = progressStates[stage.id];
      const taskNote = focusedTask?.note || focusedTask?.description;
      const blocked = focusedTask ? focusedTask.status === 'blocked' : ['failed','blocked','needs_evidence','needs_input'].includes(stageState);
      const stageSteps = (navigationPipeline(stage.id)?.steps || []).filter(row => row.stage === stage.id);
      const step = stageSteps.find(row => row.error);
      const issue = taskNote || step?.error || (reviewRecord.value?.stage === stage.id ? reviewRecord.value?.check_failure?.error : null);
      const missingBinding = (issue?.match(new RegExp(String.raw`missing_binding\s+([^\s(${historic.openParen})]+)`, 'i')) || [])[1];
      const awaitingSceneAcceptance = stage.id === 'S2' && (
        (taskNote && new RegExp(String.raw`\bneeds_evidence\b.*(?:scene|${historic.scene})`, 'i').test(taskNote)) ||
        (!issue && stageSteps.some(row => row.uses === 'scene.acceptance' && row.state === 'needs_evidence'))
      );
      const reviewStage = ['waiting_user','paused','needs_input','check_failed'].includes(reviewRecord.value?.state)
        ? reviewRecord.value.stage : null;
      const title = focusedTask?.title.replace(new RegExp(String.raw`^S[1-5][\s·${historic.colon}:]+`, 'i'), '') ||
        t(stage.id === 'S5' ? 'timelineDelivery' : stage.key + 'Nav');
      const showRawIssue = awaitingSceneAcceptance || missingBinding;
      const receiptRows = [...new Set([taskNote, focusedTask?.description, focusedTask?.details, showRawIssue && issue])]
        .filter(text => text && (!blocked || showRawIssue || text !== issue));
      const files = stage.id === 'S5' ? [...productFiles, ...unassignedProductItems] :
        stage.id === 'S3' ? captureReceipts : productFiles;
      const diagnostics = Boolean(receiptRows.length || files.length || run.value || observedScene || rows.length > 1) && h('details',
        {className:'bfw-timeline-diagnostics', key: stage.id + ':' + (focusedTask?.id || '') + ':' + (route.production || '') + ':' + (route.run || '')},
        h('summary', null, t('timelineDiagnostics')),
        receiptRows.map(text => h('p', {key:text,className:'bfw-timeline-note'}, text)),
        observedScene && ['S2','S3'].includes(stage.id) && h('dl', {className:'bfw-definition bfw-receipt'},
          h('div', null, h('dt',null,t('timelineJobs')), h('dd',null,observedScene.run_id)),
          (observedScene.tasks || []).map(job => h('div',{key:job.id},
            h('dt',null,job.name || job.id), h('dd',null,[job.state,job.revision != null && 'r'+job.revision].filter(Boolean).join(' · '))))),
        files.length > 0 && h('section', {className:'bfw-diagnostic-files'},
          h('h3', null, t('timelineFiles')),
          h(ArtifactGallery, {items:files,preview:setPreview,compact:true,t})),
        run.value && h('details', {'data-raw-run': true},
          h('summary', null, t('timelineRawRun')), h(RunDetails, {record:run.value,t})),
        stage.id === 'S1' && rows.length > 1 && runHistory);
      const blocker = blocked && h('section', {className:'bfw-timeline-blocker', 'data-timeline-blocker':true},
        h('strong', null, t(missingBinding ? 'timelineMissingBinding' : awaitingSceneAcceptance ? 'timelineSceneAcceptancePending' : 'timelineBlocked')),
        missingBinding ? h(React.Fragment,null, h('p',null,h('code',null,missingBinding.replace(/^\$assessment\./,''))),
          h('p',null,t('timelineBlockerAction'))) : h('p', null,
          awaitingSceneAcceptance ? t('timelineSceneAcceptanceRequired') : issue || t('timelineBlockerPending')),
        missingBinding && stage.id !== 'S1' && h('button', {type:'button', className:'bfw-button',
          onClick: () => update({stage:'S1', timelineTask:'@S1', timelineDetail:true, production:'', run:''})}, t('timelineOpenPlan')));
      const detail = h('div', {className:'bfw-root bfw-timeline-detail', 'data-benchforge-workbench':'true'},
        h('style', null, styles), h('style', null, workbenchPolish),
        h('div', {className:'bfw-shell'},
          h('header', {className:'bfw-timeline-detail-header'},
            h('h2', null, title),
            h('button', {type:'button', className:'bfw-button bfw-timeline-refresh',
              onClick: () => setRevision(value => value + 1)}, t('refresh'))),
          blocker,
          reviewStage === stage.id && reviewPanel,
          demandError && h('p', {className:'bfw-error', role:'alert'}, demandError),
          notice && h('div', {className:'bfw-notice', role:'status'}, notice),
          summary.error && !summary.value && h('div', {className:'bfw-error',role:'alert'}, t('readFailed'), ' ',
            button(t('retry'), () => setRevision(value => value + 1))),
          productBody,
          diagnostics,
          preview && h(PreviewDialog, {key:preview.url || preview.title,item:preview,close:() => setPreview(null),t})));
      return h('div', {ref: panelRef, className:'bfw-timeline-host'},
        renderTimeline({detail, states:progressStates, sceneJobs, selectedScene:artifactScene || route.production, acceptedSceneIds, artifactRunId, running:progressRunning, reviewStage}));
    }
    return h('div', {ref: panelRef, className: 'bfw-root', 'data-benchforge-workbench': 'true', 'data-benchforge-panel': 'true', 'data-focused-task': focusedTask ? true : undefined}, h('style', null, styles), h('style', null, workbenchPolish), h('div', {className: 'bfw-shell'},
      h('header', {className: 'bfw-header'}, focusedTask ? h('div', {className: 'bfw-timeline-evidence-title'},
        h('small', null, stage.id + ' · ' + t(stage.key + 'Nav')), h('strong', null, focusedTask)) : !embedded && h('div', null,
        h('div', {className: 'bfw-kicker'}, 'BenchForge'), h('h1', {className: 'bfw-title'}, t('panel'))), button(t('refresh'), () => setRevision((value) => value + 1), {disabled: summary.loading})),
      !focusedTask && h('nav', {className: 'bfw-flow', 'aria-label': t('navigation')}, STAGES.map((step) => h('button', {
        className: 'bfw-stage', type: 'button', key: step.id, 'data-stage': step.id,
        'aria-current': stage.id === step.id ? 'step' : undefined,
        /** Switch to the user-selected production stage and clear previous operation prompts. */
        onClick: () => {update({stage: step.id}); setNotice('');}},
        h('span', {className: 'bfw-stage-index', 'aria-hidden': true}, step.id.slice(1).padStart(2, '0')),
        h('span', {className: 'bfw-stage-copy'}, h('strong', {title: t(step.key)}, t(step.key + 'Nav')),
        h('span', {className: 'bfw-stage-state', 'data-stage-state': navigationState(step.id)},
          t(navigationState(step.id) === 'completed' ? 'stageDone' : navigationState(step.id))))))),
      !focusedTask && (example ? h('div',{className:'bfw-hint','data-example-summary':true},h('strong',null,example.title),h('p',null,example.description)) : h(StageProgress, {stage: liveProgressStage, pipeline: liveProgressPipeline, scene: liveProgressScene, record: progress,
        activity:productionActivity, planReceipt, collectionPlan, artifacts: allStageFiles, conversationRunning,
        completedStages: Object.values(progressStates).filter((state) => state === 'completed').length, t})),
      !focusedTask && reviewPanel,
      demandError && h('p', {className: 'bfw-error', role: 'alert'}, demandError),
      notice && h('div', {className: 'bfw-notice', role: 'status'}, notice),
      [summary.error, run.error, dataset.error].filter(Boolean).map((error, i) => h('div', {className: 'bfw-error', role: 'alert', key: i}, error)),
      h('section', {id: 'bfw-content-' + sessionId, 'aria-label': t(stage.key)}, route.production && !sourceScene && !sceneArtifacts.loading && !sceneArtifacts.value?.items?.length && !sceneArtifacts.error && ['S2', 'S3'].includes(stage.id) ? empty(t('timelineMissingScene') + ' · ' + route.production) : body),
      preview && h(PreviewDialog, {key: preview.url || preview.title, item: preview, /** Close current sample or artifact preview and clear corresponding selection state. */ close: () => setPreview(null), t})));
  }
  return {Workbench, SceneLibraryPanel};
}
