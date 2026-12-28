import {historic} from '../../../dsh/production/legacy_input.mjs';

const stageStatus = {
  completed: 'done', running: 'active', failed: 'blocked', canceled: 'blocked',
  needs_evidence: 'blocked', needs_input: 'blocked', blocked: 'blocked', paused: 'paused',
};

export function taskEvidence(task, tasks) {
  const byId = new Map(tasks.map(item => [item.id, item]));
  const seen = new Set();
  let stage = null;
  let scenes = [];
  for (let node = task; node && !seen.has(node.id); node = byId.get(node.parent)) {
    seen.add(node.id);
    stage ??= /(?:^|[^a-z0-9])s([1-5])(?=$|[^a-z0-9])/i.exec(node.id + ' ' + node.title)?.[1];
    if (!scenes.length) {
      const text = [node.note, node.title, node.description, node.details].join(' ');
      scenes = [...new Set(text.match(/\bsf_[0-9a-f]{16}\b/gi) || [])];
    }
  }
  return {stage: stage ? 'S' + stage : null, scenes};
}

const isStage = id => /^S[1-5]$/.test(id ?? '');

export function productionTree(tree, stages, states, t) {
  const tasks = (tree?.tasks || []).filter(task => task.status !== 'retired');
  const ids = new Set(tasks.map(task => task.id));
  const stageRows = stages.map(stage => ({
    id: '@' + stage.id, parent: null, title: stage.id + '  ' + t(stage.id === 'S5' ? 'timelineDelivery' : stage.key + 'Nav'),
    status: stageStatus[states[stage.id]] || 'pending', done: [0, 1], timeShare: 1, mode: 'serial',
  }));
  const branches = tasks.map(task => {
    const {stage} = taskEvidence(task, tasks);
    const title = stage ? task.title.replace(new RegExp(String.raw`^S[1-5][\s·${historic.colon}:]+`, 'i'), '') || task.title : task.title;
    return {...task, title, parent: ids.has(task.parent) ? task.parent : stage ? '@' + stage : '@other'};
  });
  // A waiting receipt can coexist with work already dispatched to a child.
  const parents = new Map(branches.map(task => [task.id, task.parent]));
  for (const task of branches) {
    if (task.status !== 'active') continue;
    let id = task.parent;
    const seen = new Set();
    while (parents.has(id) && !seen.has(id)) {
      seen.add(id);
      id = parents.get(id);
    }
    const stage = stageRows.find(row => row.id === id);
    if (stage?.status === 'pending') stage.status = 'active';
  }
  if (branches.some(task => task.parent === '@other')) {
    stageRows.push({id:'@other',parent:null,title:t('timelineOtherTasks'),
      status:'pending',done:[0,1],timeShare:1,mode:'serial'});
  }
  return {...tree, id: tree?.id || 'benchforge-stages', tasks: [...stageRows, ...branches]};
}

