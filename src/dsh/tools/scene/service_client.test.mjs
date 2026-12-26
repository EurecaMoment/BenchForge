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
