import path from 'node:path';
import {historicalReplacement} from '../../production/receipts.mjs';
import {z} from 'zod';
import {canonicalToolName} from '../../tools/invocation/identifiers.mjs';

export const ARTIFACT_PROJECTION = 'benchforgeArtifacts';
const Stage = z.enum(['S1', 'S2', 'S3', 'S4', 'S5']).nullable();
const FileReference = z.object({
  path: z.string(), title: z.string(), stage: Stage, source: z.enum(['tool', 'mutation', 'present']),
  seq: z.number(),
});
export const ArtifactView = z.object({
  revision: z.number(), workspaces: z.array(z.string()), primaryWorkspace: z.string().nullable(),
  files: z.array(FileReference), captureIds: z.array(z.string()),
});
const Call = z.object({name: z.string(), workspace: z.string(), file: z.string().nullable()});
const State = z.object({cwd: z.string(), calls: z.record(z.string(), Call), view: ArtifactView});
const OUTPUT_FILES = new Map([
  ['plan', ['S1', 'Evaluation Plan']], ['brief', ['S1', 'Evaluation Requirements']], ['plan_path', ['S1', 'Evaluation Plan']],
  ['scene_program', ['S2', 'Scene program']], ['scene_program_path', ['S2', 'Scene program']],
  ['program_snapshot_path', ['S2', 'Scene program snapshot']],
  ['image_path', ['S2', 'Scene Graph']], ['video_path', ['S2', 'Scenario Video']], ['usd_path', ['S2', 'USD scene']],
  ['annotations', ['S3', 'Annotation Data']], ['annotation_path', ['S3', 'Annotation Data']],
  ['annotations_path', ['S3', 'Annotation Data']], ['questions', ['S4', 'Problem Data']],
  ['collection_path', ['S3', 'Collection acceptance receipt']], ['evidence', ['S3', 'Collection and Annotation Evidence']],
  ['trajectory_path', ['S3', 'Collected Trajectories']], ['sensor_manifest_path', ['S3', 'Sensor Collection Checklist']],
  ['episode_manifest_path', ['S3', 'Trajectory collection checklist']], ['observations_path', ['S3', 'Collected Observations']],
  ['questions_path', ['S4', 'Problem Data']], ['dataset_path', ['S4', 'Dataset']],
  ['report', ['S5', 'Evaluation Report']], ['report_path', ['S5', 'Evaluation Report']], ['quality_report', ['S5', 'Quality Report']],
  ['public_bundle', ['S5', 'Public data package']], ['authority_bundle', ['S5', 'Ground truth data package']],
  ['result_path', [null, 'Execution result']], ['output_path', [null, 'Generated Files']], ['output_file', [null, 'Generated Files']],
  ['receipt_path', [null, 'Execution Receipt']], ['manifest_path', [null, 'Artifact Manifest']], ['authority_path', [null, 'Ground Truth Data']],
]);
const STEP_STAGES = {scene: 'S2', capture: 'S2', accepted_scenes:'S2', collection: 'S3', annotations: 'S3', questions: 'S4', package: 'S5'};
const RECEIPT_STAGES = {'benchforge.scene-stage/v1': 'S2', 'benchforge.scene-diagnostics/v1': 'S2',
  'benchforge.collection-stage/v1': 'S3', 'benchforge.annotation-stage/v1': 'S3'};
const OUTPUT_CONTAINERS = new Set(['result', 'artifact', 'outputs', 'watch']);
/** Identify plain object-shaped values that are non-empty and non-array. */
const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
/** Accept only non-empty strings as explicit file or title references. */
const text = (value) => typeof value === 'string' && value.trim() ? value : null;
/** Select Windows or POSIX path rules based on the session working directory, supporting cross-platform historical events. */
const filesystem = (cwd) => /^[A-Za-z]:[\\/]/.test(cwd) ? path.win32 : path.posix;
/** Resolve file references in events to absolute paths according to the corresponding platform. */
const resolve = (cwd, file) => {
  const api = filesystem(cwd);
  return text(file) && (api.isAbsolute(file) || cwd) ? api.resolve(cwd || '/', file) : null;
};

