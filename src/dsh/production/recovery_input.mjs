import {sameWorkspacePath} from './receipts.mjs';

export const presentationPatch = 'Presentation fields only, e.g. {stem:"revised wording"}. Keep item_id outside the patch. ' +
  'Keep the same target, truth and option IDs. For a source or scoring conflict replay the affected S4 step with corrected evidence.';

export const recoveryUsage = 'For the primary task use bindings={recovery:{state_rev,task_id,value}} alone. For a batch put the array inside recovery, with distinct targets and one binding. Omit value only for automatic replay.';

export const sourceReplayGuidance = 'Choose the smallest repair supported by the current finding. ' +
  'If a local repair cannot work, use an offered completion.source_replacement or completion.alternatives route directly in bindings.replay_deficient_step, separate from recovery. ' +
  'For S4 change the object or question parameters on approved observations. For S3 inspect completion.source_actions for another authorized object, view or scene. Reuse approved observations or recapture and register fresh evidence within the capture budget. ' +
  'Set replaces_evidence_row_id on each new S3 row. Preserve the measurement slot, approved sources, quotas and accepted rows. ' +
  'Change a failed proposal before retrying. Keep independent review mandatory for replacements. Choose within the frozen contract without asking the user.';

export function sourceReplays(completion) {
  const routes = Array.isArray(completion?.alternatives) ? completion.alternatives : [];
  const available = routes.filter(route => route?.tool === 'benchforge_pipeline_run' &&
    route.binding === 'replay_deficient_step' && typeof route.step === 'string' && route.step &&
    Array.isArray(route.items) && route.items.length && Array.isArray(route.requires) &&
    (route.operation === 'revise_question_evidence' && route.requires.includes('question_evidence') ||
      route.operation === 'replace_collection_evidence' && route.requires.includes('evidence')));
  // In S4 a certified slot can need a new source before it has an item ID.
  const source = completion?.source_replacement;
  if (source?.tool === 'benchforge_pipeline_run' && source.binding === 'replay_deficient_step' &&
      typeof source.step === 'string' && source.step && Array.isArray(source.requires) &&
      source.requires.length === 1 && source.requires[0] === 'evidence' &&
      !available.some(route => route.step === source.step)) {
    available.push({...source, operation:'replace_collection_evidence', items:[]});
  }
  return available;
}

// A repair can arrive in item, allocation or validator order. Select once by
// item identity so short prompts describe the same work as the full receipt.
export function repairSample(scope, limit) {
  const sample = {};
  const items = scope.items?.slice(0, limit);
  for (const field of ['item_slots', 'required_controls', 'verified_controls']) {
    const values = scope[field];
    if (!values) continue;
    const keys = items?.length ? items : Object.keys(values).slice(0, limit);
    const selected = keys.filter(item => Object.hasOwn(values, item));
    if (selected.length) sample[field] = Object.fromEntries(selected.map(item => [item, values[item]]));
    if (selected.length < Object.keys(values).length) sample.scope_partial = true;
  }
  for (const field of ['write_set', 'recheck_set']) {
    const slots = scope[field];
    if (!slots || field === 'recheck_set' && JSON.stringify(slots) === JSON.stringify(scope.write_set)) continue;
    const selectedSlots = field === 'write_set' && sample.item_slots ?
      Object.values(sample.item_slots) : null;
    const visible = [];
    let available = limit;
    for (const [template, names] of Object.entries(slots)) {
      const candidates = selectedSlots ? selectedSlots.filter(slot => names.includes(slot)) : names;
      if (names.length > available || candidates.length !== names.length) sample.scope_partial = true;
      if (!available) break;
      const subset = candidates.slice(0, available);
      if (!subset.length) continue;
      visible.push([template, subset]);
      available -= subset.length;
    }
    sample[field] = Object.fromEntries(visible);
  }
  return sample;
}

function automaticReplay({operation, completion, target_step}) {
  if (operation === 'replay_questions') return true;
  const replay = completion?.automatic_bindings?.replay_deficient_step;
  return replay?.step === target_step && ['auto:native', 'auto:choice'].includes(replay?.question_evidence);
}

