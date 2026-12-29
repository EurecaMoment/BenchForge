import test from 'node:test';
import assert from 'node:assert/strict';
import {reviewEffort, staticReview} from './review_effort.mjs';

test('a static review gets staged guidance and time to submit its independent findings', () => {
  const events = [];
  const session = {get seq(){return events.length;}, eventAt: i => events[i]};
  const run = media => ({media, turns:0, tokens:0, activeMs:0, cursor:0});
  const standard = run(2);
  const larger = run(12);
  const notices = [];
  for (let i=0; i<24; i++) {
    events.push({type:'step/start', time:1000*i},
      {type:'assistant/message', data:{usage:{totalTokens:20000}}, time:1000*i+500});
    const action = reviewEffort(session, standard);
    if (action) notices.push([i+1,action]);
    assert.equal(reviewEffort(session, larger), null);
  }
  assert.deepEqual(notices, [[11,'focus'], [19,'finish'], [24,'exhausted']]);
  assert.equal(standard.turns,24);
  assert.equal(standard.activeMs,12000);
});

test('ordinary child work does not inherit the review effort policy', async () => {
  assert.equal(await staticReview({}, {origin:'user'}),null);
  const access = {get:()=>({parentSessionId:'p', grants:[]})};
  assert.equal(await staticReview(access, {origin:'subagent', parentSession:'p'}),null);
});
