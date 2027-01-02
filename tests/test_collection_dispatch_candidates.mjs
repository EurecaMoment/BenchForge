import assert from 'node:assert/strict';
import test from 'node:test';

import {candidateWorkForShard} from '../src/dsh/workbench/sessions/collection_candidates.mjs';

test('initial S3 dispatch converts the S1 primary surplus into a bounded target', () => {
  const work = candidateWorkForShard({
    step: 'collection_1',
    missing: 50,
    accepted: 0,
  });

  assert.equal(work.lane, 'primary');
  assert.equal(work.target_new_candidates, 68);
  assert.equal(work.candidate_limit, 68);
  assert.equal(work.derived_candidate_supply, true);
});

test('legacy plans derive the frozen requirement from accepted rows and shortfall', () => {
  const work = candidateWorkForShard({step: 'collection_1', missing: 8, accepted: 42});

  assert.equal(work.required, 50);
  assert.equal(work.primary_candidate_limit, 68);
  assert.equal(work.fallback_candidates, 18);
});

test('partial primary ledgers request only the remaining primary candidate budget', () => {
  const work = candidateWorkForShard({
    step: 'collection_1',
    missing: 8,
    accepted: 42,
    candidate_supply: {required: 50, primary_candidates: 68, fallback_candidates: 18},
    candidate_pool: {lane: 'primary', submitted: 55},
  });

  assert.equal(work.lane, 'primary');
  assert.equal(work.target_new_candidates, 13);
  assert.equal(work.candidate_limit, 68);
  assert.equal(work.derived_candidate_supply, false);
});

test('a short primary batch advances into the capped fallback lane', () => {
  const work = candidateWorkForShard({
    step: 'collection_1',
    missing: 5,
    accepted: 45,
    candidate_supply: {required: 50, primary_candidates: 68, fallback_candidates: 18},
    candidate_pool: {lane: 'primary', submitted: 68},
  });

  assert.equal(work.lane, 'fallback');
  assert.equal(work.target_new_candidates, 18);
  assert.equal(work.candidate_limit, 86);
});

test('fallback retries cannot exceed the frozen combined candidate budget', () => {
  const work = candidateWorkForShard({
    step: 'collection_1',
    missing: 2,
    accepted: 48,
    candidate_supply: {required: 50, primary_candidates: 68, fallback_candidates: 18},
    candidate_pool: {lane: 'fallback', submitted: 80},
  });

  assert.equal(work.lane, 'fallback');
  assert.equal(work.target_new_candidates, 6);
  assert.equal(work.candidate_limit, 86);
});
