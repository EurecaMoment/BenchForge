import {historic} from './legacy_input.mjs';

import assert from 'node:assert/strict';
import test from 'node:test';
import {createWorkbenchState} from '../../ui/workbench/state.js';
import {dictionaries} from '../../ui/workbench/i18n.js';
import {isNewProductionRequest, isAppendProductionRequest, productionRequestSettings} from './request.mjs';
import {STAGES, stageOfStep} from './stages.mjs';
import {createProgressComponents} from '../../ui/workbench/components/progress.js';
import {pendingCapture} from '../tools/scene/capture/quality_review.mjs';
import {collectionSummary} from './collection.mjs';

const state = createWorkbenchState({STAGES, /** Preserve test scenario names to avoid name transformations affecting stage derivation assertions. */ sceneName: value => value});
const previews = [
  {stage: 'S2', kind: 'image', task_id: 'scene', revision: 0, file: 'capture/view_0.png'},
  {stage: 'S3', kind: 'json', task_id: 'scene', revision: 0, file: 'capture/view_0.json'},
];

test('both language packs and plan instructions use the shared five-stage meaning', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: both language packs and plan instructions use the shared five-stage meaning. */ () => {
  assert.equal(STAGES[1].key, 'scenes');
  assert.equal(STAGES[2].key, 'collection');
  assert.equal(dictionaries.zh.collectionNav, 'Collection');
  assert.equal(dictionaries.en.collectionNav, 'Collection');
  assert.equal(dictionaries.zh.scenes, 'Scene selection or creation');
  const request = state.productionRequest({mode: 'new', objective: 'Real data collection', count: 100, capability: ''});
  assert.match(request, /S2 Select or create scenes → S3 Collection/);
  assert.match(request, /S3 collection includes annotations/);
});

test('required stage semantics cannot be relabeled by review_stage', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: required stage semantics cannot be relabeled by review_stage. */ () => {
  assert.equal(stageOfStep({uses: 'collection.validate', review_stage: 'S2'}), 'S3');
  assert.equal(stageOfStep({uses: 'evidence.validate', review_stage: 'S2'}), 'S3');
  assert.equal(stageOfStep({uses: 'templates.produce', review_stage: 'S2'}), 'S4');
  // Capture is composable: a scene preview defaults to S2, while a declared
  // production capture can belong to S3 without changing the tool interface.
  assert.equal(stageOfStep({uses: 'benchforge.capture'}), 'S2');
  assert.equal(stageOfStep({uses: 'benchforge.capture', review_stage: 'S3'}), 'S3');
  assert.equal(state.sceneStage({workflow: 'scene', phase: 'collect'}), 'S3');
});

test('collection counts come from explicit validation receipts and exclude private answers', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: collection counts come from explicit validation receipts and exclude private answers. */ () => {
  assert.equal(collectionSummary({items: 100, state: 'completed'}), null);
  const summary = collectionSummary({schema: 'benchforge.collection-stage/v1', state: 'needs_evidence',
    required_items: 100, collection: {records: 5, scenes: 1, media_files: 10, native_episodes: 5, native_samples: 500},
    annotations: {items: 5}, answer: 'private'});
  assert.equal(summary.records, 5);
  assert.equal(summary.required, 100);
  assert.equal(summary.episodes, 5);
  assert.equal(summary.state, 'needs_evidence');
  assert.equal(summary.answer, undefined);
});

test('paired scene previews and a completed scene never complete S3 collection', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: paired scene previews and a completed scene never complete S3 collection. */ () => {
  const pipeline = {steps: [{id: 'scene', uses: 'scene.acceptance', stage: 'S2', state: 'completed'}]};
  const scene = {state: 'SUCCEEDED', tasks: [{workflow: 'scene', state: 'SUCCEEDED'}]};
  assert.equal(state.stageState('S3', pipeline, scene, [], null, previews), 'previewable');
  const annotations = {state: 'SUCCEEDED', tasks: [{phase: 'annotate', state: 'SUCCEEDED'}]};
  assert.equal(state.stageState('S3', pipeline, annotations, [], null, previews), 'previewable');
});

