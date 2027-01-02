import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductsResource, productsResourceAddress} from './products-resource.js';

for (const session of ['session-owner-1', '123e4567-e89b-12d3-a456-426614174000',
                       '123E4567-E89B-12D3-A456-426614174000']) {
  test('product resources round trip the registered session ' + session, async () => {
    const controller = new AbortController(), calls = [];
    const resource = createProductsResource({benchforgeWorkbench: {
      products: async query => {calls.push(query); return {ok: true, value: {session}};},
    }});
    const reader = resource.open(productsResourceAddress(session, '/work space'), {signal: controller.signal});
    assert.deepEqual((await reader.next()).value, {ok: true, value: {session}});
    assert.deepEqual(calls, [{session_id: session, workspace_path: '/work space'}]);
    controller.abort();
    await reader.return();
  });
}

test('product addresses reject invalid identities and malformed resource routes before querying', async () => {
  for (const id of ['', null, true, 'unknown', 'session-a/b', '123e4567-e89b-12d3-a456-426614174000:']) {
    assert.equal(productsResourceAddress(id, '/workspace'), '');
  }
  assert.equal(productsResourceAddress('session-a', ''), '');
  const calls = [], resource = createProductsResource({benchforgeWorkbench: {
    products: async query => {calls.push(query); return {ok: true, value: {}};},
  }});
  for (const address of [
    'dsh-resource://benchforge-workbench/products/unknown',
    'dsh-resource://benchforge-workbench/products/session-a/extra',
    'dsh-resource://other-workbench/products/session-a',
    'https://benchforge-workbench/products/session-a',
    'dsh-resource://benchforge-workbench/products/session-a%2Fb',
    'not a URL',
  ]) {
    const controller = new AbortController();
    const reader = resource.open(address, {signal: controller.signal});
    assert.equal((await reader.next()).value.ok, false);
    assert.equal((await reader.next()).done, true);
    controller.abort();
  }
  assert.deepEqual(calls, []);
});

test('retained products pause in hidden documents and publish only changed frames', async t => {
  const prior = globalThis.document, document = new EventTarget(), timers = [];
  document.visibilityState = 'hidden';
  globalThis.document = document;
  t.mock.method(globalThis, 'setTimeout', (fn, delay) => {const timer = {fn, delay}; timers.push(timer); return timer;});
  t.mock.method(globalThis, 'clearTimeout', timer => {if (timer) timer.cleared = true;});
  const controller = new AbortController();
  let calls = 0, revision = 1;
  const reader = createProductsResource({benchforgeWorkbench: {
    products: async () => {calls++; return {ok: true, value: {revision}};},
  }}).open(productsResourceAddress('session-test', '/workspace'), {signal: controller.signal});
  t.after(async () => {controller.abort(); await reader.return(); globalThis.document = prior;});
  const first = reader.next();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 0);
  document.visibilityState = 'visible';
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal((await first).value.value.revision, 1);
  let settled = false;
  const second = reader.next().then(value => {settled = true; return value;});
  const tick = async () => {
    timers.findLast(timer => !timer.cleared).fn();
    await new Promise(resolve => setImmediate(resolve));
  };
  await tick();
  assert.equal(calls, 2);
  assert.equal(settled, false);
  revision = 2;
  await tick();
  assert.equal((await second).value.value.revision, 2);
  assert.equal(calls, 3);
});
