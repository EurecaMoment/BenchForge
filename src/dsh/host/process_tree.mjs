import {readFileSync,readdirSync} from 'node:fs';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {setTimeout as sleep} from 'node:timers/promises';

const execute = promisify(execFile);

/** Bind Linux process ownership to its birth time so a reused PID is never signalled. */
export function processIdentity(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return null;
  if (process.platform !== 'linux') return {pid};
  try {
    const stat = readFileSync(`/proc/${pid}/stat`,'utf8');
    const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
    return {pid,parent:Number(fields[1]),start:fields[19]};
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ESRCH') return null;
    throw error;
  }
}

function owned(identity) {
  const current = processIdentity(identity.pid);
  return current && current.start === identity.start;
}

function signal(identity, kind) {
  if (!owned(identity)) return;
  try {process.kill(identity.pid,kind);}
  catch (error) {if (error.code !== 'ESRCH') throw error;}
}

function linuxChildren(root) {
  const found = [], seen = new Set([root.pid]), pending = [{...root,depth:0}];
  while (pending.length) {
    const parent = pending.pop();
    if (!owned(parent)) continue;
    let tasks;
    try {tasks = readdirSync(`/proc/${parent.pid}/task`);}
    catch (error) {if (error.code === 'ENOENT' || error.code === 'ESRCH') continue; throw error;}
    for (const task of tasks) {
      let children;
      try {children = readFileSync(`/proc/${parent.pid}/task/${task}/children`,'utf8');}
      catch (error) {if (error.code === 'ENOENT' || error.code === 'ESRCH') continue; throw error;}
      for (const value of children.trim().split(/\s+/)) {
        const pid = Number(value);
        if (!pid || seen.has(pid)) continue;
        seen.add(pid);
        const child = processIdentity(pid);
        if (child?.parent === parent.pid) {
          child.depth = parent.depth + 1;
          found.push(child);
          pending.push(child);
        }
      }
    }
  }
  return found.reverse();
}

async function posixChildren(root) {
  const {stdout} = await execute('ps',['-axo','pid=,ppid='],{encoding:'utf8'});
  const rows = stdout.trim().split('\n').map(line=>line.trim().split(/\s+/).map(Number));
  const found = [], pending = [{...root,depth:0}], seen = new Set([root.pid]);
  while (pending.length) {
    const parent = pending.pop();
    for (const [pid,ppid] of rows) if (ppid === parent.pid && !seen.has(pid)) {
      const child = {pid,depth:parent.depth+1};
      seen.add(pid); found.push(child); pending.push(child);
    }
  }
  return found.reverse();
}

/** Stop descendants before their parent, allowing the still-live parent to reap detached children. */
export async function terminateDescendants(root) {
  if (!root) return;
  if (process.platform === 'win32') {
    if (!owned(root)) return;
    await execute('taskkill',['/pid',String(root.pid),'/t','/f'],{windowsHide:true});
    return;
  }
  const current = !owned(root) ? [] : process.platform === 'linux' ? linuxChildren(root) : await posixChildren(root);
  const identities = new Map([...(root.descendants || []),...current].map(child=>[child.pid+':'+child.start,child]));
  const children = root.descendants = [...identities.values()].filter(owned);
  const depths = [...new Set(children.map(child=>child.depth))].sort((left,right)=>right-left);
  for (const depth of depths) {
    let remaining = children.filter(child=>child.depth===depth);
    for (const child of remaining) signal(child,'SIGTERM');
    for (let attempt = 0; attempt < 20 && remaining.length; attempt++) {
      if (attempt === 10) for (const child of remaining) signal(child,'SIGKILL');
      await sleep(25);
      remaining = remaining.filter(owned);
    }
    if (remaining.length) throw new Error('Owned Python descendants have not exited: ' + remaining.map(child=>child.pid).join(', '));
  }
  root.descendants = [];
}
