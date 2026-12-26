import assert from 'node:assert/strict';
import test from 'node:test';
import {modelEnvironment, modelRole, providerEnvironment} from './tool_credentials.mjs';

test('FastQwen annotation selects its own role credential without losing model tools', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: FastQwen annotation selects its own role credential without losing model tools. */ () => {
  const providers = {FastQwen:{url:'http://local/v1',model:'qwen',token_env:'MAIN_TOKEN',
    roles:{annotation:{token_env:'VISION_TOKEN'}}}};
  const model = modelRole(providers,'annotation');
  const snapshot = new Map([['VISION_TOKEN',{value:'vision'}],['MAIN_TOKEN',{value:'main'}]]);
  assert.equal(model.model,'qwen');
  assert.deepEqual(providerEnvironment({},snapshot,model.token_env),{VISION_TOKEN:'vision'});
  assert.throws(()=>modelRole({...providers,DSpark4A100:{model:'deepseek'}},'annotation'),/one primary/);
});

test('provider credentials are scoped and preserve explicit tool configuration', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: provider credentials are scoped and preserve explicit tool configuration. */ () => {
  const snapshot = new Map([['ISAAC_TOKEN', {value:'isaac'}], ['MODEL_TOKEN', {value:'model'}]]);
  const base = {PYTHONPATH:'src'};
  assert.deepEqual(providerEnvironment(base, snapshot, 'ISAAC_TOKEN'), {...base, ISAAC_TOKEN:'isaac'});
  assert.deepEqual(base, {PYTHONPATH:'src'});
  assert.deepEqual(providerEnvironment(base, snapshot), base);
  assert.equal(providerEnvironment({...base, ISAAC_TOKEN:'configured'}, snapshot, 'ISAAC_TOKEN').ISAAC_TOKEN, 'configured');
  assert.throws(() => providerEnvironment(base, snapshot, 'invalid=token'), /Invalid/);
});

test('model tools receive only the requested managed credential', async () => {
  const snapshot = new Map([['MODEL_TOKEN', {value:'launch'}], ['OTHER_TOKEN', {value:'other'}]]);
  const environment = {PYTHONPATH:'src'};
  const requested = [];
  const credentials = {resolve: async ref => {
    requested.push(ref);
    return {value:'managed'};
  }};
  assert.deepEqual(await modelEnvironment(environment, snapshot, credentials, 'MODEL_TOKEN'),
    {...environment, MODEL_TOKEN:'managed'});
  assert.deepEqual(await modelEnvironment(environment, snapshot, undefined, 'MODEL_TOKEN'),
    {...environment, MODEL_TOKEN:'launch'});
  const explicit = {...environment, MODEL_TOKEN:'explicit'};
  assert.deepEqual(await modelEnvironment(explicit, snapshot, credentials, 'MODEL_TOKEN'), explicit);
  await assert.rejects(modelEnvironment(environment, snapshot, credentials, 'bad=ref'), /Invalid/);
  assert.deepEqual(requested, ['MODEL_TOKEN']);
});
