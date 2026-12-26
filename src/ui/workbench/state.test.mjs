import {historic} from '../../dsh/production/legacy_input.mjs';

import assert from 'node:assert/strict';
import test from 'node:test';
import {createPrimitives} from './primitives.js';
import {createWorkbenchState} from './state.js';

test('legacy view migration tolerates corrupt or unavailable browser storage', t => {
  const prior = globalThis.localStorage;
  t.after(() => {globalThis.localStorage = prior;});
  const state = createWorkbenchState({STAGES: [{id: 'S1'}]});
  for (const getItem of [() => '{', () => {throw new Error('storage access denied');}]) {
    globalThis.localStorage = {getItem};
    assert.equal(state.initialState('session-test').stage, 'S1');
    assert.equal(state.initialDemand('session-test').count, '100');
  }
  globalThis.localStorage = {getItem: key => JSON.stringify(key.includes('production-request')
    ? {version: 1, count: '25', quantityContract: 'exact'}
    : {version: 3, stage: 'S1', page: 7})};
  assert.equal(state.initialState('session-test').page, 7);
  assert.equal(state.initialDemand('session-test').quantityContract, 'exact');
});

test('localize current and legacy scene references without changing unrecognized references', () => {
  const {questionText, planEditInstruction} = createPrimitives({React:{}});
  assert.equal(questionText('Scene "living_room_v2"'), 'Scene "Living Room · Version 2"');
  assert.equal(questionText(`${historic.scene}${historic.openQuote}living_room_v2${historic.closeQuote}`), 'Scene "Living Room · Version 2"');
  assert.equal(questionText('Scene "sf_abc"'), 'Scene "sf_abc"');
  assert.match(planEditInstruction('plan.md'), /applies_edit="plan\.md".* benchforge_pipeline_plan\(request_path=/);
});