test('only validated collection steps can complete S3; failed validation stays failed', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: only validated collection steps can complete S3; failed validation stays failed. */ () => {
  for (const uses of ['collection.validate', 'evidence.validate']) {
    const pipeline = {steps: [{uses, stage: 'S3', state: 'completed'}]};
    assert.equal(state.stageState('S3', pipeline, null), 'completed');
    pipeline.steps[0].state = 'needs_evidence';
    assert.equal(state.stageState('S3', pipeline, null, [], null, previews), 'needs_evidence');
  }
  assert.equal(state.stageState('S3', {steps: [{uses: 'benchforge.evidence', stage: 'S3', state: 'completed'}]}, null), 'previewable');
});

test('S3 preview cards do not render a fabricated completion percentage', /** Verify production stage state, review gates, and task continuation boundaries for this use case; complete setup, invocation, and result assertions. Use case: S3 preview cards do not render a fabricated completion percentage. */ () => {
  const nodes = [];
  const React = {/** Record React calls as standard nodes for phase display test traversal assertions. */ createElement(type, props, ...children) {const value = {type, props: props || {}, children}; nodes.push(value); return value;}};
  const helpers = {...state, /** Preserve test state values to facilitate phase state inspection from the component tree. */ status: value => value, /** Omit table rendering irrelevant to current assertions. */ table: () => null, /** Preserve test scenario names to avoid name transformations affecting stage derivation assertions. */ sceneName: value => value};
  const {StageProgress} = createProgressComponents({React, helpers});
  StageProgress({stage: STAGES[2], pipeline: {steps: [{stage: 'S2', state: 'completed'}]},
    scene: null, record: {value: {scenes: {runs: []}}}, artifacts: previews,
    /** Retain or query test localization keys to facilitate assertion of status text. */
    t: key => dictionaries.zh[key] || key});
  assert.equal(nodes.filter(node => node.type === 'progress').length, 0);
  assert.ok(nodes.some(node => node.props['data-collection-preview']));
});

test('scene quality review still observes a capture whose historical name was corrected', /** Verify specific boundaries for production phase state, review gates, and task continuation in this case; complete preparation, invocation, and result assertions. Case: scene quality review still observes a capture whose historical name was corrected. */ () => {
  const receipt = pendingCapture([
    {type: 'turn/start', data: {turn: 1}},
    {type: 'tool/call', data: {callId: 'capture', name: 'benchmarkforge_capture', arguments: '{}'}},
    {type: 'tool/result', data: {meta: {benchforgeInvocation: {resolved: {name: 'benchforge_capture'}}},
      message: {toolCallId: 'capture', content: [{type: 'text', text: '{"run_id":"sf_scene","task_id":"sf_scene.scene0"}'}]}}},
  ], 1);
  assert.equal(receipt.taskId, 'sf_scene.scene0');
});

test('the workbench emits recognized English production contracts and replays prior requests', () => {
  const message = text => ({source: {kind: 'user'}, content: [{type: 'text', text}]});
  for (const mode of ['new', 'append']) {
    const text = state.productionRequest({mode, objective: 'Compare views', count: '12', capability: ''});
    assert.equal(isNewProductionRequest(message(text)), mode === 'new');
    assert.equal(isAppendProductionRequest(message(text)), mode === 'append');
    const historical = text.replace(/^[^\n]+/, mode === 'new'
      ? `${historic.executeOnce} BenchForge ${historic.productionTask}${historic.comma}`
      : `${historic.applyRequirements}${historic.comma}`)
      .replace(';quantity_contract=minimum.', `${historic.semicolon}quantity_contract=minimum${historic.period}`);
    assert.equal(isNewProductionRequest(message(historical)), mode === 'new');
    assert.equal(isAppendProductionRequest(message(historical)), mode === 'append');
    const expected = {execution_mode: 'production', quantity_contract: 'minimum'};
    if (mode === 'new') expected.target_items = 12;
    assert.deepEqual(productionRequestSettings(message(text)), expected);
    assert.deepEqual(productionRequestSettings(message(historical)), expected);
    assert.deepEqual(productionRequestSettings(message(text + '\nexecution_mode=exploration;quantity_contract=exact')), expected);
    assert.equal(productionRequestSettings({...message(text), source:{kind:'benchforge/production-resume'}}), undefined);
  }
});
