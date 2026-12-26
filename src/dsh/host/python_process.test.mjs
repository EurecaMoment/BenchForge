import assert from 'node:assert/strict';
import test from 'node:test';
import {executePython, createPythonProcessScope} from './python_process.mjs';

test('JSON process boundary forces UTF-8 while retaining caller environment', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: JSON process boundary forces UTF-8 while retaining caller environment. */ async () => {
  const {stdout} = await executePython(process.execPath, ['-e',
    'process.stdout.write(JSON.stringify([process.env.PYTHONIOENCODING,process.env.PYTHONUTF8,process.env.BENCHFORGE_TEST_VALUE]))'],
  {env: {PYTHONIOENCODING:'gbk', BENCHFORGE_TEST_VALUE:'Chinese'}});
  assert.deepEqual(JSON.parse(stdout), ['utf-8','1','Chinese']);
});

test('Host disposal terminates in-flight processes and rejects queued launches', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: Host disposal terminates in-flight processes and rejects queued launches. */ async () => {
  const scope = createPythonProcessScope();
  const result = scope.execute(process.execPath, ['-e', 'setInterval(() => {}, 1000)']);
  const rejected = assert.rejects(result, {name: 'AbortError'});
  await scope.dispose();
  await rejected;
  assert.ok(result.child.exitCode !== null || result.child.signalCode !== null);
  assert.throws(() => scope.execute(process.execPath, ['-e', '']), {name: 'AbortError'});
});