/** Fault-tolerantly parse tool parameters, retaining only object-shaped JSON results. */
function argumentsOf(raw) {
  try {const value = JSON.parse(raw); return object(value) ? value : null;}
  catch {return null;}
}

/** Identify valid tool calls that actually write or edit files, excluding reads and invalid parameters. */
function mutationFile(name, args) {
  if (name === 'write' && typeof args.content === 'string') return text(args.file_path);
  if (name === 'edit' && text(args.old_string) && typeof args.new_string === 'string' && args.old_string !== args.new_string &&
    (args.replace_all === undefined || typeof args.replace_all === 'boolean')) return text(args.file_path);
  if (name !== 'str_replace_editor') return null;
  const valid = args.command === 'create' && typeof args.file_text === 'string' ||
    args.command === 'str_replace' && text(args.old_str) && (args.new_str === undefined || typeof args.new_str === 'string') ||
    args.command === 'insert' && Number.isInteger(args.insert_line) && args.insert_line >= 0 && typeof args.new_str === 'string';
  return valid ? text(args.path) : null;
}

/** Extract the first parseable object receipt from the tool result text block. */
function receiptOf(message) {
  for (const block of message.content || []) {
    if (block.type !== 'text') continue;
    const parsed = argumentsOf(block.text);
    if (parsed) return parsed;
  }
  return null;
}

/** Extract artifact references from agreed output fields; input paths and descriptive text are not considered production evidence. */
function fileReferences(receipt) {
  const files = [];
  const released = receipt.decision?.schema !== 'benchforge.decision/v2' ||
    receipt.state === 'completed' && receipt.decision.release_status === 'released';
  // Only explicit output references count. Input paths and prose never establish production.
  /** Traverse known receipt structures with limited depth; extract explicit output files carrying stage and step context. */
  const visit = (value, {stage = null, step = ''} = {}, depth = 0) => {
    if (depth > 5) return;
    if (Array.isArray(value)) { for (const child of value) visit(child, {stage, step}, depth + 1); return; }
    if (!object(value)) return;
    stage = RECEIPT_STAGES[value.schema] || stage;
    for (const [key, child] of Object.entries(value)) {
      if (!released && (key === 'public_bundle' || key === 'authority_bundle')) continue;
      const field = OUTPUT_FILES.get(key);
      if (field) {
        const [defaultStage, defaultTitle] = field;
        const title = value.schema === 'benchforge.scene-diagnostics/v1' && key === 'report_path'
          ? 'Scene pre-check report' : step === 'questions' && ['report', 'report_path', 'quality_report'].includes(key)
            ? 'Question quality report' : defaultTitle;
        for (const file of Array.isArray(child) ? child : [child]) {
          if (text(file)) files.push({path: file, title, stage: stage || defaultStage});
        }
      } else if (key === 'artifacts' && Array.isArray(child)) {
        for (const row of child) {
          if (text(row)) files.push({path: row, title: '', stage});
          else if (object(row) && text(row.path)) files.push({path: row.path, title: text(row.title) || '',
            stage: Stage.safeParse(row.stage).success ? row.stage : stage});
        }
      } else if (key === 'steps' && object(child)) {
        for (const [stepName, record] of Object.entries(child)) {
          if (!object(record)) continue;
          for (const output of ['result', 'artifact', 'outputs']) {
            visit(record[output], {stage: STEP_STAGES[stepName] || null, step: stepName}, depth + 1);
          }
        }
      } else if (key === 'tasks' && (object(child) || Array.isArray(child))) {
        for (const task of Array.isArray(child) ? child : Object.values(child)) visit(task, {stage, step}, depth + 1);
      } else if (OUTPUT_CONTAINERS.has(key)) {
        visit(child, {stage, step}, depth + 1);
      }
    }
  };
  visit(receipt);
  return files;
}

