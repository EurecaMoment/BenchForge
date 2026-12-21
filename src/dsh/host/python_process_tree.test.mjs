import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {setTimeout as sleep} from 'node:timers/promises';
import {createPythonProcessScope} from './python_process.mjs';

async function waitPid(file) {
  for (let attempt = 0; attempt < 100; attempt++) {
    try {return Number(await fs.readFile(file,'utf8'));}
    catch (error) {if (error.code !== 'ENOENT') throw error; await sleep(10);}
  }
  throw new Error('Test descendant did not start');
}
function alive(pid) {try {process.kill(pid,0); return true;} catch {return false;}}

for (const callerCancellation of [false,true]) {
  test('process tree cleanup preserves independent scopes on ' + (callerCancellation ? 'caller cancellation' : 'Host disposal'),
    {skip:process.platform!=='linux'},async t=>{
      const directory = await fs.mkdtemp(path.join(os.tmpdir(),'bf-owned-tree-'));
      const file = path.join(directory,'descendant.pid'), scope = createPythonProcessScope(), sibling = createPythonProcessScope();
      const controller = new AbortController();
      const leaf = `process.on('SIGTERM',()=>{});require('node:fs').writeFileSync(${JSON.stringify(file)},String(process.pid));setInterval(()=>{},10000);`;
      const intermediate = `require('node:child_process').spawn(process.execPath,['-e',${JSON.stringify(leaf)}],{detached:true,stdio:'ignore'});setInterval(()=>{},10000);`;
      const code = `require('node:child_process').spawn(process.execPath,['-e',${JSON.stringify(intermediate)}],{detached:true,stdio:'ignore'});setInterval(()=>{},10000);`;
      let descendant;
      const output = scope.execute(process.execPath,['-e',code],{signal:controller.signal}).catch(error=>error);
      const other = sibling.execute(process.execPath,['-e','setInterval(()=>{},10000)']).catch(error=>error);
      t.after(async()=>{
        if (descendant && alive(descendant)) process.kill(descendant,'SIGKILL');
        await Promise.all([scope.dispose(),sibling.dispose()]);
        await Promise.all([output,other]);
        await fs.rm(directory,{recursive:true,force:true});
      });
      descendant = await waitPid(file);
      if (callerCancellation) controller.abort(new DOMException('Cancelled','AbortError'));
      else await scope.dispose();
      assert.equal((await output).name,'AbortError');
      assert.equal(alive(descendant),false);
      // Keep the sibling result pending until its own scope is disposed.
      assert.equal(await Promise.race([other.then(()=>false),sleep(30,true)]),true);
      await sibling.dispose();
      await other;
    });
}

test('a failed executable launch releases its scope without hanging',async()=>{
  const scope = createPythonProcessScope();
  await assert.rejects(scope.execute('/benchforge-missing-executable',[]),{code:'ENOENT'});
  await scope.dispose();
});
