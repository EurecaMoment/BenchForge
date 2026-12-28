import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {loadServiceConfig} from './service_client.mjs';

const cases = JSON.parse(await fs.readFile(new URL('../../../../tests/fixtures/service_config.json', import.meta.url), 'utf8'));

for (const fixture of cases) {
  /** Share service configuration samples to verify the public parsing behavior of DSH and the two Python entry points. */
  test(`shared service configuration: ${fixture.name}`, async () => {
    /** Construct cross-language shared configurations in a temporary directory, verifying addresses, credentials, and paths without accessing the deployment environment. */
    const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-config-'));
    try {
      for (const [name, document] of Object.entries(fixture.files)) {
        const file = path.join(root, name);
        await fs.mkdir(path.dirname(file), {recursive: true});
        await fs.writeFile(file, JSON.stringify(document));
      }
      /** Read only the environment declared by test samples to prevent host credentials from affecting results. */
      const getEnvironmentValue = (name) => fixture.environment[name];
      /** Read configuration using current samples; allow read-only calls to omit operation credentials. */
      const load = () => loadServiceConfig(path.join(root, 'client.json'), {requireOperatorToken: false, getEnvironmentValue});
      if (fixture.error) {
        await assert.rejects(load, new RegExp(fixture.error));
        return;
      }
      const result = (await load()).config;
      for (const [key, value] of Object.entries(fixture.expected)) assert.equal(result[key], value);
      for (const [key, relative] of Object.entries(fixture.paths || {})) assert.equal(result[key], path.join(root, relative));
    } finally {
      await fs.rm(root, {recursive: true, force: true});
    }
  });
}

test('service client preserves correction instructions and never retries rejected scene calls', async t => {
  const {createServiceClient} = await import('./service_client.mjs');
  const request = createServiceClient({serviceUrl:'http://localhost', operatorToken:'fixture'});
  for (const [status, code] of [[400, 'await_capture'], [403, 'scope_denied']]) {
    const value = status === 400 ? {code, next_action:'Wait for capture'} : {detail:'Scope denied'};
    const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(value, {status}));
    await assert.rejects(request('/refine', {}), error => {
      assert.equal(error.status, status);
      assert.equal(error.code, code);
      assert.equal(error.retryable, false);
      assert.equal(error.response.next_action, value.next_action);
      return true;
    });
    assert.equal(fetch.mock.callCount(), 1);
    fetch.mock.restore();
  }
});

test('denied capture reads show an authorized scene lookup without inventing identifiers', async t => {
  const {createServiceClient} = await import('./service_client.mjs');
  const request = createServiceClient({serviceUrl:'http://localhost',operatorToken:'fixture'});
  t.mock.method(globalThis,'fetch',async()=>Response.json({code:'scope_denied'},{status:403}));
  for (const path of ['/inspect','/observe','/wait','/evidence']) {
    await assert.rejects(request(path,{run_id:'foreign'}), error=>{
      assert.equal(error.retryable,false);
      assert.match(error.message,/benchforge_scene_acceptance/);
      assert.doesNotMatch(error.message,/foreign/);
      return true;
    });
  }
});

test('evidence correction from the service takes precedence over generic run feedback', async t => {
  const {createServiceClient} = await import('./service_client.mjs');
  const request = createServiceClient({serviceUrl:'http://localhost',operatorToken:'fixture'});
  const next_action='Copy the accepted revision, including revision 0.';
  t.mock.method(globalThis,'fetch',async()=>Response.json({code:'scope_denied',next_action},{status:403}));
  await assert.rejects(request('/evidence',{}), error=>error.response.next_action===next_action);
});
