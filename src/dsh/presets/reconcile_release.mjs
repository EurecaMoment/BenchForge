import fs from 'node:fs';

const request = JSON.parse(fs.readFileSync(0, 'utf8'));
if (!Number.isSafeInteger(request.pid) || request.pid < 1 ||
    typeof request.module !== 'string' || !request.module.startsWith('file:'))
  throw new Error('A concrete DSH process and release observer module are required');
const inspector = new URL(request.inspector || 'http://127.0.0.1:9230');
if (!['127.0.0.1', 'localhost', '[::1]'].includes(inspector.hostname))
  throw new Error('Release observer reconciliation uses the local Host inspector');
const target = (await (await fetch(new URL('/json/list', inspector))).json())[0];
const socket = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
let serial = 0;
const pending = new Map();
socket.onmessage = event => {
  const reply = JSON.parse(event.data), call = pending.get(reply.id);
  if (!call) return;
  pending.delete(reply.id);
  if (reply.error) call.reject(new Error(reply.error.message));
  else call.resolve(reply.result);
};
function call(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++serial;
    pending.set(id, {resolve, reject});
    socket.send(JSON.stringify({id, method, params}));
  });
}
try {
  const {root} = await call('DOM.getDocument', {depth: 3});
  const host = [...root.children, ...root.children.flatMap(row => row.children || [])]
    .find(row => row.nodeName.toLowerCase() === 'host');
  if (!host?.children?.[0]) throw new Error('The DSH inspector has no native Host context');
  const {object} = await call('DOM.resolveNode', {nodeId: host.children[0].nodeId});
  const result = await call('Runtime.callFunctionOn', {
    objectId: object.objectId, returnByValue: true, awaitPromise: true,
    arguments: [{value: request.pid}, {value: request.module}],
    functionDeclaration: String.raw`async function(pid, module) {
      if(process.pid !== pid) throw Error('The DSH process changed before reconciliation');
      const hmr=this.get('hmr'), ctx=this;
      return hmr.executing.exit(()=>hmr.runExclusive(async()=>{
        await hmr.reconcileProfile(['benchforge-live-preset']);
        const entry=[...ctx.loader.entries()].find(row=>row.options.id==='benchforge-live-preset');
        if(entry?.options.name===module && entry.disabled && entry.fiber?.state===4) {
          await entry.update({disabled:false},false,true);
          await ctx.loader.await();
        }
        if(entry?.options.name!==module || entry.fiber?.state!==2)
          throw Error('The native Loader did not activate the release observer');
        return {pid:process.pid,module:entry.options.name,state:entry.fiber.state};
      }));
    }`,
  });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text);
  console.log(JSON.stringify(result.result.value));
} finally { socket.close(); }
