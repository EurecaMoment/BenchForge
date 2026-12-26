import {dictionaries} from './i18n.js';
import {registerBenchForgeBranding} from './benchforge-branding.js';
import {styles, workbenchPolish} from './styles.js';
import {createPrimitives} from './primitives.js';
import {createWorkbenchState} from './state.js';
import {createApiHooks, createWorkbenchRequest} from './api.js';
import {createProgressComponents} from './components/progress.js';
import {createCaptureEvidence} from './components/capture-evidence.js';
import {createGalleryComponents} from './components/gallery.js';
import {createProductComponents} from './components/products.js';
import {createWorkbenchComponent} from './components/workbench.js';
import {createProductionTimelineComponents} from './components/timeline.js';
import './timeline.css';
import {createComposerComponents} from './components/composer.js';
import {createWorkbenchViewStore} from './composer-store.js';
import {createProductionInput} from './production-input.js';
import {canStartProduction} from './production-permissions.js';
import {enableProductionTeam} from './production-team.js';
import {createProductsResource, productsResourceAddress} from './products-resource.js';
import workbenchRemote from '../../dsh/remote/lib/typert.remote-client.js';
import {STAGES} from '../../dsh/production/stages.mjs';

const PRESET_ID = 'benchforge';
const WORKBENCH_TAB = '@eurecamoment/benchforge-ui/workbench';
const WORKBENCH_KIND = 'benchforge-workbench';
const NS = 'benchforgeWorkbench';
const PLAN_SECTIONS = [
  ['objectives', 'Evaluation goals and boundaries'], ['coverage', 'Capabilities, templates, and question volume allocation'], ['scenes', 'Scenario selection and new design'],
  ['annotations', 'Collection, annotation, and ground truth sources'], ['questions', 'Question rules and public samples'], ['dataset', 'Dataset Scale and Partitions'],
  ['scoring', 'Scoring methods and baselines'], ['quality_gates', 'Quality checks and acceptance'], ['execution', 'Five-phase execution plan'],
  ['delivery', 'Deliverables and Acceptance Entry Points'], ['risks', 'Risks and Open Issues'],
];
const PLAN_FIELDS = {
  id: 'ID', capability: 'Measurement Capability', research_question: 'Specific evaluation questions', success_criterion: 'Success Criteria', exclusions: 'Scope Boundaries',
  objective_id: 'Target ID', template_id: 'Template', count: 'Question Count', difficulty: 'Difficulty', conditions: 'Measurement Conditions', selection_reason: 'Selection Rationale',
  source_policy: 'Source Strategy', selection_path: 'Scene selection records', selected_scenes: 'Selected Scenario', allow_new_scenes: 'Allow adding new scenes',
  target_scene_count: 'Target scene count', theme_quotas: 'Theme layout quota', theme_id: 'Topic', theme_ids: 'Topic',
  layout_count: 'Number of Independent Layouts', state_keys: 'Required state for each layout', state_key: 'Scenario Status', designs: 'Scenario Design', name: 'Scenario Name', purpose: 'Measurement Purpose', layout: 'Layout', objects: 'Object Configuration',
  cameras: 'Viewpoints and acquisition', variation: 'Variation Dimensions', artifact: 'Preview Artifacts', reuse_constraints: 'Reuse Constraints', preview_policy: 'Video or Panoramic Display',
  authority_source: 'Ground Truth Source', fields: 'Fields and units', derivation: 'Derivation Method', alignment: 'Media and Annotation Alignment', validation: 'Validation Rules',
  public_observations: 'Public Observations', answerability: 'Answerability', output_contract: 'Output Format', difficulty_design: 'Difficulty Design',
  anti_shortcut_checks: 'Shortcut and Ambiguity Checks', example: 'Public question samples', target_items: 'Target Question Count', split_policy: 'Partition Strategy', seed: 'Random Seed',
  grouping: 'Grouping Unit', deduplication: 'Deduplication Rules', balance: 'Distribution Balance', metrics: 'Per-template scoring', metric: 'Metric', unit: 'Unit',
  tolerance: 'Tolerance', aggregation: 'Aggregation Method', missing_response: 'Missing and Invalid Responses', baselines: 'Control Baseline', model_evaluation: 'Model evaluation schedule',
  check: 'Check Content', threshold: 'Pass Threshold', evidence: 'Evidence Location', on_failure: 'Failure handling', stage: 'Phase', action: 'Execution Action',
  inputs: 'Input', outputs: 'Output', completion_condition: 'Completion Condition', artifacts: 'Deliverable File', path: 'Save Location', format: 'Format',
  contents: 'Content', acceptance: 'Delivery Acceptance', issue: 'Risks or limitations', impact: 'Impact', mitigation: 'Response Strategy', status: 'State',
  task_id: 'Scenario Task', revision: 'Version', run_id: 'Run', program_path: 'Scene program', source_directory: 'Source Directory',
  geometry_exceptions: 'Simplified geometry experiment declaration', reason: 'Simplification Reason', simplifications: 'Simplify Content and Scope',
  retained_constraints: 'Retained physical and experimental constraints', excluded_claims: 'Capability Boundary', summary: 'Scenario Summary',
  hard_requirements: 'Mandatory Requirements', object_roles: 'Object Purpose', role: 'Usage and location', relations: 'Spatial and Usage Relationships',
  description: 'Specific Description', physical_assumptions: 'Physical assumptions and validation scope', revision_history: 'Design revision basis', changes: 'Modification Content', type: 'Relationship',
};

