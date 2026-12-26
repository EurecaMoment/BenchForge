import assert from 'node:assert/strict';
import test from 'node:test';
import {reviewQueueSnapshot, restoreReviewQueueState} from './quality_review_supervisor.mjs';

test('S5 supervisor restores only the queue for its exact parent plan and run', () => {
  const target = {sessionId:'session-1', plan:'/workspace/plan.json', run:'/workspace/run'};
  const states = new Map([['item-key', {
    state:'waiting', reportRevision:'12:30', child_id:'review-1', retryAt:123,
    startedAt:'2026-12-24T00:00:00.000Z', finishedAt:'2026-12-24T00:00:01.000Z',
    durationMs:1000, answer:'private review text',
  }]]);
  const saved = reviewQueueSnapshot(states, {...target, seals:2, nextAdvance:456, advancePending:true});

  const restored = restoreReviewQueueState(saved, target);
  assert.equal(restored.seals, 2);
  assert.equal(restored.nextAdvance, 456);
  assert.equal(restored.advancePending, true);
  assert.equal(restored.states.get('item-key').child_id, 'review-1');
  assert.equal('answer' in restored.states.get('item-key'), false);
  assert.equal(restoreReviewQueueState(saved, {...target, run:'/workspace/other-run'}), null);
});
