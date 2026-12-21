import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {pythonHostDirectory, pythonHostEnvironment} from './python_environment.mjs';
import {processIdentity,terminateDescendants} from './process_tree.mjs';

const execute = promisify(execFile);

// The process boundary owns JSON encoding, independent of the host locale.
/** 在宿主专用目录中使用可信环境执行 Python，返回异步执行结果。 */
export function executePython(python, args, options = {}) {
  return execute(python, args, {...options, cwd: pythonHostDirectory, encoding: 'utf8',
    env: pythonHostEnvironment({...process.env, ...options.env})});
}

// Foreground queries and preview encoders belong to the Host activation too.
// Retain execFile's child handle for the plan editor's stdin protocol.
/** 创建统一持有 Python 子进程的作用域，使宿主卸载时能够取消并等待所有进程结束。 */
export function createPythonProcessScope() {
  const lifetime = new AbortController(), children = new Map();
  /** 合并调用取消信号与作用域寿命，并登记子进程直至收到关闭事件。 */
  function execute(python, args, options = {}) {
    lifetime.signal.throwIfAborted();
    options.signal?.throwIfAborted();
    const controller = new AbortController();
    const result = executePython(python, args, {...options, signal:controller.signal});
    const child = result.child;
    const closed = new Promise((resolve) => child.once('close', resolve));
    const record = {child,closed,controller,identity:processIdentity(child.pid),stopping:null};
    const cancel = () => {stop(record,options.signal.reason).catch(()=>{});};
    options.signal?.addEventListener('abort',cancel,{once:true});
    children.set(child,record);
    async function complete(value, error) {
      options.signal?.removeEventListener('abort',cancel);
      if (record.stopping) await record.stopping;
      children.delete(child);
      if (controller.signal.aborted && error?.name !== 'AbortError') {
        throw Object.assign(new Error('The operation was aborted',{cause:controller.signal.reason}),
          {name:'AbortError',code:'ABORT_ERR',stdout:error?.stdout,stderr:error?.stderr});
      }
      if (error) throw error;
      return value;
    }
    const completed = result.then(value=>complete(value),error=>complete(undefined,error));
    completed.child = child;
    return completed;
  }
  function stop(record, reason) {
    if (record.stopping) return record.stopping;
    const pending = record.stopping = (async () => {
      try {await terminateDescendants(record.identity);}
      finally {
        record.controller.abort(reason);
        const kill = setTimeout(()=>record.child.kill('SIGKILL'),1000);
        kill.unref();
        try {await record.closed;}
        finally {clearTimeout(kill);}
      }
    })();
    pending.catch(()=>{if (record.stopping === pending) record.stopping = null;});
    return pending;
  }
  return {execute, /** 取消作用域内的 Python 调用，先回收后代，再终止父进程。 */ async dispose() {
    const reason = new DOMException('Workbench Host unloaded', 'AbortError');
    lifetime.abort(reason);
    const results = await Promise.allSettled([...children.values()].map(record=>stop(record,reason)));
    const errors = results.filter(result=>result.status==='rejected').map(result=>result.reason);
    if (errors.length) throw new AggregateError(errors,'Some Python process trees still require cleanup');
  }};
}
