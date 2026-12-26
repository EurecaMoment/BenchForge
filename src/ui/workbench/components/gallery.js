import {historic} from '../../../dsh/production/legacy_input.mjs';

/** Create public observation, scene library, artifact gallery, and preview dialog components. */
export function createGalleryComponents({React, helpers, evidence}) {
  const h = React.createElement;
  const {CaptureFields, CaptureLayers, DataTree, TrajectoryDetails, captureTime} = evidence;
  const {status, button, DownloadLink, card, empty, json, sceneName, questionText, planValue, planMarkdown,
  planMarkdownView, planEditInstruction, table, select, initialState, initialDemand, sceneConstraint,
  productionRequest, displayRef, filteredPage, useRecord, usePanelVisible, lifecycle,
  productionProductsRevision, sceneStage, pipelineForStage, sceneForStage, progressSceneForStage,
  registeredCollectionProgress, currentGeneration, sceneCollectionProgress, annotationProducts,
  stageState, recordedStageState,
  STAGES, PLAN_SECTIONS, PLAN_FIELDS, styles, dictionaries} = helpers;
  /** Display public observations by media type; read JSON asynchronously, and retain loading errors and retry states for images and videos. */
  function PublicObservation({src, type = 'image/*', label, compact = false, t}) {
    const [record, setRecord] = React.useState({loading: type === 'application/json', data: null, error: ''});
    const [attempt, setAttempt] = React.useState(0);
    React.useEffect(/** Reset content when public observation addresses or types change, read JSON on demand, and cancel old requests on unmount. */ () => {
      setRecord({loading: type === 'application/json', data: null, error: ''});
      if (type !== 'application/json') return;
      const controller = new AbortController();
      fetch(src, {signal: controller.signal}).then(async (response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      }).then((data) => {if (!controller.signal.aborted) setRecord({loading: false, data, error: ''});})
        .catch((error) => {if (!controller.signal.aborted) setRecord({loading: false, data: null, error: error.message});});
      return () => controller.abort();
    }, [src, type, attempt]);
    return h('figure', {className: 'bfw-public-observation', 'data-observation-type': type, 'data-compact': compact},
      !compact && h('figcaption', null, label, type.startsWith('image/') && h('a',{href:src,target:'_blank',rel:'noopener noreferrer',className:'bfw-original-image'},t('questionOpenOriginal'))),
      record.error ? h('div', {className: 'bfw-error', role: 'alert'}, t('observationReadFailed'), ' ' + record.error,
        button(t('retry'), () => setAttempt((value) => value + 1))) : type === 'application/json' ?
        record.loading ? empty(t('loading')) : h(DataTree,{value:record.data,t}) : type.startsWith('image/') ?
          h('img', {className: 'bfw-observation', key: attempt, src, alt: label, loading: compact ? 'lazy' : undefined,
            /** Convert media loading failures into readable error states for the current observer component. */
            onError: () => setRecord({loading: false, data: null, error: t('readFailed')})}) :
          type.startsWith('video/') ? h('video',{className:'bfw-observation',key:attempt,src,controls:true,playsInline:true,preload:'metadata',
            'aria-label':label,onError:()=>setRecord({loading:false,data:null,error:t('readFailed')})}) : h('p', {className: 'bfw-muted'}, t('unsupportedObservation')));
  }
  /** Prefer the first image in the sample media list, maintaining compatibility with legacy data lacking type manifests. */
  function firstImage(item) {
    const index = item.media_types ? item.media_types.findIndex((type) => type.startsWith('image/')) : 0;
    return item.media?.[index];
  }
  function AnswerValue({value,t}) {
    if (value && typeof value === 'object' && Object.hasOwn(value,'value') && typeof value.value !== 'object') {
      return h('strong',null,String(value.value),value.unit && h('small',null,value.unit));
    }
    if (value && typeof value === 'object' && (value.label || value.choice_id))
      return h('strong',null,value.label || value.choice_id);
    return h(DataTree,{value,t});
  }

  function AnswerEvidence({record,retry,t}) {
    if (!record) return null;
    const answer=record.value;
    return h('section',{className:'bfw-question-answer','data-answer-evidence':true},
      record.error && h('p',{className:'bfw-error',role:'alert'},t('artifactReadFailed'),' ',button(t('retry'),retry)),
      !record.error && !answer && empty(t('loading')),
      answer?.available === false && empty(t('questionAnswerUnavailable')),
      answer?.available && h(React.Fragment,null,
        h('div',{className:'bfw-answer-result'},
          h('span',null,t('questionCorrectAnswer')),h(AnswerValue,{value:answer.answer,t})),
        answer.inputs?.length > 0 && h('section',{className:'bfw-answer-inputs'},h('h4',null,t('questionNativeInputs')),
          h('ul',null,answer.inputs.map((row,index)=>h('li',{key:index},
            h('strong',null,row.input),
            row.value !== undefined && h('div',{className:'bfw-answer-input-value'},h(DataTree,{value:row.value,t,exact:true})),
            h('small',null,[row.file,row.selector].filter(Boolean).join(' · ')))))),
        answer.steps?.length ? h('section',{className:'bfw-answer-method'},h('h4',null,t('questionCalculation')),
          h('ol',{className:'bfw-answer-steps'},answer.steps.map((step,index)=>h('li',{key:index},h('code',null,step))))) :
          h('p',{className:'bfw-muted'},t('questionSourceOnly')),
        (answer.frame || answer.entity || answer.episode) && h('dl',{className:'bfw-evidence-fields'},
          [[t('captureFrame'),answer.frame],[t('captureObjectId'),answer.entity],[t('captureTrajectory'),answer.episode]]
            .filter(([,value])=>value).map(([label,value])=>h('div',{key:label},h('dt',null,label),h('dd',null,value)))),
        (answer.source || answer.oracle || answer.parameters || answer.scoring) &&
          h('details',{className:'bfw-evidence-group'},h('summary',null,h('strong',null,t('questionSourceAndScoring'))),
            h(DataTree,{t,value:Object.fromEntries(Object.entries({
              [t('questionSource')]:answer.source,[t('questionSelector')]:answer.selector,[t('questionMethod')]:answer.oracle,
              [t('questionParameters')]:answer.parameters,[t('questionScoring')]:answer.scoring,[t('questionTolerance')]:answer.tolerance,
            }).filter(([,value])=>value != null))}))));
  }

  /** Legacy questions may store answer marking maps as attachments and corresponding base maps as media. */
  function questionMedia(item, t) {
    const presentation = item.question_presentation;
    const stem = presentation?.stem || questionText(item.question);
    const media = (item.media || []).map((src, index) => ({
      src,
      type: item.media_types?.[index] || 'image/*',
      label: presentation?.media_labels?.[index] || t('workbenchViewNumber',{number:index+1}),
    }));
    const assets = (item.assets || []).map((src, index) => ({
      src, label: item.asset_names?.[index] || t('publicAssets')+' '+(index+1),
      type: item.asset_types?.[index],
    }));
    if (presentation?.image_display || presentation?.observation_inputs) {
      const files = {media, assets};
      const used = new Set();
      const resolve = entries => entries.flatMap(({source,index,label}) => {
        const file = files[source]?.[index];
        if (!file || used.has(file)) return [];
        const type = file.type || (/\.(?:mp4|webm)$/i.test(file.label) ? 'video/mp4' : 'image/*');
        if (!/^(?:image|video)\//.test(type)) return [];
        used.add(file);
        return [{...file,label,type}];
      });
      const inputs = presentation.observation_inputs;
      const evaluation = inputs ? inputs.flatMap(ref => {
        const label = ref.label + (ref.timestamp_s === undefined ? '' : ' · ' + ref.timestamp_s + ' s');
        if (ref.representation === 'image') return resolve([{...ref,label}]);
        const file = files[ref.source]?.[ref.index];
        if (!file || used.has(file)) return [];
        used.add(file);
        return [{...file, label, type:'application/json'}];
      }) : resolve(presentation.image_display.evaluation);
      const related = resolve(presentation.image_display?.related || []);
      return {evaluation, related, assets:[...media,...assets].filter(file=>!used.has(file))};
    }

    if (!new RegExp(String.raw`${historic.markedImage}|${historic.numberedImage}|${historic.annotatedAttachment}|annotated (?:image|view)|(?:marked|numbered) (?:image|view)`, 'iu').test(stem)) {
      return {evaluation:media, related:[], assets};
    }

    const images = assets.filter(({label}) => /\.(?:png|jpe?g|webp)$/i.test(label) &&
      !/(?:^|[_.-])(?:depth|range|normal|mask|valid|semantic|instance)(?:[_.-]|$)/i.test(label));
    const named = images.filter(({label}) => /(?:^|[_.-])(?:numbered|annotated|marked|overlay)(?:[_.-]|$)/i.test(label));
    const originalLabel = new RegExp(String.raw`${historic.originalImage}|${historic.original}\s*RGB|${historic.rawCapture}|(?:original|unannotated|raw) (?:rgb|image|capture)`, 'iu');
    const originals = media.filter(row => row.type.startsWith('image/') && originalLabel.test(row.label));
    const marked = named.length ? named :
      originals.length > 0 && images.length === originals.length ? images : [];
    const replaceOriginals = marked.length > 0 && marked.length === originals.length &&
      new RegExp(String.raw`${historic.originalImage}|original (?:rgb|image|capture)`, 'iu').test(stem);
    return {
      evaluation: [
        ...marked.map(({src}, index) => ({src, type:'image/*',
          label:marked.length === 1 ? t('questionMarkedImage') : t('questionMarkedImage')+' '+(index+1)})),
        ...media.filter(row => !replaceOriginals || !originals.includes(row)),
      ],
      related: replaceOriginals ? originals : [],
      assets: assets.filter(row => !marked.includes(row)),
    };
  }

  /** Display problem statements, public observations for answering, and formal answer evidence for the current session. */
  function QuestionDialog({item,referenceTask,references,answer,retryAnswer,templateTitle,close,t}) {
    const ref=React.useRef(null);
    const [page,setPage]=React.useState('question');
    const switchPage = next => {setPage(next); ref.current.scrollTop = 0;};
    const presentation=item.question_presentation;
    React.useEffect(()=>{
      const trigger=document.activeElement,dialog=ref.current;
      dialog.showModal();
      return ()=>{dialog.close();trigger?.focus();};
    },[]);
    const title=t('workbenchQuestionNumber',{number:item.row_index+1});
    const {evaluation,related,assets} = questionMedia(item,t);
    const sceneImages = (references?.value?.items || []).filter(row => referenceTask && row.task_id === referenceTask &&
      row.kind === 'image' && row.url && ['diffusion_reference', 'interactive_preview'].includes(row.purpose));
    const relatedImages = [...related, ...sceneImages.map(row => ({src:row.url,
      label:t(row.purpose === 'diffusion_reference' ? 'diffusionReference' : 'preview')}))];
    return h('dialog',{ref,className:'bfw-preview-dialog bfw-question-dialog bfw-question-reader','data-question-dialog':true,'aria-label':title,
      onCancel:event=>{event.preventDefault();close();},onClick:event=>{if(event.target===ref.current)close();}},
      h('div',{className:'bfw-preview-header'},h('div',null,h('h2',null,title),
        h('small',null,[templateTitle,item.split].filter(Boolean).join(' · '))),
        button(t('previewClose'),close)),
      h('nav',{className:'bfw-question-navigation','aria-label':title},
        button(t('questionEvaluationMedia'),()=>switchPage('question'),{'aria-pressed':page === 'question'}),
        button(t('questionReferenceImages'),()=>switchPage('references'),{
          'aria-pressed':page === 'references', className:'bfw-button bfw-question-reference-tab'}),
        answer && button(t('questionAnswerDerivation'),()=>switchPage('answer'),{'aria-pressed':page === 'answer'})),
      page === 'references' ? h('div',{className:'bfw-question-reference-page'},
        relatedImages.length > 0 && h('div',{className:'bfw-question-media-grid'},
          relatedImages.map((row,index)=>h(PublicObservation,{key:index,...row,t}))),
        references?.loading ? empty(t('loading')) :
          references?.error ? empty(t('artifactReadFailed')) :
          !relatedImages.length && empty(t('questionReferenceEmpty'))) :
      page === 'question' ? h('div',{className:'bfw-question-layout','data-has-media':evaluation.length > 0 || assets.length > 0},
        (evaluation.length > 0 || assets.length > 0) && h('section',{className:'bfw-question-observations','aria-label':t('questionEvaluationMedia')},
          evaluation.length > 0 && h('div',{className:'bfw-question-media-grid'},
            evaluation.map((row,index)=>h(PublicObservation,{key:index,...row,t}))),
          assets.length > 0 && h('details',{className:'bfw-evidence-group','data-public-assets':true},
            h('summary',null,h('strong',null,t('publicAssets')),h('span',null,assets.length)),
            h('ul',{className:'bfw-question-assets'},assets.map(({src,label},index)=>h('li',{key:index},
              h('a',{href:src,target:'_blank',rel:'noreferrer'},label)))))),

        h('section',{className:'bfw-question-content','aria-label':t('questionStem')},
          h('p',{className:'bfw-question','data-question-stem':true},presentation?.stem || questionText(item.question)),
          presentation && [['context','questionContext'],['conditions','questionConditions'],['options','questionOptions']]
            .map(([key,caption])=>presentation[key]?.length > 0 && h('section',{key,className:'bfw-question-section','data-question-section':key},
              h('h3',null,t(caption)),h('ul',null,presentation[key].map((value,index)=>h('li',{key:index},value))))),
          presentation?.response && h('div',{className:'bfw-question-response'},h('strong',null,t('questionResponse')),h('p',null,presentation.response)))) :
      h('div',{className:'bfw-question-layout'},h(AnswerEvidence,{record:answer,retry:retryAnswer,t})));
  }
  /** Group images and videos into a single preview item by task or scenario, adding display-appropriate scenario names. */
  function sceneProjects(items) {
    const groups = new Map();
    for (const item of items.filter((row) => ['image', 'video'].includes(row.kind))) {
      const id = item.task_id || item.scene_id || 'scene';
      const key = JSON.stringify([id, item.revision]);
      if (!groups.has(key)) groups.set(key, {id, revision: item.revision, title: item.scene_name || id, frames: [], video: null, kind: 'scene'});
      const project = groups.get(key);
      project.title=sceneName(project.title,groups.size-1);
      if (item.purpose === 'diffusion_reference') {
        project.diffusion_reference = item;
        continue;
      }
      if (item.purpose === 'interactive_preview') project.interactivePreview = true;
      if (item.kind === 'video') {
        if (!project.video || item.purpose === 'scene_tour') project.video = item;
      } else {
        project.frames.push(item);
      }
    }
    for (const project of groups.values()) project.frames.sort((a, b) => (a.file || a.title || '').localeCompare(b.file || b.title || '', undefined, {numeric: true}));
    return [...groups.values()];
  }
  function SceneLayout({layout, t}) {
    const title = t('sceneLayout') + ' · ' + layout.name;
    return h('figure', {className: 'bfw-preview-card', 'data-task-layout': layout.task_id,
      'data-revision': layout.revision, style: {margin: '0 0 12px', padding: '12px'}},
      h('figcaption', null, h('strong', null, title), h('p', {className: 'bfw-muted'}, t('sceneLayoutSource'))),
      h('svg', {role: 'img', 'aria-label': title, width: '100%', height: 220,
        viewBox: layout.view_box.join(' '), style: {background: '#f4f7f6'}},
        layout.footprints.map((row, index) => h('polygon', {key: index, points: row.points.join(' '),
          fill: '#a8c8c2', fillOpacity: 0.45, stroke: '#38665f', strokeWidth: 1.3, vectorEffect: 'non-scaling-stroke'},
          h('title', null, row.label)))));
  }
  function SceneMediaTile({item, title, poster, preview, prominent = false, t}) {
    const [state, setState] = React.useState('loading');
    const video = item.kind === 'video';
    const image = video ? poster : item.url;
    return h('button', {type:'button',className:'bfw-scene-media-tile',onClick:()=>preview({...item,title})},
      h('span',{className:'bfw-scene-media-image','data-state':state},
        image ? h('img',{src:image,alt:'',loading:prominent ? 'eager' : undefined,decoding:'async',
          onLoad:()=>setState('ready'),onError:()=>setState('error')}) :
          h('video',{src:item.url,muted:true,playsInline:true,preload:'metadata','aria-hidden':true,
            onLoadedData:()=>setState('ready'),onError:()=>setState('error')}),
        state === 'error' && h('span',{className:'bfw-scene-media-feedback'},t('artifactReadFailed'))),
      h('span',{className:'bfw-scene-media-caption'},
        h('strong',null,title),
        h('span',{className:'bfw-scene-media-icon','aria-hidden':true},video ? '▶' : '⤢')));
  }

  function DiffusionReference({project, preview, t}) {
    const reference = project.diffusion_reference;
    return reference?.url && h(SceneMediaTile,{key:reference.url,item:reference,title:t('diffusionReference'),preview,prominent:true,t});
  }

  function SceneMedia({project, preview, t}) {
    const first = project.frames[0];
    const primary = project.video || first;
    const reference = project.diffusion_reference;
    const extraFrames = project.video ? project.frames : project.frames.slice(1);
    return h(React.Fragment,null,
      h('div',{className:'bfw-scene-media-grid','data-paired':Boolean(reference?.url && primary?.url)},
        h(DiffusionReference,{project,preview,t}),
        primary?.url && h(SceneMediaTile,{key:primary.url,item:primary,title:t(project.video ? 'sceneTour' :
          project.interactivePreview ? 'preview' : 'sceneViews'),poster:first?.url,preview,prominent:true,t})),
      !reference?.url && h('p',{className:'bfw-scene-media-note'},t('referenceUnavailable')),
      extraFrames.length > 0 && h('div',{className:'bfw-scene-media-frames','aria-label':t('sceneViews')},
        extraFrames.map((frame,index)=>h(SceneMediaTile,{key:frame.url,item:frame,
          title:t('workbenchViewNumber',{number:index + (project.video ? 1 : 2)}),preview,t}))));
  }
  function SceneGallery({items, preview, label, t}) {
    const projects = sceneProjects(items);
    if (!projects.length) return empty(t('artifactPending'));
    return h('div', {className:'bfw-scene-projects'}, projects.map((project,index) => {
      const title = project.title === 'scene' ? label || t('sceneProject') + ' ' + (index + 1) : project.title;
      return h('article', {className:'bfw-preview-card bfw-scene-project bfw-scene-media-project', key:JSON.stringify([project.id,project.revision]),
        'data-scene-project':project.id},
        h('header',{className:'bfw-scene-title'},h('strong',null,title),
          project.revision != null && h('small',null,'r'+project.revision)),
        h(SceneMedia,{project,preview,t}));
    }));
  }
  /** Display scene walkthrough videos and frame-by-frame fallback previews, resetting view and error states when switching projects. */
  function SceneVideo({project, t}) {
    const [view, setView] = React.useState(0);
    const [error, setError] = React.useState('');
    const [attempt, setAttempt] = React.useState(0);
    const videoUrl=project.video?.url || '';
    React.useEffect(() => {setError('');setView(0);}, [project.id, videoUrl]);
    const hasVideo=!!project.video && !error;
    if(project.library) return h('div',{className:'bfw-scene-library-details'},
      project.description && h('section',{className:'bfw-scene-library-summary'},
        h('h3',null,t('sceneSummary')),h('p',null,project.description)),
      project.scene_style==='simplified_geometry' && h('p',{className:'bfw-muted'},
        'Simplified geometry experiment ·'+(project.geometry_purpose||'Measure as planned')),
      project.diffusion_reference?.url && h('section',{className:'bfw-scene-library-reference'},
        h('h3',null,t('diffusionReference')),
        h('img',{src:project.diffusion_reference.url,alt:t('diffusionReference'),loading:'lazy'})),
      project.video && h('section',{className:'bfw-scene-library-tour'},
        h('h3',null,t('sceneTour')),
        h('video',{src:project.video.url,poster:project.frames[0]?.url,controls:true,preload:'metadata',playsInline:true})),
      project.frames.length > 0 && h('section',{className:'bfw-scene-library-views'},
        h('h3',null,t('sceneViews')+' · '+project.frames.length),
        h('div',{className:'bfw-scene-library-view-grid'},
          project.frames.map((frame,index)=>h('figure',{key:frame.url||index},
            h('img',{src:frame.url,alt:t('workbenchViewNumber',{number:index+1}),loading:'lazy'}),
            h('figcaption',null,t('workbenchViewNumber',{number:index+1})))))),
      h('details',{className:'bfw-scene-library-technical'},
        h('summary',null,t('technicalDetails')),
        h('p',{className:'bfw-code'},project.id+'· Acquisition version'+project.revision)));
    const frameViews=project.frames.length ? h(React.Fragment, null,
      h('img', {src: project.frames[view]?.url, alt: project.title}),
      h('div', {className: 'bfw-pagination'}, button(t('previous'), () => setView((index) => index - 1), {disabled: view === 0}),
        h('span', null, t('sceneViews') + ' ' + (view + 1) + ' / ' + project.frames.length),
        button(t('nextPage'), () => setView((index) => index + 1), {disabled: view >= project.frames.length - 1}))) : null;
    return h('div', {className: 'bfw-scene-video'},
      error && h('div', {className: 'bfw-error', role: 'alert'},
        t('sceneVideoFailed'), ' ' + error, button(t('retry'), () => {setError(''); setAttempt((value) => value + 1);}),
        project.frames.length > 0 && h('span', {className: 'bfw-muted'}, '· Switched to real-world perspective')),
      hasVideo ? h('video', {key: videoUrl + ':' + attempt, src: videoUrl, poster: project.frames[0]?.url, preload: 'auto',
        controls: true, autoPlay: true, loop: true, muted: true, playsInline: true,
        'aria-label': t('sceneTour'), /** Clear old media errors after successful video loading. */ onLoadedData: () => setError(''), /** Record tour loading failures so the component displays available frames and retry entry points. */ onError: () => setError(t('artifactReadFailed'))}) : frameViews,
      h('p', {className: 'bfw-muted'}, project.interactivePreview ? 'Interactive Preview · View Only' : t(project.video ? 'sceneTour' : 'sceneViews') + ' · ' + t('recordedViews') + ': ' + project.frames.length));
  }
  /** Display a filterable, paginated scenario library, managing selected scenario revisions and permissions for adding new scenarios. */
  function SceneLibrary({record, selection, saving, submitting, error, choose, query, search, origin, filter, page, refresh, preview, t}) {
    const data = record.value;
    if (!data) return h('div', null, record.error ? h('p', {className: 'bfw-error', role: 'alert'}, record.error) : empty(t('loading')),
      button(t('retry'), refresh));
    const selected = selection?.selected || [];
    const busy = submitting || !selection;
    /** Add or remove only scenarios on the current page that meet production conditions, preserving selections on other pages. */
    const changePage = (checked) => {
      const ids = new Set(data.items.map((row) => row.id));
      choose((choice) => {
        const kept = choice.selected.filter((row) => !ids.has(row.id));
        const added = data.items.filter((row) => row.available && row.production_eligible === true)
          .map(({id, revision}) => ({id, revision}));
        return {...choice, selected: checked ? [...kept, ...added] : kept};
      });
    };
    return h('section', {'data-scene-library': true},
      h('div', {className: 'bfw-toolbar'}, h('h3', null, t('sceneLibrary')),
        h('span', {className: 'bfw-pill'}, t('sceneSelected') + ': ' + selected.length + ' / ' + data.all),
        h('span', {className: 'bfw-muted', role: 'status', 'aria-live': 'polite'}, t(saving ? 'sceneSaving' : record.loading ? 'sceneLibraryLoading' : 'sceneSaved'))),

      h('div', {className: 'bfw-toolbar bfw-library-controls'},
        h('input', {className: 'bfw-input', type: 'search', 'aria-label': t('sceneSearch'), placeholder: t('sceneSearch'), value: query,
          /** Pass current values of scene library controls to corresponding query or selection operations. */
          onChange: (event) => search(event.target.value)}),
        select(t('sceneOrigin'), origin, filter, [['all', t('all')], ['current', t('currentScenes')], ['history', t('historyScenes')]]),
        button(t('selectScenePage'), () => changePage(true), {disabled: busy || !data.items.some((row) => row.available)}),
        button(t('clearScenePage'), () => changePage(false), {disabled: busy || !selected.length})),
      h('label', {className: 'bfw-consent bfw-library-policy'}, h('input', {type: 'checkbox', checked: !!selection?.allow_new_scenes,
        disabled: busy, /** Pass the current value of scene library controls to the corresponding query or selection operation. */ onChange: (event) => {
          const allow_new_scenes = event.target.checked;
          choose((choice) => ({...choice, allow_new_scenes}));
        }}), t('allowNewScenes')),
      h('small', {className: 'bfw-hint'}, t('sceneSelectionHelp')),
      selection?.notice && h('small', {className: 'bfw-hint', role: 'status'}, selection.notice),
      error && h('p', {className: 'bfw-error', role: 'alert'}, error),
      h('div', {className: 'bfw-scene-projects'}, data.items.map((row) => {
        const checked = selected.some((reference) => reference.id === row.id && reference.revision === row.revision);
        const name=sceneName(row.name,data.items.indexOf(row));
        const project = {...row, title: name, kind: 'scene', library: true};
        return h('article', {className: 'bfw-preview-card bfw-scene-project' + (checked ? ' bfw-scene-selected' : ''), key: row.id,
          'data-scene-project': row.id, 'data-scene-selected': String(checked)},
          h('label', {className: 'bfw-scene-select'}, h('input', {type: 'checkbox', checked, disabled: busy || !row.available || row.production_eligible===false,
            'aria-label': t('useScene') + ' ' + name, /** Update scene selection by current row and revision number to avoid duplicate registration of the same scene. */ onChange: (event) => {
              const checked = event.target.checked;
              choose((choice) => {
                const remaining = choice.selected.filter((reference) => reference.id !== row.id);
                return {...choice, selected: checked ? [...remaining, {id: row.id, revision: row.revision}] : remaining};
              });
            }}), row.production_eligible===false ? 'Pending Physics and Realism Acceptance' : t('useScene')),
          h('header',{className:'bfw-scene-title'},h('strong',null,name),
            h('small',null,t(row.origin_session === selection?.session_id ? 'currentScenes' : 'historyScenes'))),
          row.available ? h('button',{type:'button',className:'bfw-scene-library-open',
            onClick:()=>preview(project),'aria-label':t('preview')+' '+name},
            h('span',{className:'bfw-scene-library-cover'},
              row.frames[0]?.url ? h('img',{src:row.frames[0].url,alt:'',loading:'lazy',decoding:'async'}) :
                h('span',{className:'bfw-muted'},t('sceneUnavailable')),
              h('span',{className:'bfw-scene-library-count'},t('recordedViews')+' · '+row.frame_count)),
            h('span',{className:'bfw-scene-library-open-label'},t('viewSceneDetails'))) : empty(t('sceneUnavailable')));
      })),
      !data.items.length && empty(t('noMatchingRuns')),
      h('div', {className: 'bfw-pagination'}, button(t('previous'), () => page(data.page - 1), {disabled: data.page <= 1}),
        h('span', null, t('page') + ' ' + data.page + ' / ' + data.pages + ' · ' + t('matches') + ': ' + data.total),
        button(t('nextPage'), () => page(data.page + 1), {disabled: data.page >= data.pages})),
      h('details', {className: 'bfw-library-location'}, h('summary', null, t('sceneStorage')),
        h('p', {className: 'bfw-code'}, data.catalog_path), h('p', {className: 'bfw-code'}, selection?.selection_path)));
  }
  /** Display media or structured content based on artifact type, managing async loading and restoring trigger element focus. */
  function PreviewDialog({item, close, t}) {
    const ref = React.useRef(null);
    const [content, setContent] = React.useState(null);
    const [error, setError] = React.useState('');
    const isSnapshot = item.kind === 'json' && /^capture\/view_\d+\.json$/.test(item.file || '');
    React.useEffect(/** Set modal focus and cancelable reading based on preview content; close dialogs or end old requests during cleanup. */ () => {
      const dialog = ref.current;
      const trigger = document.activeElement;
      dialog.showModal();
      return () => {dialog.close(); trigger?.focus();};
    }, []);
    React.useEffect(/** Set modal focus and cancelable reading based on preview content; close dialogs or end old requests during cleanup. */ () => {
      if ((item.data && !isSnapshot) || !item.url || ['image', 'video', 'file'].includes(item.kind)) return;
      const controller = new AbortController();
      fetch(item.url, {signal: controller.signal}).then(async (response) => {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return item.kind === 'json' ? response.json() : response.text();
      }).then((value) => {if (!controller.signal.aborted) setContent(value);})
        .catch((reason) => {if (!controller.signal.aborted) setError(reason.message);});
      return () => controller.abort();
    }, [item,isSnapshot]);
    const data = content || (!isSnapshot ? item.data : null);
    const isTrajectory = item.purpose === 'trajectory';
    const isCapture = Boolean(isSnapshot || item.image_url || data?.frame_id && (data.camera || data.visible_objects));
    const viewType = ['image','video'].includes(item.kind) ? 'media' :
      isCapture || isTrajectory ? 'annotation' : 'document';
    return h('dialog', {ref, className: 'bfw-preview-dialog bfw-asset-dialog'+(item.library?' bfw-scene-library-dialog':''), 'data-preview-type':viewType, 'aria-label': t('preview') + ' · ' + item.title,
      /** Use component shutdown flow to respond to preview dialog cancellation. */
      onCancel: (event) => {event.preventDefault(); close();}, /** Close the dialog only when clicking the preview background. */ onClick: (event) => {if (event.target === ref.current) close();}},
      h('div', {className:'bfw-preview-header'},
        h('div',null,h('h2',null,item.title),isCapture && data &&
          h('small',{className:'bfw-muted'},captureTime(data,t))),
        h('div', {className:'bfw-preview-actions'},
          item.url && item.kind !== 'scene' && h(DownloadLink, {
            href:item.url, name:item.name || item.file?.split('/').at(-1) || '',
            label:t('timelineDownloadNamed', {name:item.title}),
          }, t('downloadFile')),
          button(t('previewClose'), close))),
      item.kind === 'file' ? null :
        item.kind === 'scene' ? h(SceneVideo, {project:item,t}) : item.kind === 'image' ? h('img', {className:'bfw-expanded-media',src:item.url,alt:item.title}) : item.kind === 'video' ?
        h('video', {className:'bfw-expanded-media',src:item.url,controls:true,preload:'metadata',playsInline:true}) : error ? h('p', {role: 'alert'}, t('artifactReadFailed') + ' ' + error) :
        data ? isTrajectory ? h(TrajectoryDetails,{item,data,t}) : h(Payload,{data,item,isCapture,t}) :
          empty(t('loading')));
  }
  function Payload({data,item,isCapture,t}) {
    return h('div',{className:isCapture ? 'bfw-annotation-layout' : 'bfw-artifact-payload','data-has-image':Boolean(isCapture && (item.image_url || data.layers?.length))},
          isCapture && (item.image_url || data.layers?.length) && h(CaptureLayers,{
            data,item,frameFile:item.file?.replace(/\.json$/,''),image:item.image_url,download:true,t}),
          typeof data === 'string' ? h('pre', {className:'bfw-json'},data) :
            isCapture ? h(CaptureFields,{t,data:{...data,scene_revision:
              [item.scene_name,item.revision == null ? null : 'r'+item.revision].filter(Boolean).join(' · ') || data.scene_revision}}) :
              h(DataTree,{value:data,t}));
  }
  /** Organize stage images, videos, and structured artifacts into preview cards with readable titles. */
  function ArtifactGallery({items, preview, compact, t}) {
    if (!items.length) return empty(t('artifactPending'));
    return h('div', {className: 'bfw-gallery'}, items.map((saved,index) => {
      const view=(saved.file || saved.title || '').match(/view[_-](\d+)/);
      const kind=saved.image_url ? 'Annotation' : saved.kind==='image' ? 'Scene Graph' : saved.kind==='video' ? 'Scene Walkthrough' : 'Artifact';
      const item={...saved,title:(view ? 'Viewpoint'+(Number(view[1])+1)+' · '+kind : saved.title || kind+' '+(index+1))};
      if (compact && !['image','video'].includes(item.kind) && !item.image_url) return h('button',
        {type:'button', className:'bfw-artifact-row', key:item.url || item.title, onClick:()=>preview(item)},
        h('span',null,item.title), h('small',null,item.kind?.toUpperCase() || t('preview')));
      return h('article', {className: 'bfw-preview-card' + (compact ? ' bfw-capture-card' : ''), key: item.url || item.title,
      'data-preview-kind': item.kind},
      h('button', {type: 'button', className: 'bfw-preview-open', /** Open the detailed preview for the current artifact card. */ onClick: () => preview(item), 'aria-label': t('preview') + ' ' + item.title},
        item.kind === 'image' || item.image_url ? h('img', {src: item.image_url || item.url, loading: 'lazy', alt: item.title}) : item.kind === 'video' ?
          h('video', {src: item.url, preload: 'metadata', muted: true, 'aria-label': item.title}) :
          h('div', {className: 'bfw-document-thumb'}, h('span', null, item.kind === 'json' ? '{ }' : '≡'), h('span', null, item.title)),
        h('strong', null, item.title), !compact && h('span', {className: 'bfw-muted'}, t('preview'))),
      !compact && item.task_id && h('details',null,h('summary',null,t('technicalDetails')),h('div', {className: 'bfw-code bfw-muted'}, item.task_id + (item.revision === undefined ? '' : ' · r' + item.revision))));}));
  }
  return {DiffusionReference, PublicObservation, QuestionDialog, firstImage, sceneProjects, SceneLayout, SceneGallery, SceneVideo, SceneLibrary, PreviewDialog, ArtifactGallery};
}