/** Combine workbench UI modules, shared helpers, and native host integration entry points. */
function createClient(React, defineStore, ui) {
  const h = React.createElement;
  const primitives = createPrimitives({React, PLAN_FIELDS, PLAN_SECTIONS, ui});
  const state = createWorkbenchState({STAGES, sceneName: primitives.sceneName});
  const hooks = createApiHooks({React});
  const helpers = {...primitives, ...state, ...hooks, productsResourceAddress, STAGES, PLAN_SECTIONS, PLAN_FIELDS, styles, workbenchPolish, dictionaries};
  const progress = createProgressComponents({React, helpers});
  const evidence = createCaptureEvidence({React, helpers});
  const gallery = createGalleryComponents({React, helpers, evidence});
  const components = {...progress, ...gallery, ...evidence, ...createProductComponents({React, helpers, components: {...progress, ...gallery}})};
  const composer = createComposerComponents({React, helpers, ui});
  const {Workbench, SceneLibraryPanel} = createWorkbenchComponent({React, helpers, components});
  const {TimelinePanel} = createProductionTimelineComponents({React, Workbench, SceneLibraryPanel, STAGES, ui, sceneName:primitives.sceneName, lifecycle:state.lifecycle});

  /** Read the current session's native permission projection, passing submission eligibility to target components. */
  function ProductionEnvironment({t, component: Component = Workbench, ...props}) {
    const permissions = props.useProjection('permissions');
    return h(Component, {...props, t, canSubmit: canStartProduction(permissions)});
  }

  /** Mount native remote interfaces and resource providers, registering session storage, input configuration, and workbench UI slots. */
  async function apply(ctx) {
    await ctx.remote.$mount(workbenchRemote);
    ctx.effect(() => ctx.locale.register(NS, dictionaries));
    const t = ctx.locale.bind(NS);
    registerBenchForgeBranding(ctx, React, t);
    ctx.inject(['remote.benchforgeWorkbench', 'remote.agentTeams', 'resources'], /** Register workbench resources, session-isolated storage, and UI slots once native remote, team, and resource services are available. */ (workbenchCtx) => {
      const requestWorkbench = createWorkbenchRequest(workbenchCtx.remote);
      workbenchCtx.effect(() => workbenchCtx.resources.register(createProductsResource(workbenchCtx.remote)),
        'benchforge-workbench: conversation products resource');
      const sidebar = workbenchCtx.sidebarRight;
      workbenchCtx.on('timeline/composer-target', (sessionId) => {
        const binding = workbenchCtx.sessions.binding(sessionId);
        const preset = binding?.session.projections.faceOf('agentPreset').getSnapshot();
        return preset === PRESET_ID ? WORKBENCH_KIND : undefined;
      });
      const store = createWorkbenchViewStore(defineStore);
      const production = createProductionInput({ctx: workbenchCtx, requestWorkbench,
        productionRequest: helpers.productionRequest, productionContext: helpers.productionContext, t});
      workbenchCtx.effect(() => workbenchCtx.inputTriggers.registerSource(production.source));
      /** Initialize browsing and requirement states for the current session, binding production configuration, stop, and scene navigation actions. */
      const environment = (sessionId, actions) => {
        actions.initialize(helpers.initialState(sessionId), helpers.initialDemand(sessionId));
        return {
          requestWorkbench,
          /** Attach the current session identity to the production configuration update operation. */
          configureProduction: (demand, enabled) => production.configureProduction(sessionId, demand, enabled),
          /** When users open data production, enable current conversation collaboration via native team interfaces. */
          enableTeam: () => enableProductionTeam(workbenchCtx, sessionId, t('teamEnableFailed')),
          /** Call the cancellation interface of the current native session, reporting the reason to the UI on failure. */
          stopExecution: async () => {
            const result = await workbenchCtx.sessions.binding(sessionId).session.cancel();
            if (!result.ok) throw new Error(result.error?.message || t('stopFailed'));
          },
          /** Switch the workbench to scene selection and expand the right panel. */
          openScenes: () => {actions.openScenes(); sidebar.openTabIn(sessionId, WORKBENCH_KIND);},
        };
      };
      workbenchCtx.effect(() => workbenchCtx.sidebarRightTabs.register({
        id: WORKBENCH_TAB, kind: WORKBENCH_KIND, /** Read workbench tab titles in the current language. */ title: () => t('panel'), keepMounted: true,
      }));
      workbenchCtx.slots.inject('sidebar.right.pane.tab', /** Register corresponding workbench panels, input settings, or toggle buttons within the slot provider scope, and release them upon dependency unmount. */ () => workbenchCtx.slots.register({
        name: 'sidebar.right.pane.tab', key: WORKBENCH_TAB, locale: NS, store, inject: environment,
        children: {'timeline.reports': {kind: 'single', scope: 'session'}},
      }, /** Render the workbench panel with permission environments only for BenchForge preset sessions. */ function WorkbenchPanel(props) {
        const preset = props.useProjection('agentPreset');
        if (preset !== PRESET_ID) return null;
        return h(ProductionEnvironment, {...props, key: props.sessionId, t,
          treeUI: workbenchCtx.bail('timeline/tree-presentation'), timelineT: workbenchCtx.locale.bind('timeline'),
          openTaskControls: () => sidebar.openTabIn(props.sessionId, 'timeline'), component: TimelinePanel});
      }));
      for (const slot of ['conversation.composer.dock', 'conversation.input.dock']) {
        workbenchCtx.slots.inject(slot, /** Register corresponding workbench panels, input settings, or toggle buttons within the slot provider scope, and release them upon dependency unmount. */ () => workbenchCtx.slots.register({
          name: slot, id: 'benchforge-production-settings', order: 10, locale: NS,
          store, inject: environment,
        }, /** Display production settings in applicable input slots; use the homepage form only for blank sessions. */ function WorkbenchComposer(props) {
          const preset = props.useProjection('agentPreset');
          const blank = props.useSessions((sessions) => sessions.byId[props.sessionId]?.blank);
          const hero = slot === 'conversation.input.dock';
          if (preset !== PRESET_ID || (hero && !blank)) return null;
          return h(ProductionEnvironment, {...props, key: props.sessionId, t, hero, component: composer.ProductionComposer});
        }));
      }
      workbenchCtx.slots.inject('conversation.input.dock', () =>
        workbenchCtx.slots.register({
          name: 'conversation.input.dock', id: 'benchforge-timeline-entry', order: 19, locale: NS,
          inject: (sessionId) => ({
            openTimeline: () => sidebar.openTabIn(sessionId, WORKBENCH_KIND),
          }),
        }, function BenchForgeTimelineEntry({useProjection, openTimeline}) {
          const preset = useProjection('agentPreset');
          const timeline = useProjection('timeline');
          if (preset !== PRESET_ID || (workbenchCtx.bail('timeline/tree-presentation') && timeline?.trees?.some(tree => tree.id === timeline.activeTreeId))) return null;
          return h('section', {className: 'timeline-dock', 'aria-label': t('timelineTitle')},
            h('button', {type: 'button', className: 'timeline-dock-bar bfw-timeline-entry',
              onClick: openTimeline, 'data-benchforge-timeline-entry': true},
              h('span', {className: 'timeline-dock-title'}, t('timelineTitle')),
              h('span', {className: 'bfw-timeline-entry-caption'}, t('timelineEntryHint')),
              h('span', {className: 'timeline-dock-action', 'aria-hidden': true}, '↗')));
        }));
    });
  }

  const {productionContext, ...publicHelpers} = helpers;
  return {ProductionEnvironment, Workbench, dictionaries, apply, createWorkbenchRequest, ...publicHelpers, ...components};
}

/** Load React, storage, and UI component dependencies from the host, and export the workbench plugin entry point and shared display capabilities. */
export default function createPlugin(require) {
  const React = require('react');
  const {defineStore} = require('@deepseek-ai/dsh-client-store');
  const ui = require('@deepseek-ai/dsh-client-ui-primitives');
  const client = createClient(React, defineStore, ui);
  const {Workbench, dictionaries, sceneCollectionProgress, stageState, StageProgress, executionStage, sceneStage, sceneProjects} = client;
  return {
    inject: ['slots', 'locale', 'remote', 'sessions', 'sidebarRight', 'sidebarRightTabs', 'conversation', 'inputTriggers'],
    apply: client.apply,
    Workbench, dictionaries, sceneCollectionProgress, stageState, StageProgress, executionStage, sceneStage, sceneProjects,
    ...client,
  };
}
