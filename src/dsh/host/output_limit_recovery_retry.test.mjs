import test from 'node:test';
import assert from 'node:assert/strict';
import {createOutputLimitRecovery} from './output_limit_recovery.mjs';

test('failed message creation and failed delivery remain retryable without duplicate successful followups',()=>{
  const session = {}, state = {stopReason:'max-tokens',stopSeq:5,turn:1,recoveryCount:0};
  let creations = 0, deliveries = 0;
  const recovery = createOutputLimitRecovery({projection:{stateOf:()=>state},
    createMessage(value){if (++creations === 1) throw new Error('message unavailable'); return value;}});
  const agent = {id:'retry',session,status:'idle',followup(){if (++deliveries === 1) throw new Error('owner unavailable');}};
  assert.throws(()=>recovery.recover(agent),/message unavailable/);
  assert.throws(()=>recovery.recover(agent),/owner unavailable/);
  assert.equal(recovery.recover(agent),true);
  assert.equal(recovery.recover(agent),false);
  assert.equal(deliveries,2);
  state.stopSeq = 6;
  assert.equal(recovery.recover(agent),true);
});
