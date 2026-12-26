import assert from 'node:assert/strict';
import test from 'node:test';
import {createStageReviewClient} from './stage_reviews.mjs';
import path from 'node:path';
import {pythonHostDirectory} from './python_environment.mjs';

test('host review calls the shared CLI through the subprocess seam and releases its handle',/** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: host review calls the shared CLI through the subprocess seam and releases its handle. */ async()=>{
  let spec,terminated=0,reaped=0;
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/env/bin/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn:value=>{
    spec=value;
    return {done:Promise.resolve({exitCode:0}),collected:{stdout:{/** Return fixture-preset process output fragments for result reading and error parsing assertions. */ readFrom:()=>({text:'{"state":"waiting_user","waits_completed":1}',lossy:false})}},
      /** Simulate termination requests; test cases with counters also record the request count. */
      terminate:()=>terminated++,/** Confirm or delay process exit according to case settings, covering successful reclamation and timeout boundaries. */ waitForExit:async()=>{reaped++;}};
  }};
  const client=createStageReviewClient(subprocess,{python:'/env/bin/python'});
  const result=await client.advance('/workspace with spaces','session-test',3);
  assert.equal(result.waits_completed,1);
  assert.equal(spec.cwd,pythonHostDirectory);
  assert.equal(spec.argv[spec.argv.indexOf('--workspace') + 1],'/workspace with spaces');
  assert.ok(spec.argv.includes('server.stage_review_cli'));
  assert.deepEqual(JSON.parse(spec.argv.at(-1)),{action:'status',review_id:3});
  assert.equal(terminated,1);assert.equal(reaped,1);
  await client.dispose();
});

test('continuation passes the verified binding through the child environment only', async () => {
  const calls = [];
  const subprocess = {
    resolveExecutable: async () => '/env/bin/python',
    spawn: spec => {
      calls.push(spec);
      return {
        done: Promise.resolve({exitCode: 0}),
        collected: {stdout: {readFrom: () => ({text: '{"mode":"manual"}'})}},
        terminate() {},
        async waitForExit() {},
      };
    },
  };
  const access = {BENCHFORGE_ACCESS_TICKET: 'local-test-ticket', BENCHFORGE_ACCESS_KEY: 'local-test-key'};
  const client = createStageReviewClient(subprocess);
  await client.continuation('/workspace', 'session-test', undefined, access);
  await client.setContinuation('/workspace', 'session-test', {mode: 'manual'}, undefined, access);
  await client.advance('/workspace', 'session-test', 1);
  for (const spec of calls.slice(0, 2)) {
    assert.equal(spec.env.BENCHFORGE_ACCESS_TICKET, access.BENCHFORGE_ACCESS_TICKET);
    assert.equal(spec.env.BENCHFORGE_ACCESS_KEY, access.BENCHFORGE_ACCESS_KEY);
    assert.ok(!spec.argv.join(' ').includes('local-test-'));
  }
  assert.ok(!Object.hasOwn(calls[2].env, 'BENCHFORGE_ACCESS_TICKET'));
  await client.dispose();
});

test('review config is resolved at Host creation, before changing to the workspace', /** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: review config is resolved at Host creation, before changing to the workspace. */ async () => {
  let spec;
  const subprocess = {/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable: async () => 'python', /** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn: value => {
    spec = value;
    return {done: Promise.resolve({exitCode: 0}),
      collected: {stdout: {/** Return fixture-preset process output fragments for result reading and error parsing assertions. */ readFrom: () => ({text: '{"state":"waiting_user"}'})}},
      /** Simulate termination requests; test cases with counters also record the request count. */
      terminate() {}, /** Confirm or delay process exit according to case settings, covering successful reclamation and timeout boundaries. */ async waitForExit() {}};
  }};
  const client = createStageReviewClient(subprocess, {productionConfig: 'config/instance.json'});
  await client.advance('/another/workspace', 'session-a', 4);
  assert.equal(spec.argv[spec.argv.indexOf('--config') + 1], path.resolve('config/instance.json'));
  await client.dispose();
});

test('unloading the host aborts an in-flight review subprocess before disposal completes',/** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: unloading the host aborts an in-flight review subprocess before disposal completes. */ async()=>{
  const spawned=Promise.withResolvers();let terminated=0,reaped=0;
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/env/bin/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn:spec=>{
    const done=new Promise((resolve,reject)=>spec.signal.addEventListener('abort',()=>reject(spec.signal.reason),{once:true}));
    spawned.resolve();
    return {done,/** Simulate termination requests; test cases with counters also record the request count. */ terminate:()=>terminated++,/** Confirm or delay process exit according to case settings, covering successful reclamation and timeout boundaries. */ waitForExit:async()=>{reaped++;}};
  }};
  const client=createStageReviewClient(subprocess);
  const rejected=assert.rejects(client.advance('/workspace','session-test',1),{name:'AbortError'});
  await spawned.promise;await client.dispose();await rejected;
  assert.ok(terminated>=1);assert.ok(reaped>=1);
});

test('review deadline covers both a stalled subprocess and its stale systemd scope',/** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: review deadline covers both a stalled subprocess and its stale systemd scope. */ async()=>{
  const reports=[];
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn:()=>({done:new Promise(()=>{}),/** Simulate termination requests; test cases with counters also record the request count. */ terminate(){},/** Confirm or delay process exit according to case settings, covering successful reclamation and timeout boundaries. */ waitForExit:()=>new Promise(()=>{})})};
  const client=createStageReviewClient(subprocess,{reviewTimeoutMs:15,cleanupTimeoutMs:15,/** Collect subprocess cleanup errors for host unload and reclamation assertions. */ onCleanupError:error=>reports.push(error)});
  const keepAlive=setInterval(()=>{},1_000);
  try {
    await assert.rejects(client.advance('/workspace','session-test',1),{name:'TimeoutError'});
    assert.equal(reports[0].code,'BENCHFORGE_PROCESS_CLEANUP_PENDING');
    await assert.rejects(client.dispose(),AggregateError);
  } finally {
    clearInterval(keepAlive);
  }
});

test('user cancellation is propagated to a running background review',/** Verify host process, cancellation signal, and resource cleanup boundaries for this case; complete setup, invocation, and result assertions. Case: user cancellation is propagated to a running background review. */ async()=>{
  const spawned=Promise.withResolvers(),controller=new AbortController();let signal;
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn:spec=>{
    signal=spec.signal;spawned.resolve();return {done:new Promise(()=>{}),/** Simulate termination requests; test cases with counters also record the request count. */ terminate(){},/** Confirm or delay process exit according to case settings, covering successful reclamation and timeout boundaries. */ waitForExit:async()=>true};
  }};
  const client=createStageReviewClient(subprocess),operation=client.advance('/workspace','session-test',1,0,controller.signal);
  const stopped=assert.rejects(operation,{name:'AbortError'});
  await spawned.promise;controller.abort(new DOMException('User stopped','AbortError'));await stopped;
  assert.equal(signal.aborted,true);await client.dispose();
});
