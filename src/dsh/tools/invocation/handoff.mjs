import fs from 'node:fs/promises';
import path from 'node:path';

function contains(root, file) {
  const relative = path.relative(root, file);
  return !path.isAbsolute(relative) && relative !== '..' && !relative.startsWith('..' + path.sep);
}

// Recognize concrete workspace references. Never grant access from prompt text.
// A file that doesn't exist yet may be an output or a proposed example.
function referencedFiles(root, prompt) {
  const files = new Set();
  const paths = /[\x60"']([^\x60"'\n]+?\.[\w-]+)[\x60"']|(?:^|[\s(])((?:\.\/|\/|tasks\/|operations\/|synthesis\/)[^\s\x60"'(),;]+?\.[\w-]+)(?=$|[\s.,;:)])/gm;
  for (const match of prompt.matchAll(paths)) {
    const value = match[1] || match[2];
    if (value.length > 1024 || value.includes('\0') || value.split('/').includes('..')) continue;
    const file = path.resolve(root, value);
    if (contains(root, file)) files.add(file);
    if (files.size === 64) break;
  }
  return files;
}

async function existingFile(file) {
  try {
    return await fs.realpath(file) === file && (await fs.stat(file)).isFile();
  } catch (error) {
    if (['ENOENT', 'ENOTDIR', 'ENAMETOOLONG', 'EACCES', 'ELOOP'].includes(error.code)) return false;
    throw error;
  }
}

export async function handoffCorrection({agent, name, arguments: args, signal}) {
  const native = name === 'subagent' || name === 'subagent_fork';
  const preparation = name === 'benchforge_prepare' && (!args?.action || args.action === 'start');
  if (!native && !preparation) return;
  const root = agent.session.header.cwd;
  if (!root || !path.isAbsolute(root) || !args) return;
  const tasks = native ? [args] : args.tasks;
  if (!Array.isArray(tasks)) return;
  for (const task of tasks) {
    if (typeof task?.prompt !== 'string') continue;
    const declared = native ? [] : [args.plan_path, task.outputDirectory,
      ...Array.isArray(task.inputFiles) ? task.inputFiles : []];
    const supplied = declared.filter(value => typeof value === 'string' && value)
      .map(value => path.resolve(root, value));
    const candidates = [...referencedFiles(root, task.prompt)].filter(file =>
      !supplied.some(source => contains(source, file)));
    signal?.throwIfAborted();
    const existing = await Promise.all(candidates.map(existingFile));
    signal?.throwIfAborted();
    const missing = candidates.filter((_, i) => existing[i]).map(file => path.relative(root, file));
    if (!missing.length) continue;
    const remedy = native ? 'Use benchforge_prepare(action=start, plan_path, batch_key, tasks) with tasks[].inputFiles'
      : 'Add the required inputs to inputFiles for task ' + JSON.stringify(task.key);
    return 'The child would start without access to parent files. ' + remedy +
      '. Existing references: ' + JSON.stringify(missing.slice(0, 8)) +
      '. For a self-contained task, supply the content inline and omit parent paths. No child started.';
  }
}
