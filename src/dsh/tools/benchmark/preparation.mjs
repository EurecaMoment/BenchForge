import fs from 'node:fs/promises';
import path from 'node:path';

/** Determine if plan or session directory is located within explicit workspace. */
const inside = (root, value) => {
  const relative = path.relative(root, value);
  return relative === '' || relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
/** Read JSON content of preparation records; return null if the file does not exist. */
async function readJson(file) {
  try { return JSON.parse(await fs.readFile(file, 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
}

// Native tools supply exec.agent; a model cannot select another parent identity.
// The saved plan uses the same conversation association as workbench edits.
/** Verify the preparation plan and the parent Agent's actual workspace, session ownership, and source exclusion policies, returning bindings suitable for delegation. */
export async function savedPreparationPlan(workspace, planPath, agent, signal) {
  signal?.throwIfAborted();
  if (!agent || agent.id !== agent.session?.header?.id) throw new Error('Preparation needs the current parent Agent');
  if (typeof planPath !== 'string' || !planPath.trim())
    throw new Error('Use benchforge_pipeline_status to copy plan_path for this parent run before requesting deficits.');
  const root = await fs.realpath(workspace);
  const cwd = await fs.realpath(agent.session.header.cwd);
  const file = await fs.realpath(path.resolve(root, planPath));
  if (root !== cwd || !inside(root, file) || !(await fs.stat(file)).isFile())
    throw new Error('Preparation plan and parent must belong to the named workspace');
  const policy = await readJson(path.join(root, 'scene-library', 'policy.json'));
  if (policy?.enabled && (policy.excluded_paths || []).some(folder => inside(folder, file)))
    throw new Error('This saved plan references a removed scene; use the revised parent plan');
  let current = path.dirname(file);
  while (inside(root, current)) {
    signal?.throwIfAborted();
    const records = await Promise.all(['request.json', 'state.json'].map(name => readJson(path.join(current, name))));
    if (records.some(record => record?.context?.session_id === agent.id || record?.context?.session_ids?.includes(agent.id)))
      return {workspacePath: root, planPath: file, parentId: agent.id};
    if (current === root) break;
    current = path.dirname(current);
  }
  throw new Error('The saved plan is not associated with the current parent conversation');
}

/** Initiate preparation work using the validated parent plan, or claim the preparation draft from the parent session's own batch. */
export function createPreparationHandler(preparation, activePlan) {
  return async (args, {agent, signal}) => {
    if (['status', 'append_inputs', 'pause', 'resume'].includes(args.action)) {
      const header = agent?.session?.header;
      if (!header?.cwd || !agent.id || agent.id !== header.id) throw new Error('Preparation needs the current parent Agent');
      if (args.action === 'append_inputs' && Array.isArray(args.input_files)) {
        const root = await fs.realpath(header.cwd);
        const cwd = path.resolve(header.cwd);
        const external = file => typeof file === 'string' && !inside(root, path.resolve(root, file))
          && !inside(cwd, path.resolve(cwd, file));
        if (args.input_files.some(external))
          throw new Error('Only append explicit parent workspace files or directories. For approved scene captures use ' +
            'benchforge_scene_evidence with task_id and revision in the authorized session. ' +
            'Pass only needed workspace exports to the assigned child using batch_key, child_id and input_files.');
      }
      const batches = preparation(header.cwd);
      const identity = {parentId: agent.id, batchKey: args.batch_key};
      if (['pause','resume'].includes(args.action))
        return batches.control({...identity,childId:args.child_id,action:args.action},signal);
      if (args.action === 'append_inputs')
        return batches.appendInputs({...identity, childId: args.child_id, inputFiles: args.input_files}, signal);
      return batches.read(identity, signal);
    }
    if (args.action==='deficits') {
      // Resolve only omitted references. readCollectionDispatch rechecks
      // source_plan, run ownership and the current preflight receipt.
      const plan = args.plan_path === undefined ? activePlan?.(agent?.session) : args.plan_path;
      const scope = await savedPreparationPlan(args.workspace ?? agent?.session?.header?.cwd, plan, agent, signal);
      return preparation(scope.workspacePath).deficits({
        parentId:scope.parentId,planPath:scope.planPath,run:args.run,
        batchKey:args.batch_key,inputFiles:args.input_files,
      },signal);
    }
    if (!args.plan_path || !args.tasks?.length) {
      throw new Error('Starting preparation requires plan_path and tasks');
    }
    const scope = await savedPreparationPlan(args.workspace ?? agent?.session?.header?.cwd, args.plan_path, agent, signal);
    return preparation(scope.workspacePath).start({
      parentId: scope.parentId, planPath: scope.planPath, batchKey: args.batch_key, tasks: args.tasks,
    }, signal);
  };
}