export function createProductionTimelineComponents({React, Workbench, SceneLibraryPanel, STAGES, ui, sceneName, lifecycle}) {
  const h = React.createElement;
  const {Button, IconChevronRightOutlineRegular, Tag} = ui;

  /** Reuse the native tree progress and playback entry for the selected conversation. */
  function TimelineOverview({tree, treeUI, t, running, openTaskControls}) {
    const [now, setNow] = React.useState(Date.now);
    const tasks = (tree?.tasks || []).filter(task => task.status !== 'retired');
    const overall = treeUI?.measureAll(tasks, true).get(null);
    const working = running && overall?.status === 'active';
    React.useEffect(() => {
      if (!working) return;
      setNow(Date.now());
      const timer = setInterval(() => setNow(Date.now()), 60_000);
      return () => clearInterval(timer);
    }, [working, tree?.id]);
    if (!overall || !Number.isFinite(tree.createdAt)) return null;

    const {Progress, formatProgress} = treeUI;
    const parents = new Set(tasks.map(task => task.parent));
    const leaves = tasks.filter(task => !parents.has(task.id));
    const completed = leaves.filter(task => task.status === 'done').length;
    const updatedAt = Math.max(tree.createdAt, ...tasks.map(task => task.updatedAt ?? tree.createdAt));
    const elapsed = Math.max(0, Math.max(now, updatedAt) - tree.createdAt);
    const duration = ms => {
      const minutes = Math.floor(ms / 60_000);
      if (minutes === 0) return '<1m';
      if (minutes < 60) return minutes + 'm';
      return Math.floor(minutes / 60) + 'h ' + minutes % 60 + 'm';
    };
    const tones = {active:'info', done:'success', blocked:'warning', paused:'neutral', pending:'neutral'};
    return h('section', {className:'timeline-overview bfw-timeline-overview', 'data-status':overall.status},
      h('div', {className:'timeline-overview-title'},
        h('strong', null, t('progress')),
        h(Tag, {tone:tones[overall.status]}, t(overall.status))),
      h('div', {className:'timeline-overall'},
        h(Progress, {value:overall.progress, status:overall.status, parts:overall.parts, label:t('progress'), t}),
        h('strong', null, formatProgress(overall.progress), h('span', null, '%'))),
      h('div', {className:'timeline-task-stats'},
        h('span', null, completed + '/' + leaves.length + ' ' + t('leafTasks')),
        h('span', null, t('elapsed') + ' ' + duration(working ? elapsed : updatedAt - tree.createdAt),
          working && overall.progress > 0 && h('span', {className:'timeline-eta', title:t('estimateHint')},
            ' · ' + t('remaining') + ' ≈' + duration(elapsed * (1 - overall.progress) / overall.progress))),
        overall.status !== 'done' && openTaskControls && h(Button, {className:'bfw-timeline-controls', onClick:openTaskControls},
          t('taskControls'), h(IconChevronRightOutlineRegular, {size:12}))));
  }

  function TaskList({tree, treeUI, timelineT, t, selection, onSelect, states, activeStage, selectedStage}) {
    const [expansion, setExpansion] = React.useState({});
    const parents = new Set(tree.tasks.map(task => task.parent));
    const collapsed = tree.tasks.filter(task => {
      if (Object.hasOwn(expansion, task.id)) return !expansion[task.id];
      if (!task.id.startsWith('@')) return false;
      const stage = task.id.slice(1);
      return stage !== selectedStage && stage !== activeStage;
    }).map(task => task.id);
    const toggle = id => setExpansion(items => ({...items, [id]: collapsed.includes(id)}));
    if (!treeUI) return h('ul', {className: 'bfw-stage-links'}, tree.tasks.filter(task => !task.parent).map(task =>
      h('li', {key: task.id}, h('button', {type: 'button', 'aria-current': selection === task.id,
        onClick: () => onSelect(task.id)}, task.title))));
    const {measureAll, prioritiesOf, TaskBranches} = treeUI;
    const measures = measureAll(tree.tasks, true);
    for (const stage of STAGES) {
      const id = '@' + stage.id;
      if (states[stage.id] && states[stage.id] !== 'unknown') {
        const measure = measures.get(id);
        const status = tree.tasks.find(task => task.id === id)?.status ?? measure.status;
        if (status === measure.status) continue;
        const terminal = status === 'done' || measure.status === 'done';
        const progress = status === 'done' ? 1 : terminal ? 0 : measure.progress;
        measures.set(id, {...measure, status, progress, parts: terminal ? undefined : measure.parts});
      }
    }
    return h(TaskBranches, {tree, parents, measures, priorities: prioritiesOf(tree.tasks),
      collapsed, selected: selection, decimals: 2, t: timelineT,
      openTask: (_, id) => id === '@other' ? toggle(id) : onSelect(id), toggle: (_, id) => toggle(id)});
  }

  function TimelinePanel({t, treeUI, timelineT, openTaskControls, ...props}) {
    const projection = props.useProjection('timeline');
    const tabInfo = props.useTabInfo();
    const route = props.useStore(state => state.route);
    const trees = projection?.trees || [];
    const tree = trees.find(item => item.id === route.timelineTree) ||
      trees.find(item => item.id === projection?.activeTreeId) || trees.at(-1);
    const visibleTasks = (tree?.tasks || []).filter(item => item.status !== 'retired');
    const selectedTask = route.timelineTree === tree?.id
      ? visibleTasks.find(item => item.id === route.timelineTask) : undefined;
    const selectedStage = route.timelineTask?.startsWith('@') && isStage(route.timelineTask.slice(1))
      ? route.timelineTask.slice(1) : null;
    const task = selectedTask || (!selectedStage
      ? visibleTasks.find(item => item.status === 'blocked') || visibleTasks.find(item => item.status === 'active') : null);
    const evidence = taskEvidence(task, visibleTasks);
    const stage = selectedStage || evidence.stage || route.stage || 'S1';
    const library = route.timelineView === 'library';
    const showReports = route.timelineView === 'reports';
    const reports = (projection?.reports || []).filter(item => item.source !== 'no-activity');
    const update = props.actions.updateRoute;
    const selection = task?.id || '@' + stage;
    function selectTask(id) {
      if (id === '@other') return;
      const item = visibleTasks.find(entry => entry.id === id);
      const {stage: taskStage, scenes} = taskEvidence(item, visibleTasks);
      update({timelineTree: tree?.id, timelineTask: id, timelineDetail: true, timelineView: 'tasks',
        stage: taskStage || (id.startsWith('@') ? id.slice(1) : stage), production: scenes[0] || '', run: ''});
    }
    return h('section', {className: 'dsh-timeline bfw-timeline-panel', 'data-benchforge-timeline': true,
      'data-timeline-dock-open': tabInfo.sidebar.expanded && tabInfo.tab.visible},
      h('nav', {className: 'timeline-tabs', 'aria-label': t('timelineTitle')},
        h('button', {type: 'button', 'aria-selected': !showReports && !library,
          onClick: () => update({timelineView: 'tasks'})}, t('timelineTasksTab')),
        h('button', {type: 'button', 'aria-selected': showReports,
          onClick: () => update({timelineView: 'reports'})}, t('timelineReports'),
          reports.length > 0 && h('small', {className:'timeline-tab-count'}, reports.length))),
      showReports ? h('div', {className: 'bfw-timeline-content bfw-timeline-reports'},
        props.renderSlot('timeline.reports', {}, {fallback: h('p', {role: 'status'}, t('timelineReportsUnavailable'))})) :
      library ? h('div', {className: 'bfw-timeline-content'},
        h(SceneLibraryPanel, {key: props.sessionId, t, sessionId: props.sessionId,
          useSessions: props.useSessions, requestWorkbench: props.requestWorkbench})) :
      h(Workbench, {...props, t, embedded: true, focusedTask: task,
        timelineRoute: {
          stage, production: task ? evidence.scenes.find(id => id === route.production) || evidence.scenes[0] || '' : route.production,
        },
        renderTimeline: ({detail, states, sceneJobs, selectedScene, acceptedSceneIds, artifactRunId, running, reviewStage}) => {
          const projected = productionTree(tree, STAGES, states, t);
          const facts = STAGES.find(item => item.id === stage);
          const runningStage = STAGES.find(item => states[item.id] === 'running');
          const active = reviewStage || runningStage?.id || taskEvidence(visibleTasks.find(item => item.status === 'active'), visibleTasks).stage;
          const sceneIds = evidence.scenes.length ? evidence.scenes : acceptedSceneIds;
          const jobs = ['S2','S3'].includes(stage) && sceneIds.length ?
            sceneIds.map(id => sceneJobs.find(job => job.run_id === id) || {run_id:id}) :
            !task && ['S2','S3'].includes(stage) ? sceneJobs : [];
          const currentJob = jobs.find(job => job.run_id === selectedScene)?.run_id || jobs[0]?.run_id;
          const names = jobs.map((job, index) => {
            const task = job.tasks?.find(entry => entry.name);
            return task ? sceneName(task.name, index) : t('sceneCountLabel') + ' ' + (index + 1);
          });
          const label = jobs.length > 1 && h('label', {className:'bfw-timeline-scene-picker'},
            h('span', null, t('timelineScenePicker')),
            h('select', {value:currentJob, onChange:event => {
              const production = event.currentTarget.value;
              update({stage, production, run:acceptedSceneIds.includes(production) ? artifactRunId : ''});
            }},
              jobs.map((job, index) => {
                const name = names[index];
                const matching = names.filter(label => label === name);
                const number = names.slice(0, index + 1).filter(label => label === name).length;
                const status = t(lifecycle(job.state));
                return h('option', {key:job.run_id, value:job.run_id},
                  matching.length > 1 ? name + ' · ' + t('timelineSceneOption', {number, status}) : name);
              })));
          return h('div', {className:'bfw-timeline-content bfw-timeline-layout',
            'data-detail-open': route.timelineDetail === true},
            h('aside', {className:'bfw-timeline-tree', 'aria-label':t('timelineTasksTab')},
              h('div', {className:'bfw-timeline-tree-heading'},
                trees.length > 1 ? h('select', {value:tree.id, 'aria-label':timelineT('taskTreeChoice'),
                  onChange: event => update({timelineTree:event.currentTarget.value,timelineTask:null,timelineDetail:false,production:'',run:''})},
                  trees.map(item => h('option', {key:item.id,value:item.id}, item.title))) :
                  h('strong', {title:tree?.title}, tree?.title || t('timelineTitle')),
                running && active && h('span', {className:'bfw-timeline-running'}, active)),
              h(TimelineOverview, {tree, treeUI, running, t:timelineT, openTaskControls}),
              h(TaskList, {key:projected.id, tree:projected, treeUI, timelineT, t, states, selection, onSelect:selectTask, activeStage:active, selectedStage:stage})),
            h('div', {className:'bfw-timeline-inspector'},
              h('div', {className:'bfw-timeline-detail-tools'},
                h('button', {type:'button', className:'bfw-timeline-back',
                  onClick: () => update({timelineDetail:false})}, '← ' + t('timelineBack')),
                h('span', {className:'bfw-timeline-context'}, task && facts ? stage + ' · ' + t(facts.key + 'Nav') : null),
                label),
              detail));
        }}));
  }
  return {TimelinePanel};
}
