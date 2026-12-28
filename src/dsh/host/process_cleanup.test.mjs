import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {releaseProcess, releaseProcesses} from './process_cleanup.mjs';
import {invoke} from './python_tools.mjs';

/** Construct subprocess handles with termination markers, controlled exit waits, and fixed outputs. */
function handle(exits) {
  return {done:Promise.resolve({exitCode:0}),/** Mark termination as requested from the test process for cleanup behavior assertions. */ terminate(){this.terminated=true;},
    waitForExit:exits,collected:{stdout:{/** Return fixture-preset process output fragments for result reading and error parsing assertions. */ readFrom:()=>({text:'{"state":"ok"}',lossy:false})},stderr:{/** Return fixture-preset process output fragments for result reading and error parsing assertions. */ readFrom:()=>({text:''})}}};
}

test('an empty managed range releases ownership after termination',/** Verify specific boundaries for host process, cancellation signals, and resource cleanup in this case, completing setup, invocation, and result assertions. Case: an empty managed range releases ownership after termination. */ async()=>{
  const process=handle(async()=>true),active=new Set([process]);
  await releaseProcess(process,{active,timeoutMs:100});
  assert.equal(process.terminated,true);assert.equal(active.size,0);
});

test('stale systemd state cannot hold cleanup forever or publish successful cleanup',/** Verify specific boundaries for host process, cancellation signals, and resource cleanup in this case, completing setup, invocation, and result assertions. Case: stale systemd state cannot hold cleanup forever or publish successful cleanup. */ async()=>{
  const process=handle(()=>new Promise(()=>{})),active=new Set([process]);
  await assert.rejects(releaseProcess(process,{active,timeoutMs:15}),{code:'BENCHFORGE_PROCESS_CLEANUP_PENDING'});
  assert.equal(active.has(process),true);
  process.waitForExit=/** Simulate confirmed exit of the test process for the successful resource reclamation path. */ async()=>true;
  await releaseProcesses(active,50);assert.equal(active.size,0);
});

test('a provider that reports an expired wait keeps the handle for cleanup',/** Verify specific boundaries for host process, cancellation signals, and resource cleanup in this case, completing setup, invocation, and result assertions. Case: a provider that reports an expired wait keeps the handle for cleanup. */ async()=>{
  const process=handle(async()=>false),active=new Set([process]);
  await assert.rejects(releaseProcess(process,{active,timeoutMs:100}),{code:'BENCHFORGE_PROCESS_CLEANUP_PENDING'});
  assert.equal(active.has(process),true);
});

test('cancelling a command releases the caller even when command outcome and scope observation stall',/** Verify specific boundaries for host process, cancellation signals, and resource cleanup in this case, completing setup, invocation, and result assertions. Case: cancelling a command releases the caller even when command outcome and scope observation stall. */ async t=>{
  const workspace=await fs.mkdtemp(path.join(os.tmpdir(),'benchforge-cancel-'));
  t.after(()=>fs.rm(workspace,{recursive:true,force:true}));
  const spawned=Promise.withResolvers(),controller=new AbortController(),active=new Set(),reported=[];
  const process=handle(()=>new Promise(()=>{}));process.done=new Promise(()=>{});
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn(){spawned.resolve();return process;}};
  const operation=invoke(subprocess,'python',workspace,'','status',{},controller.signal,
    {module:'server.tool_api',active,cleanupTimeoutMs:15,/** Collect process cleanup exceptions reported during tool invocation. */ onCleanupError:e=>reported.push(e)});
  const stopped=assert.rejects(operation,{name:'AbortError'});
  await spawned.promise;controller.abort(new DOMException('Stopped by the user','AbortError'));await stopped;
  assert.equal(process.terminated,true);assert.equal(active.has(process),true);
  assert.equal(reported[0].code,'BENCHFORGE_PROCESS_CLEANUP_PENDING');
});

test('successful CLI output cannot hide unconfirmed child-process cleanup',/** Verify specific boundaries for host process, cancellation signals, and resource cleanup in this case, completing setup, invocation, and result assertions. Case: successful CLI output cannot hide unconfirmed child-process cleanup. */ async t=>{
  const workspace=await fs.mkdtemp(path.join(os.tmpdir(),'benchforge-cleanup-'));
  t.after(()=>fs.rm(workspace,{recursive:true,force:true}));
  const process=handle(()=>new Promise(()=>{}));
  const subprocess={/** Return a fixed test Python path to avoid accessing real interpreter discovery services. */ resolveExecutable:async()=>'/python',/** Provide the process handle controlled by this case, recording startup and simulating output, termination, and exit waiting. */ spawn:()=>process};
  await assert.rejects(invoke(subprocess,'python',workspace,'','status',{},undefined,
    {module:'server.tool_api',cleanupTimeoutMs:15}),{code:'BENCHFORGE_PROCESS_CLEANUP_PENDING'});
});

test('a hung Python invocation respects the host deadline and releases its handle', async t=>{
  const workspace=await fs.mkdtemp(path.join(os.tmpdir(),'benchforge-timeout-'));
  t.after(()=>fs.rm(workspace,{recursive:true,force:true}));
  const process=handle(async()=>true);
  process.done=new Promise(()=>{});
  const active=new Set();
  const subprocess={resolveExecutable:async()=>'/python',spawn:()=>process};
  const keepAlive=setTimeout(()=>{},2000);
  t.after(()=>clearTimeout(keepAlive));
  await assert.rejects(invoke(subprocess,'python',workspace,'','pipeline_run',{},undefined,
    {module:'server.cli',active,toolTimeoutMs:80}),{name:'TimeoutError'});
  assert.equal(process.terminated,true);
  assert.equal(active.size,0);
});