// Describe the payload inside the handle, not the expanded, step-keyed runner inputs.
export function recoveryInput(task) {
  const {operation, completion = {}} = task;
  if (operation === 'replay_questions') return {automatic:true, value_shape:'omit value'};
  const automatic = automaticReplay(task);
  const input = automatic ? {automatic:true} : {};
  const routes = sourceReplays(completion);
  if (routes.length) {
    input.alternatives = routes.slice(0, 2).map(({step, requires, items}) =>
      ({step, requires, items:items.slice(0, 4)}));
  }
  switch (completion.binding) {
    case 'evidence_by_step':
      if (completion.submission === 'complete_ledger') {
        input.value_shape = 'one complete corrected JSONL ledger path as a string, retaining accepted rows';
        break;
      }
      input.value_shape = 'array of new JSONL paths or registered camera groups. Single-template static steps also accept {task_id,revision,view_index} entries when supported. For one multi-view row use ordered view_indices';
      break;
    case 'question_quality_controls':
      input.value_shape = '{item_id:{changed,invariant}}. Use distinct frozen {item_id}, {path} or native records. Change then preserve the answer.';
      break;
    case 'item_repairs':
      input.value_shape = '{item_id:repair}. ' + presentationPatch;
      break;
    case 'question_evidence_by_step':
    case 'replay_deficient_step':
      input.value_shape = task.operation === 'replace_collection_evidence'
        ? 'workspace JSONL path for replacement S3 observations' : 'workspace JSONL path';
      break;
  }
  return input;
}

