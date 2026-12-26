import {historic} from '../../../dsh/production/legacy_input.mjs';

/** Create components for plans, stage reviews, reports, and delivery quantity receipts. */
export function createProductComponents({React, helpers, components}) {
  const h = React.createElement;
  const {status, button, DownloadLink, card, empty, json, sceneName, questionText, planValue, planMarkdown,
  planMarkdownView, planEditInstruction, table, select, initialState, initialDemand, sceneConstraint,
  productionRequest, displayRef, filteredPage, useRecord, usePanelVisible, lifecycle,
  productionProductsRevision, sceneStage, pipelineForStage, sceneForStage, progressSceneForStage,
  registeredCollectionProgress, currentGeneration, sceneCollectionProgress, annotationProducts,
  stageState, recordedStageState,
  STAGES, PLAN_SECTIONS, PLAN_FIELDS, styles, dictionaries} = helpers;
  const {TemplateCatalog, RunDetails, executionStage, reportedProgress, progressAmount, ParallelProgress,
    StageProgress, PublicObservation, QuestionDialog, sceneProjects, SceneGallery, SceneVideo,
    DiffusionReference, SceneLibrary, PreviewDialog, ArtifactGallery} = components;
  /** Display stage review status and wait countdown, providing currently allowed user actions. */
  function StageReviewPanel({value, act, change, t}) {
    const [tick,setTick] = React.useState(Date.now());
    React.useEffect(() => {const timer=setInterval(() => setTick(Date.now()),1000); return () => clearInterval(timer);},[]);
    const received = React.useRef({value:null,at:0});
    if (received.current.value !== value) received.current={value,at:Date.now()};
    if (!value?.review_id) return null;
    const timed = !value.continuation_mode || value.continuation_mode === 'timed';
    const waiting = value.state === 'waiting_user';
    const remaining = Math.max(0,Math.ceil(value.deadline-value.server_time-Math.max(0,tick-received.current.at)/1000));
    const label = {waiting_user:value.check_pending || timed && !remaining ? 'reviewChecking' : 'reviewWaiting',
      paused:'reviewPaused',needs_input:'reviewInstruction',check_failed:'reviewCheckFailed'}[value.state] || 'reviewFinished';
    return h('section',{className:'bfw-review','data-stage-review':value.stage,'data-review-state':value.state,'aria-live':'polite'},
      h('strong',null,t(STAGES.find(stage => stage.id === value.stage)?.key+'Nav')+' · '+t(label)), ' ', waiting && timed && !value.check_pending && remaining > 0 && h('strong',{'data-review-countdown':true},
        Math.floor(remaining/60)+':'+String(remaining%60).padStart(2,'0')),
      value.policy_version === 1 && h('span',{'data-review-round':value.round_number,className:'bfw-muted'},
        ' · '+t('reviewChecks')+' '+value.checks_completed+'/'+value.rounds_required+(timed ? ' · '+t('reviewWaits')+' '+value.waits_completed+'/'+value.rounds_required : '')),
      waiting && timed && h('span',{className:'bfw-muted'},' · '+t('reviewNote')),
      ['waiting_user','paused','needs_input','check_failed'].includes(value.state) && h('div',{className:'bfw-review-actions'},
        ['waiting_user','paused'].includes(value.state) && button(t('reviewContinue'),() => act('continue'),{'data-review-continue':true}),
        value.state === 'check_failed' && button(t('reviewRetry'),() => act('retry'),{'data-review-retry':true}),
        waiting && value.continuation_mode !== 'manual' && button(t('reviewPause'),() => act('pause'),{'data-review-pause':true}),
        button(t('reviewChange'),change,{'data-review-instruction':true})),
      value.check_failure?.error && h('p',{className:'bfw-error',role:'status'},value.check_failure.error),
      value.instruction && h('p',null,value.instruction));
  }
  function PlanReader({plan, sections, labels, t}) {
    const [active, setActive] = React.useState('summary');
    const [selected, selectEntry] = React.useState(0);
    const chapters = [['summary', t('timelineOverview')], ...sections];
    const chapter = chapters.find(([key]) => key === active) || chapters[0];
    const value = plan.assessment?.[chapter[0]];
    const entries = Array.isArray(value) && value.length > 1 &&
      value.every(row => row && typeof row === 'object') ? value : null;
    const changeChapter = (key) => {setActive(key); selectEntry(0);};
    return h('div', {className:'bfw-plan-reader-layout', 'data-inline-plan':true},
      plan.assessment && h('nav', {'aria-label':t('timelineChapters')},
        h('div',{className:'bfw-plan-chapter-buttons'}, chapters.map(([key, title]) =>
          h('button', {key, type:'button', 'aria-current':chapter[0] === key ? 'true' : undefined,
            onClick:()=>changeChapter(key)}, title))),
        h('label',{className:'bfw-plan-chapter-picker'},t('timelineChapters'),
          h('select',{className:'bfw-select',value:chapter[0],onChange:event=>changeChapter(event.currentTarget.value)},
            chapters.map(([key,title])=>h('option',{key,value:key},title))))),
      h('section', {className:'bfw-plan-reader-body','aria-label':chapter[1],key:chapter[0]},
        plan.assessment ? h(React.Fragment, null,
          h('h4',null,chapter[1]),
          entries && h('select', {className:'bfw-select','aria-label':t('timelineEntryChoice'),value:selected < entries.length ? selected : 0,
            onChange:event=>selectEntry(Number(event.currentTarget.value))},
            entries.map((row,index)=>h('option',{key:index,value:index},
              row.name || labels[row.template_id] || row.capability || row.id || String(index + 1)))),
          chapter[0] === 'summary' && typeof value === 'string' ?
            h('div',{className:'bfw-plan-overview-prose'},value.split(new RegExp(String.raw`(?<=${historic.period})\s*|(?<=[.!?])\s+(?=[A-Z])|\n+`)).filter(Boolean)
              .map((paragraph,index)=>h('p',{key:index},paragraph))) :
            planValue(entries ? entries[selected] ?? entries[0] : value,null,[chapter[0]],labels)) :
          planMarkdownView(planMarkdown(plan))));
  }

  /** Display saved plans, manage Markdown editing and saving, and handle the state of applying new versions to production sessions. */
  function PlanProduct({plan, source, artifacts, preview, request, save, applyEdit, scenes = [],template, compact, t}) {
    const [draft,setDraft]=React.useState(null);
    const [busy,setBusy]=React.useState(false);
    const [error,setError]=React.useState('');
    const [pending,setPending]=React.useState(null);
    const draftRef=React.useRef(null);
    const lock=React.useRef(false);
    /** Create an editing draft from the current plan, saving the original body and base version for conflict verification. */
    const begin=()=>{const markdown=planMarkdown(plan),value={markdown,base_markdown:markdown,split:plan.inputs?.split || 'train',base:source?.plan_path};
      draftRef.current=value;setDraft(value);setError('');};
    /** Request application of the saved new plan; retain the pending version for user retry upon failure. */
    const apply=async(path)=>{let message='',ok=false;
      try{ok=await applyEdit(path,(value)=>{message=value;});}catch(error){message=error.message;}
      if(!ok) setError('Plan saved; production changes not yet submitted.'+(message || 'Please click \u2019Apply Saved Changes\u2019 to retry.'));
      else {setPending(null);setError('');}return ok;};
    /** Prevent duplicate saves via mutex flags; submit plan application requests on demand after successful save. */
    const commit=async()=>{
      if(lock.current)return;lock.current=true;setBusy(true);setError('');
      try {const value=draftRef.current;const result=await save({plan_path:value.base,markdown:value.markdown,base_markdown:value.base_markdown,split:value.split});
        setDraft(null);draftRef.current=null;
        if(result.state!=='unchanged'){setPending(result.plan);if(applyEdit)await apply(result.plan);}
      }catch(error){setError(error.message);}finally{lock.current=false;setBusy(false);}
    };
    if (compact && !plan) return empty(t('timelineRelatedPlan'));
    if (!plan) return h('div', null, empty(t('planPending')), h('details', null, h('summary', null, t('planTemplate')),
      h('small', {className: 'bfw-hint'}, t('planTemplateNote')),
      h('ol', null, (template?.sections || PLAN_SECTIONS.map(([key, title]) => ({key, title}))).map((row) => h('li', {key: row.key}, row.title)))));
    const document = plan.assessment;
    const labels=Object.fromEntries((plan.template_contracts || []).map((row)=>[row.id,row.title || row.task_name]));
    const sections = PLAN_SECTIONS.filter(([key]) => document?.[key]);
    /** Send user instructions with precise locations of the currently saved plan to avoid affecting other versions. */
    const operate = (text) => request('The current operation targets the saved plan displayed on the current page:' +
      (source?.plan_path || source?.operation_id || source?.run_id || plan.objective) + '\nPlease first read the plan and its exact contract, then apply the following requirements:\n' + text);
    const exports = [
      h(DownloadLink, {href:'data:application/json;charset=utf-8,' + encodeURIComponent(JSON.stringify(plan, null, 2)),
        key:'json', name:'assessment-plan.json', label:t('timelineDownloadPlanJson')}),
      h(DownloadLink, {href:'data:text/markdown;charset=utf-8,' + encodeURIComponent(planMarkdown(plan)),
        key:'md', name:'assessment-plan.md', label:t('timelineDownloadPlanMarkdown')}),
    ];
    if (compact && !draft) {
      const templateIds = new Set(plan.selections?.flatMap(row => row.template_ids || []));
      const sceneCount = document?.scenes?.target_scene_count || document?.scenes?.designs?.length ||
        document?.scenes?.selected_scenes?.length || plan.inputs?.target_scene_count;
      const counts = [[t('targetItems'), document?.dataset?.target_items ?? plan.inputs?.target_items],
        [t('sceneCountLabel'), sceneCount], [t('timelineTemplateCount'), templateIds.size || null]].filter(([, value]) => value != null);
      return h('article', {className:'bfw-plan-document bfw-timeline-plan-summary', 'data-assessment-document':document?.schema || 'legacy_summary'},
        (document?.title || plan.title) && h('h3', null, document?.title || plan.title),
        counts.length > 0 && h('dl', {className:'bfw-timeline-plan-metrics'},
          counts.map(([label,value]) => h('div',{key:label}, h('dt',null,label), h('dd',null,value)))),
        h('div', {className:'bfw-toolbar'},
          document && save && button(t('revisePlan'),begin,{'data-plan-revise':true}),
          (pending || (plan.edit_revision && !plan.applies_edit)) && applyEdit &&
            button(t('timelineApplyPlan'),()=>apply(pending || source.plan_path),{'data-plan-apply':true}),
          h('details',{className:'bfw-timeline-export'},h('summary',null,t('timelineExport')), ...exports)),
        error && h('p',{className:'bfw-error',role:'alert'},error),
        h(PlanReader,{key:source?.plan_path || plan.edit_revision,plan,sections,labels,t}));
    }
    return h('article', {key:draft ? 'editing' : 'saved',className: 'bfw-plan-document', 'data-assessment-document': document?.schema || 'legacy_summary'},
      h('div', {className: 'bfw-toolbar'}, !compact && h('span', {className: 'bfw-pill'}, t('persistedPlan')),
        !compact && document && h('span', {className: 'bfw-pill'}, t('completePlan') + ' · ' + sections.length + '/' + PLAN_SECTIONS.length),
        !draft && (document ? save && button(t('revisePlan'),begin,{'data-plan-revise':true}) : request && button(t('completePlanRequest'),()=>operate('Please complete and save the assessment according to the full evaluation plan template, reusing current scenario constraints.'),{'data-plan-revise':true})),
        draft && button(t(busy ? 'savingPlan' : 'savePlan'),commit,{'data-plan-save':true,disabled:busy}),
        draft && button(t('cancelPlanEdit'),()=>{setDraft(null);draftRef.current=null;setError('');},{'data-plan-cancel':true,disabled:busy}),
        !draft && (pending || (plan.edit_revision && !plan.applies_edit)) && applyEdit && button('Apply Saved Changes',()=>apply(pending || source.plan_path),{'data-plan-apply':true}),
        !compact && !draft && !pending && !plan.edit_revision && document && request && button(t('continuePlan'), () => operate('Please continue actual production based on the currently saved complete evaluation plan. Verify the latest scene selection, reuse completed artifacts, complete unfinished stages, and deliver. Do not resubmit running scene tasks.'), {'data-plan-continue': true}),
        compact ? h('details', {className:'bfw-timeline-export'}, h('summary', null, t('timelineExport')), ...exports)
          : exports),
      error && h('p',{className:'bfw-error',role:'alert'},error),
      draft && h('small',{className:'bfw-hint'},t('planEditNote')),
      draft && select('Production Partition',draft.split,(value)=>{draftRef.current={...draftRef.current,split:value};setDraft({...draftRef.current});},['train','dev','test','sealed'].map(value=>[value,value])),
      typeof plan.user_markdown !== 'string' && h('h3', null, document ? planValue(document.title,null,['title'],labels) : (typeof plan.objective === 'string' ? plan.objective : plan.title || t('blueprint'))),
      scenes.length>0 && h('div',{className:'bfw-plan-scenes','data-plan-scene-previews':true},scenes.slice(0,3).map((row)=>h('div',{key:row.id, className:'bfw-scene-pair'},
        h(DiffusionReference,{project:row,preview,t}),h('button',{
        type:'button',className:'bfw-plan-scene',key:row.id,/** Open a preview of the scene referenced in the plan. */ onClick:()=>preview(row.video ? {...row.video,title:row.name,kind:'video'} : {...row.frames[0],title:row.name,kind:'image'})},
        row.frames?.[0]?.url && h('img',{src:row.frames[0].url,alt:sceneName(row.name),loading:'lazy'}),h('span',null,sceneName(row.name)),h('small',null,row.planCurrent ? 'Scenes collected in this session' : 'Collected Reference Scenes'))))),
      draft ? h('textarea', {className:'bfw-input bfw-plan-markdown-editor', 'data-plan-markdown-editor':true,
        'aria-label':t('planMarkdownEditor'), rows:32, spellCheck:false,
        style:{minHeight:'min(70vh, 50rem)',fontFamily:'ui-monospace, SFMono-Regular, Menlo, monospace',fontSize:'.8rem',lineHeight:1.55,whiteSpace:'pre',overflow:'auto'},
        value:draft.markdown,
        /** Synchronously update edit draft references and UI state, preserving the latest Markdown body. */
        onChange:(event)=>{const value={...draftRef.current,markdown:event.target.value};draftRef.current=value;setDraft(value);}}) : typeof plan.user_markdown === 'string' ? planMarkdownView(plan.user_markdown) : document ? h(React.Fragment, null, h('p', {className: 'bfw-plan-summary'}, planValue(document.summary,null,['summary'],labels)),
        h('small', {className: 'bfw-hint'}, t('planDesignNote')),
        h('nav', {className: 'bfw-plan-toc', 'aria-label': t('completePlan')}, sections.map(([key, title], index) =>
          h('a', {key, href: '#bfw-plan-' + key}, String(index + 1).padStart(2, '0') + ' ' + title))),
        sections.map(([key, title], index) => h('section', {key, id: 'bfw-plan-' + key, className: 'bfw-plan-section', 'data-plan-section': key},
          h('h4', null, h('span', {className: 'bfw-muted'}, String(index + 1).padStart(2, '0') + ' '), title), planValue(document[key],null,[key],labels))))
        : h('p', {className: 'bfw-hint'}, t('legacyPlan')),
      !draft && h(document ? 'details' : React.Fragment, document ? {} : null, document && h('summary', null, t('planSteps')),
      plan.inputs && h('dl', {className: 'bfw-definition'}, Object.entries(plan.inputs).map(([key, value]) => h('div', {key},
        h('dt', null, key), h('dd', null, typeof value === 'object' ? JSON.stringify(value) : String(value))))),
      plan.selections?.length > 0 && table([t('selectedTemplates'), t('selectionTotal'), t('reason')],
        plan.selections.map((row) => [row.template_ids.join(', '), row.count, row.reason])),
      plan.steps?.length ? table([t('steps'), t('operator'), t('details')], plan.steps.map((row) =>
        [row.id, row.uses, row.title || row.description || (row.depends_on || []).join(' → ') || '—'])) : null),
      !draft && artifacts.length > 0 && h(ArtifactGallery, {items: artifacts, selected: [], preview, t}),
      !draft && h('details', null, h('summary', null, t('plan')), json(plan)));
  }
  /** Display archival, quality inspection, and evaluation evidence on the delivery first screen. */
  function DeliveryOverview({data, item, files, review, failedSteps, preview, t}) {
    const accepted = data?.accepted ?? data?.total ?? data?.count;
    const target = data?.target_items ?? data?.requested;
    const delivered = data?.delivery_satisfied ?? ({complete:true, partial:false, unsatisfied:false})[data?.delivery_status];
    const archiveTitles = {
      'public_bundle.zip':'timelinePublicPackage', 'authority_bundle.zip':'timelineAuthorityPackage',
      'training_bundle.zip':'timelineTrainingPackage', 'sft_bundle.zip':'timelineTrainingPackage',
    };
    const archives = Object.keys(archiveTitles)
      .map(file => files.find(row => row.file === file && row.url)).filter(Boolean);
    const checks = [];
    if (delivered === false) checks.push(['failed', t('deliverySatisfaction'), t(data.delivery_status === 'partial' ? 'deliveryPartial' : 'deliveryNotSatisfied')]);
    if (data?.shortfall > 0) checks.push(['failed', t('targetItems'), t('timelineItemShortfall', {count: data.shortfall})]);
    for (const row of failedSteps) checks.push(['failed', row.label, row.error]);
    if (review?.check_failure?.error && !checks.some(([, , detail]) => detail === review.check_failure.error)) {
      checks.push(['failed', t('reviewCheckFailed'), review.check_failure.error]);
    }
    const rejected = [...new Set((Array.isArray(data?.rejections) ? data.rejections : []).map(row =>
      typeof row === 'string' ? row : row?.reason || row?.error || row?.code).filter(reason => typeof reason === 'string'))];
    for (const reason of rejected.slice(0, 4)) checks.push(['failed', t('rejections'), reason]);
    if (data?.training_bundle_eligible === false && data.sft_items != null) {
      checks.push(['pending', t('timelineTrainingPackage'), t('timelineTrainingItems', {count: data.sft_items, split: data.sft_split || 'train'})]);
    }
    if (data?.benchmark_approved === true) checks.push(['passed', t('timelineBenchmarkReview'), t('timelineApproved')]);
    if (data?.benchmark_approved === false) {
      checks.push(['pending', t('timelineBenchmarkReview'), t('timelineNoApprovalReceipt')]);
    }
    if (data?.shortfall === 0 && accepted != null && target != null) checks.push(['passed', t('targetItems'), accepted + ' / ' + target]);
    if (data?.per_partition) checks.push(['info', t('split'),
      Object.entries(data.per_partition).map(([name, count]) => name + ' · ' + count).join(' / ') +
      (data.requested_split && !data.per_partition[data.requested_split] ? '  /  ' + t('timelineRequestedPartition', {split:data.requested_split}) : '')]);

    const scoring = files.find(row => row.file === 'official_scorer_report.json') ||
      files.find(row => row.file === 'report.json' && new RegExp(String.raw`${historic.officialScore}|official scor`, 'i').test(row.title || ''));
    const [score, setScore] = React.useState(null);
    React.useEffect(() => {
      if (!scoring?.url) return;
      const controller = new AbortController();
      fetch(scoring.url, {signal:controller.signal})
        .then(response => response.ok ? response.json() : null)
        .then(report => {
          if (!controller.signal.aborted) setScore({url:scoring.url, report});
        })
        .catch(() => {});
      return () => controller.abort();
    }, [scoring?.url]);
    const scoreReport = scoring && score?.url === scoring.url ? score.report : null;
    if (scoreReport?.model_api_calls === 0 && scoreReport.submission?.validated === true) {
      const approvalIndex = checks.findIndex(([, label]) => label === t('timelineBenchmarkReview'));
      const scorerCheck = ['info', t('timelineScorerReceipt'), t('timelineScorerNoCalls', {count: scoreReport.submission.submitted_items ?? '—'})];
      checks.splice(approvalIndex < 0 ? checks.length : approvalIndex + 1, 0, scorerCheck);
    }
    const reportFiles = [
      item?.url && {...item, title:t('timelineQualityReport'), name:'quality_report.json'},
      ...['delivery_report.md', 'delivery_consistency_final.json', 'public_protocol_report.json']
        .flatMap(name => files.filter(row => row.file === name).slice(0, 1))
        .map(row => ({...row, title:t({
          'delivery_report.md':'timelineFullReport', 'delivery_consistency_final.json':'timelineConsistencyReceipt',
          'public_protocol_report.json':'timelinePublicCheck',
        }[row.file])})),
      scoring && {...scoring, title:t('timelineScorerReceipt')},
    ].filter(row => row?.url);
    const archiveSize = bytes => bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + ' MB' :
      bytes >= 1024 ? Math.round(bytes / 1024) + ' KB' : bytes + ' B';
    return h('article', {className:'bfw-timeline-delivery', 'data-formal-delivery':Boolean(item || archives.length)},
      (accepted != null || archives.length > 0) && h('div', {className:'bfw-delivery-strip'},
        accepted != null && h('div', null, h('strong', null, target != null ? accepted + ' / ' + target : accepted), h('small', null, t('timelineAcceptedQuestions'))),
        data?.public_asset_count != null && h('div', null, h('strong', null, data.public_asset_count), h('small', null, t('timelinePublicAssets'))),
        data?.per_template && h('div', null, h('strong', null, Object.keys(data.per_template).length), h('small', null, t('timelineTemplateCount'))),
        (delivered != null || archives.length > 0) && h('span', {className:'bfw-pill ' + (delivered === false ? 'waiting' : 'completed')},
          t(delivered === false ? 'deliveryNotSatisfied' : delivered ? 'deliverySatisfied' : 'timelinePublished'))),
      h('div', {className:'bfw-delivery-grid'},
        h('section', {className:'bfw-stage-card bfw-delivery-packages', 'aria-label':t('timelineDeliveredFiles')},
          h('h3', null, t('timelineDeliveredFiles')),
          archives.length ? h('ul', {className:'bfw-package-links'}, archives.map(row =>
            h('li', {key:row.url}, h(DownloadLink, {
              href:row.url, name:row.name || row.file,
              label:t('timelineDownloadNamed', {name:t(archiveTitles[row.file])}),
              description:row.bytes == null ? 'ZIP' : 'ZIP · ' + archiveSize(row.bytes),
              primary:row.file === 'public_bundle.zip',
            })))) : h('p', {className:'bfw-card-empty'}, t('timelineDeliveryPending'))),
        h('section', {className:'bfw-stage-card bfw-delivery-acceptance', 'aria-label':t('timelineAcceptanceChecks')},
          h('h3', null, t('timelineAcceptanceChecks')),
          checks.length ? h('ul', {className:'bfw-delivery-checks'}, checks.map(([state,label,detail], index) =>
            h('li', {key:label + ':' + index, 'data-check':state},
              h('span', {className:'bfw-check-symbol', 'aria-label':t({
                failed:'failed', pending:'waiting', passed:'completed', info:'details',
              }[state])}, {failed:'×',pending:'!',passed:'✓',info:'·'}[state]),
              h('div', null, h('strong', null, label), h('p', null, detail))))) :
            h('p', {className:'bfw-card-empty'}, t('timelineNoChecks'))),
        reportFiles.length > 0 && h('section', {className:'bfw-stage-card bfw-delivery-receipts'},
          h('h3', null, t('timelineDeliveryReceipts')),
          h('ul', {className:'bfw-delivery-files'}, reportFiles.map(row =>
            h('li', {key:row.url},
              h('button', {type:'button', onClick:() => preview({...row, data:row.data || (row.url === item?.url ? data : null)})}, row.title),
              h(DownloadLink, {href:row.url, name:row.name || row.file,
                label:t('timelineDownloadNamed', {name:row.title})}, t('timelineDownload'))))))),
      data?.scene_previews?.length > 0 && h('div', {className:'bfw-timeline-delivery-previews', 'data-report-scene-previews':true},
        data.scene_previews.map(row => h('figure', {key:row.url}, h('img', {src:row.url,alt:row.title,loading:'lazy'}),
          h('figcaption', null, row.title)))),
      data?.body_markdown && h('details', null, h('summary', null, t('timelineFullReport')), planMarkdownView(data.body_markdown)));
  }

  /** Display report content inline or via link, canceling old requests and clearing old errors when switching reports. */
  function ReportProduct({item, observedAt, compact, files = [], review, failedSteps = [], preview, t}) {
    const [data, setData] = React.useState(item?.data || null);
    const [error, setError] = React.useState('');
    React.useEffect(/** Prefer embedded reports; otherwise fetch via link; cancel old requests upon switching or unloading. */ () => {
      setError('');
      if (!item) {setData(null); return;}
      if (item.data) {setData(item.data); return;}
      const controller = new AbortController();
      setData(null);
      fetch(item.url, {signal: controller.signal}).then(async (response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      }).then((value) => {if (!controller.signal.aborted) setData(value);})
        .catch((reason) => {if (!controller.signal.aborted) setError(reason.message);});
      return () => controller.abort();
    }, [item?.url, observedAt]);
    const readError = error && h('p', {className:'bfw-error', role:'alert'}, t('artifactReadFailed') + ' ' + error);
    if (compact && (item || files.some(row => row.file?.endsWith('.zip')) || failedSteps.length || review?.check_failure)) {
      return h(React.Fragment, null, readError, h(DeliveryOverview, {data, item, files, review, failedSteps, preview, t}));
    }
    if (readError) return readError;
    if (!item) return h('div', {className: 'bfw-empty bfw-empty-state bfw-report-empty', 'data-report-pending': true},
      h('strong', null, t(compact ? 'timelineDeliveryPending' : 'reportPending')));
    if (!data) return empty(t('loading'));
    return h('article', {className: 'bfw-plan-document'}, h('h3', null, item.title),
      h(DeliveryReceipt, {receipt: data, t}),
      data.scene_previews?.length > 0 && h('div', {'data-report-scene-previews': true,
        style: {display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(180px,1fr))', gap: '.75rem'}},
        data.scene_previews.map((row) => h('figure', {key: row.url, style: {margin: 0}},
          h('img', {src: row.url, alt: row.title, loading: 'lazy', style: {width: '100%', aspectRatio: '16 / 9', objectFit: 'cover'}}),
          h('figcaption', {className: 'bfw-muted'}, row.title)))),
      data.body_markdown && h(React.Fragment, null, planMarkdownView(data.body_markdown),
        h('a', {className: 'bfw-button', href: item.step_id && item.url
            ? item.url + (item.url.includes('?') ? '&' : '?') + 'format=markdown'
            : 'data:text/markdown;charset=utf-8,' + encodeURIComponent(data.body_markdown),
          download: 'delivery_report.md'}, t('exportPlanText'))),
      !data.body_markdown && h('dl', {className: 'bfw-definition'}, Object.entries(data).filter(([key, value]) =>
        ['requested','accepted','shortfall','split','scene_groups','total','count','success_rate','model_api_calls','benchmark_approved','state','status'].includes(key) &&
        (value === null || typeof value !== 'object')).map(([key, value]) =>
        h('div', {key}, h('dt', null, key==='benchmark_approved' ? t('approval') :
          ({total:'Total count',count:'Quantity',success_rate:'Success Rate',model_api_calls:'Model invocation count',status:'State'})[key] || t(key)),
          h('dd', null, typeof value === 'boolean' ? t(value ? 'yes' : 'no') : ['state','status'].includes(key) ? t(value) : String(value ?? '—'))))),
      !data.body_markdown && data.per_partition && table(['Data Usage','Problem count'], Object.entries(data.per_partition).map(([split,count])=>
        [({train:'Training',dev:'Development Validation',test:'Testing',sealed:'Archived'})[split] || split,count])),
      h('details', null, h('summary', null,'Data Details'), json(data)));
  }
  /** Display quality reports, delivery satisfaction, and statistical evidence categorized by question type. */
  function Quality({report, t, templateName=(id)=>id}) {
    if (!report) return empty(t('noReport'));
    return h(React.Fragment, null,
      h(DeliveryReceipt, {receipt: report, t}),
      h('small', {className: 'bfw-hint'}, t('reportNote')),
      h('div', {className: 'bfw-stats'}, ['requested', 'accepted', 'shortfall', 'scene_groups'].map((key) =>
        h('div', {className: 'bfw-stat', key}, t(key), h('strong', null, report[key] ?? '—')))),
      report.per_partition && table(['Data Usage','Problem count'], Object.entries(report.per_partition).map(([split,count])=>
        [({train:'Training',dev:'Development Validation',test:'Testing',sealed:'Archived'})[split] || split,count])),
      h('p', null, t('approval') + ': ', report.benchmark_approved === undefined ? '—' : t(report.benchmark_approved ? 'yes' : 'no')),
      card(t('coverage'), table([t('template'), t('accepted')], Object.entries(report.per_template || {}).map(([id,count])=>[templateName(id),count]))),
      card(t('rejections'), report.rejections?.length ? json(report.rejections) : empty(t('noRejections'))));
  }

  /** Display targets, actuals, and gaps based on quantity contracts and backend receipts; hide if quantity info is missing. */
  function DeliveryReceipt({receipt, t}) {
    if (!receipt || !['exact', 'minimum', 'best_effort'].includes(receipt.quantity_contract) &&
        receipt.target_items == null && receipt.target_reached == null && receipt.delivery_satisfied == null && !receipt.delivery_status) return null;
    const contract = ['exact', 'minimum', 'best_effort'].includes(receipt.quantity_contract)
      ? t({exact: 'exactQuantity', minimum: 'minimumQuantity', best_effort: 'bestEffortQuantity'}[receipt.quantity_contract]) : t('unknown');
    const targetReached = typeof receipt.target_reached === 'boolean' ? t(receipt.target_reached ? 'targetReached' : 'targetNotReached') : t('unknown');
    const delivery = typeof receipt.delivery_satisfied === 'boolean'
      ? t(receipt.delivery_satisfied ? 'deliverySatisfied' : 'deliveryNotSatisfied')
      : t({complete: 'deliveryComplete', partial: 'deliveryPartial', unsatisfied: 'deliveryUnsatisfied', not_evaluated: 'deliveryUnknown'}[receipt.delivery_status] || 'deliveryUnknown');
    return h('section', {className: 'bfw-delivery-receipt', 'data-delivery-satisfied': String(receipt.delivery_satisfied ?? 'unknown')},
      h('h4', null, t('deliveryReceipt')),
      h('dl', {className: 'bfw-definition'},
        h('div', null, h('dt', null, t('quantityContract')), h('dd', null, contract)),
        h('div', null, h('dt', null, t('targetItems')), h('dd', null, receipt.target_items ?? receipt.requested ?? '—')),
        h('div', null, h('dt', null, t('accepted')), h('dd', null, receipt.accepted ?? '—')),
        h('div', null, h('dt', null, t('shortfall')), h('dd', null, receipt.shortfall ?? '—')),
        h('div', null, h('dt', null, t('targetReached')), h('dd', null, targetReached)),
        h('div', null, h('dt', null, t('deliverySatisfaction')), h('dd', null, delivery))));
  }

  return {StageReviewPanel, PlanProduct, ReportProduct, Quality, DeliveryReceipt};
}