/** Merge file, workspace, and collection run evidence, updating the projection version with the current event sequence number. */
function publish(state, {files = [], workspace, captureId}, seq) {
  let view = state.view;
  const nextFiles = [...view.files];
  let changed = false;
  for (const file of files) {
    const absolute = resolve(workspace || state.cwd, file.path);
    if (!absolute) continue;
    const entry = {...file, path: absolute, seq};
    const previous = nextFiles.findIndex((row) => row.path === absolute);
    if (previous < 0) nextFiles.push(entry);
    else nextFiles[previous] = entry;
    changed = true;
  }
  if (nextFiles.length > 500) nextFiles.splice(0, nextFiles.length - 500);
  const workspaces = workspace && !view.workspaces.includes(workspace) ? [...view.workspaces, workspace] : view.workspaces;
  const captureIds = captureId && !view.captureIds.includes(captureId) ? [...view.captureIds, captureId] : view.captureIds;
  const primaryWorkspace = workspace || view.primaryWorkspace;
  if (changed || workspaces !== view.workspaces || captureIds !== view.captureIds || primaryWorkspace !== view.primaryWorkspace) {
    view = {revision: seq, workspaces, primaryWorkspace, files: changed ? nextFiles : view.files, captureIds};
  }
  return view === state.view ? state : {...state, view};
}

/** A framework-owned, replayable fold. Pending calls never enter the wire view. */
export const artifactProjection = {
  key: ARTIFACT_PROJECTION, stateVersion: 9, stateSchema: State,
  /** Initialize artifact projection and pending tool call matching tables based on the session header. */
  init: (header) => ({cwd: header.cwd || '', calls: {}, view: {
    revision: 0, workspaces: [], primaryWorkspace: null, files: [], captureIds: [],
  }}),
  /** Reduce delivery, file write, and business receipt events to establish traceable native session artifact facts. */
  apply(state, event) {
    if (historicalReplacement(event)) return state;
    if (event.type === 'deliverables/presented') {
      const files = (event.data.files || []).filter((row) => object(row) && text(row.path)).map((row) => ({
        path: row.path, title: text(row.description)?.slice(0, 160) || '', stage: null, source: 'present',
      }));
      return publish(state, {files}, event.seq);
    }
    if (event.type === 'tool/call') {
      const {callId} = event.data, name = canonicalToolName(event.data.name);
      if (!name.startsWith('benchforge_') && !['write', 'edit', 'str_replace_editor'].includes(name)) return state;
      const args = argumentsOf(event.data.arguments);
      if (!args) return state;
      const file = mutationFile(name, args);
      if (!name.startsWith('benchforge_') && !file) return state;
      return {...state, calls: {...state.calls, [callId]: {name, workspace: text(args.workspace) || state.cwd, file}}};
    }
    if (event.type !== 'tool/result') return state;
    const {message, meta, error} = event.data;
    const callId = message?.source?.callId || message?.toolCallId;
    const recorded = state.calls[callId], resolved = meta?.benchforgeInvocation?.resolved;
    const call = recorded && {...recorded, name: resolved?.name || recorded.name,
      workspace: resolved?.arguments?.workspace || recorded.workspace};
    if (!call) return state;
    const calls = {...state.calls}; delete calls[callId];
    const settled = {...state, calls};
    if (message.isError || error) return settled;
    if (call.file) {
      // A recorded absolute target wins; malformed metadata must not turn a relative path into an authorization.
      const recorded = meta && Object.hasOwn(meta, 'path');
      const file = recorded ? text(meta.path) : call.file;
      if (!file || recorded && !filesystem(state.cwd).isAbsolute(file)) return settled;
      return publish(settled, {files: [{path: file, title: '', stage: null, source: 'mutation'}]}, event.seq);
    }
    const receipt = receiptOf(message);
    if (!receipt || receipt.error || ['failed', 'error', 'rejected'].includes(String(receipt.state || receipt.status).toLowerCase())) return settled;
    const files = fileReferences(receipt).map((file) => ({...file, source: 'tool'}));
    const captureId = /^sf_[A-Za-z0-9_-]+$/.test(receipt.run_id || '') ? receipt.run_id : null;
    const workspace = text(receipt.artifact_dir) || files.length || captureId ? resolve(state.cwd, call.workspace) : null;
    return publish(settled, {files, workspace, captureId}, event.seq);
  },
  wire: {viewSchema: ArtifactView, /** Return the public artifact projection view required by the workbench. */ view: (state) => state.view, summary: false},
};