function object(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

// Direct recovery and versioned handles use different envelopes. Neither may
// substitute a package name for a source step or an item identifier.
function replayCorrection(bindings, tasks) {
  const single = Object.hasOwn(bindings, 'replay_deficient_step');
  const batch = Object.hasOwn(bindings, 'replay_deficient_steps');
  if (!single && !batch) return;
  if (single && batch) return 'Choose a single replay or one replay_deficient_steps array.';
  const requests = single ? [bindings.replay_deficient_step] : bindings.replay_deficient_steps;
  if (!Array.isArray(requests) || !requests.length)
    return 'Use replay_deficient_steps=[{step,question_evidence}] for a batch.';
  const routes = tasks.flatMap(t => sourceReplays(t.completion));
  for (const request of requests) {
    if (object(request) && typeof request.step === 'string' && request.step &&
        Object.keys(request).every(key => ['step','evidence','question_evidence'].includes(key))) {
      const route = routes.find(row => row.step === request.step);
      if (!route || tasks.some(t => t.target_step === request.step && automaticReplay(t))) continue;
      const invalid = route.requires.some(field => typeof request[field] !== 'string' || !/\.jsonl$/i.test(request[field]));
      if (invalid || route.operation === 'revise_question_evidence' && Object.hasOwn(request, 'evidence'))
        return 'Replay ' + route.step + ' with ' + route.requires.join(' and ') + ' as a workspace JSONL path. ' +
          'Use evidence only on the listed S3 step.';
      continue;
    }
    const targets = [...new Set([...routes.map(route => route.step),
      ...tasks.filter(t => t.completion?.binding === 'replay_deficient_step').map(t => t.target_step)])].slice(0, 8);
    return 'Use bindings.replay_deficient_step={step,question_evidence} for a revised S4 JSONL or {step,evidence} for S3. ' +
      'Put the source step ID in step, never in the key. Pending sources: ' + JSON.stringify(targets);
  }
}

// Match load_submitted_controls. A complete native record can carry the
// originating item label while varying its bound parameters or observations.
function controlReference(candidate) {
  if (typeof candidate === 'string') return {path:candidate};
  if (!object(candidate) || !Object.keys(candidate).every(key =>
    ['item_id','path','kind','task_id','revision'].includes(key))) return;
  if (Object.hasOwn(candidate, 'item_id') === Object.hasOwn(candidate, 'path')) return;
  return candidate;
}

function repeatedControl(controls) {
  if (!object(controls)) return;
  for (const [item, pair] of Object.entries(controls)) {
    if (!object(pair)) continue;
    const changed = controlReference(pair.changed);
    const invariant = controlReference(pair.invariant);
    const sameItem = typeof changed?.item_id === 'string' && changed.item_id === invariant?.item_id;
    const sameFile = typeof changed?.path === 'string' && changed.path === invariant?.path;
    if (changed?.item_id === item || invariant?.item_id === item || sameItem || sameFile)
      return 'Controls for ' + JSON.stringify(item) + ' must be distinct from the base and each other. ' +
        'Use a different frozen item for each role or supply two source-bound replay records. ' +
        'The changed control must alter the answer and the invariant control must preserve it.';
  }
}

// Only reject shapes the runner cannot use. The run lock still owns identity,
// freshness, full item scope, admissibility of evidence and all quality checks.
export function recoveryCorrection(args, view) {
  const bindings = args?.bindings;
  const tasks = view?.decision?.recovery_work?.tasks;
  if (!object(bindings) || !view?.active || !tasks?.length ||
      !sameWorkspacePath(view.workspace, args.plan, view.plan) ||
      (args.run && !sameWorkspacePath(view.workspace, args.run, view.run))) return;
  const controls = bindings.question_quality_controls;
  if (!Object.hasOwn(bindings, 'recovery')) {
    const invalidReplay = replayCorrection(bindings, tasks);
    if (invalidReplay) return invalidReplay;
    if (!object(controls)) return;
    const task = tasks.find(t => t.completion?.binding === 'question_quality_controls' &&
      (Object.hasOwn(controls, t.step) || Object.hasOwn(controls, t.target_step)));
    if (Array.isArray(task?.scope?.items) && task.scope.items.length &&
        !task.scope.items.some(id => Object.hasOwn(controls, id))) {
      return 'Key question_quality_controls directly by item ID, not step. ' +
        'For ' + task.step + ' use ' + JSON.stringify(task.scope.items.slice(0, 8)) +
        ' with changed and invariant for each item. A workspace JSON file is also supported.';
    }
    return repeatedControl(controls);
  }
  // Leave old nested inputs for production_bindings to normalize.
  if (object(bindings.inputs)) return;
  if (Object.keys(bindings).length !== 1) return recoveryUsage;
  const refs = Array.isArray(bindings.recovery) ? bindings.recovery : [bindings.recovery];
  if (!refs.length) return recoveryUsage;
  const targets = new Set();
  let batchBinding;
  for (const ref of refs) {
    if (!object(ref) || !ref.task_id || !Number.isSafeInteger(ref.state_rev) ||
        Object.keys(ref).some(key => !['state_rev','task_id','value'].includes(key))) return recoveryUsage;
    if (ref.state_rev !== view.decision.state_rev) return;
    const task = tasks.find(row => row.task_id === ref.task_id);
    if (!task?.target_step) return;
    const {binding} = task.completion || {};
    const {automatic, value_shape} = recoveryInput(task);
    if (!value_shape) return;
    const omitted = !Object.hasOwn(ref, 'value');
    const effective = omitted && automatic ? 'replay_deficient_step' : binding;
    if (targets.has(task.target_step) || (batchBinding && effective !== batchBinding)) return recoveryUsage;
    targets.add(task.target_step);
    batchBinding = effective;
    if (omitted && automatic) continue;
    let value = ref.value;
    if (object(value) && sourceReplays(task.completion).some(route => route.step === value.step))
      return 'Submit the alternative directly as bindings.replay_deficient_step={step,evidence} for S3 ' +
        'or {step,question_evidence} for S4. Keep recovery for the primary task.';
    if (binding === 'question_evidence_by_step' && Array.isArray(value) && value.length === 1) {
      value = value[0];
    }
    const items = task.scope?.items;
    if (binding === 'question_quality_controls' && items?.length === 1 &&
        object(value) && object(value.changed) && object(value.invariant) && Object.keys(value).length === 2) {
      value = {[items[0]]:value};
    }
    const hint = task.task_id + ' (' + task.operation + ') expects ' + value_shape + '. ';
    if (binding === 'question_quality_controls' || binding === 'item_repairs') {
      const keys = object(value) ? Object.keys(value) : [];
      if (!keys.length || (Array.isArray(items) && items.length && keys.every(id => !items.includes(id)) &&
          keys.some(id => ['changed', 'invariant', task.target_step, task.step].includes(id)))) {
        return hint + 'Put each repair directly under its item ID in value. ' +
          (Array.isArray(items) ? 'Scope starts with ' + JSON.stringify(items.slice(0, 8)) + '. ' : '') +
          'See decision.recovery_work for full scope.';
      }
      if (binding === 'question_quality_controls') {
        const reason = repeatedControl(value);
        if (reason) return reason;
      }
    } else if (binding === 'evidence_by_step') {
      if (task.completion.submission === 'complete_ledger') {
        if (typeof value !== 'string' || !/\.jsonl$/i.test(value)) return hint + 'Incremental attempts paused.';
      } else if (!Array.isArray(value) || !value.length) return hint + 'Pass the array directly as value.';
    } else if (task.operation === 'replay_questions' || typeof value !== 'string' || !/\.jsonl$/i.test(value)) {
      return hint + (automatic ? 'For automatic replay omit value entirely.' : 'Set value directly, without a step key.');
    }
  }
}
