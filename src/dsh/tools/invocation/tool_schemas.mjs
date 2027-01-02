import {isDeepStrictEqual} from 'node:util';
import {defineTool, projectToolSchema} from '@deepseek-ai/dsh-tools';
import {recoveryUsage} from '../../production/recovery_input.mjs';
import {resolveToolName} from './identifiers.mjs';

export const schemaToolName = 'benchforge_tool_schema';
export const timelineBounds = {title:120, description:320, note:400, details:4000};
export const jobActions = ['status', 'wait', 'cancel', 'download'];
const jobHint = 'For ' + jobActions.join('/') + ' copy job_id from the native job receipt in its original session. For a collection checkpoint reuse the returned resume arguments.';

export function jobCorrection(args) {
  if (jobActions.includes(args?.action) && (typeof args.job_id !== 'string' || !args.job_id.trim()))
    return jobHint;
}

/** Preserve the complete model-facing schema after removing host-owned inputs. */
export function fullToolSchema(tool) {
  const schema = projectToolSchema(tool, false);
  if (!tool.name.startsWith('benchforge_') || schema.parameters?.properties?.workspace?.type !== 'string') return schema;
  const {workspace, ...properties} = schema.parameters.properties;
  return {...schema, parameters: {...schema.parameters, properties,
    required: (schema.parameters.required || []).filter(key => key !== 'workspace')}};
}

/** Keep argument names and scalar choices in the function listing. */
function compactProperty(schema) {
  if (typeof schema !== 'object' || schema === null) return schema;
  const {type, enum: choices, const: constant, items} = schema;
  // A deferred description is retrievable. Required keys, including keys
  // inside array rows, must already be visible on the first invocation.
  const fields = {};
  if (type === 'object' && schema.properties && Array.isArray(schema.required) && schema.required.length) {
    fields.required = [...schema.required];
    fields.properties = Object.fromEntries(Object.entries(schema.properties)
      .map(([name, property]) => [name, compactProperty(property)]));
    if (typeof schema.additionalProperties === 'boolean') fields.additionalProperties = schema.additionalProperties;
  }
  const bounds = Object.fromEntries(['minimum','maximum','minLength','maxLength','minItems','maxItems']
    .filter(key => schema[key] !== undefined).map(key => [key, schema[key]]));
  return {
    ...bounds,
    ...fields,
    ...(type === undefined ? {} : {type}),
    ...(choices === undefined ? {} : {enum: choices}),
    ...(constant === undefined ? {} : {const: constant}),
    ...(type === 'array' ? {items: items && !Array.isArray(items) ? compactProperty(items) : {}} : {}),
  };
}

/** Only defer large BenchForge parameter contracts. Keep native tools intact. */
export function compactToolSchema(schema) {
  // Native timeline validation lives in a Zod schema, outside the JSON
  // contract. Keep its actual limits visible on the nested fields as well.
  if (schema.name === 'timeline_tasks') {
    const result = structuredClone(schema);
    const fields = result.parameters.properties?.tasks?.items?.properties;
    for (const [key, maxLength] of Object.entries(timelineBounds)) {
      if (fields?.[key]) fields[key].maxLength = maxLength;
    }
    result.description = 'Every tasks entry requires its own id. Only set status, done and remaining on leaves. A task used as parent derives them from its children. Use active for work in progress. New IDs require title. Parent is a task ID, never the tree ID. Omit parent for a new root. Use note (singular) when changing progress, status, parent or estimates. Verify IDs with timeline_read. ' +
      'Task character limits: title 120, description 320, note 400, details 4000. Put long logs in files. ' + result.description;
    return result;
  }
  if (schema.name === 'benchforge_scene_evidence') {
    return {...schema, description: 'List each selected revision first. Shared receipts may exclude scene_acceptance.json. ' +
      'Camera and object pointers /camera and /objects belong to a listed capture/view_N.json. ' + schema.description};
  }
  if (schema.name === 'benchforge_isaac_sim' && schema.parameters.properties?.job_id) {
    const result = structuredClone(schema);
    const fields = result.parameters.properties;
    fields.job_id.description = jobHint;
    if (fields.request) fields.request.description =
      'For action=invoke with feature_id=benchforge.prepare_trajectory_batch copy completion.dispatch_batch.request or send {routes:[{request_id,plan_path}]} with 1..8 routes. ' +
      (fields.request.description || 'Read the full action contract with ' + schemaToolName + '.');
    return result;
  }
  if (schema.name === 'benchforge_pipeline_run' && schema.parameters.properties?.bindings) {
    const result = structuredClone(schema);
    result.parameters.properties.bindings.description = recoveryUsage +
      ' S3 static RGB: use accepted view_index with provenance={task_id,revision}. Omit media to resolve the original. ' +
      'For controls use value={item_id:{changed,invariant}}. Large pairs can use value={item_id:{path}} pointing to one pair per workspace JSON file. ' +
      'For completion.alternatives use direct replay_deficient_step={step,question_evidence} for S4 or {step,evidence} for S3.';
    return result;
  }
  if (schema.name === 'benchforge_wait') {
    return {...schema, description: 'Use the scene run_id issued here. For a saved plan use stage_review. For a production run use pipeline_status with the returned run directory. ' + schema.description};
  }
  if (schema.name === 'benchforge_pipeline_status') {
    return {...schema, description: 'Available after pipeline_run returns a run directory. Use that directory as run. ' + schema.description};
  }
  if (schema.name === 'benchforge_pipeline_plan') {
    schema = {...schema,description:'For a new production request, first read benchforge_pipeline_catalog section=plan_template. ' +
      'Submit assessment_path with selections[].count, seed and scene revisions. Quality thresholds are fractions or percentages. For a saved selection use inputs.scene_selection.selection_path. ' + schema.description};
  }
  if (schema.name === 'benchforge_pipeline_catalog') {
    const sections = schema.parameters.properties?.section?.enum;
    if (sections?.length) schema = {...schema, description: 'Allowed section: ' + sections.join(', ') +
      '. Use query for topic words, capability for a catalog node ID or exact name, and template_ids for template codes in templates. ' + schema.description};
  }
  if (schema.name === 'subagent' || schema.name === 'subagent_fork') {
    const result = structuredClone(schema);
    result.description = 'For self-contained work only. Parent files require benchforge_prepare with tasks[].inputFiles. ' + result.description;
    const cwd = result.parameters.properties?.cwd;
    if (cwd) cwd.description = 'Omit this field. BenchForge assigns an isolated workspace. A directory does not grant access to parent files.';
    return result;
  }
  if (schema.name === 'benchforge_prepare') {
    const result = structuredClone(schema);
    result.description = 'Start workers using plan_path, batch_key and tasks. Each task needs key, label, prompt, outputDirectory and explicit inputFiles for parent files. Use status with the same batch_key to collect drafts. For append_inputs copy batch_key and child_id. Only pass parent workspace files in input_files. Use scene_evidence for authorized captures. For S3 gaps use action=deficits with run and its saved plan_path. For full instructions, use ' + schemaToolName + '.';
    const fields = result.parameters.properties?.tasks?.items?.properties;
    for (const [key, property] of Object.entries(fields || {})) {
      if (key !== 'inputFiles' && key !== 'outputDirectory') fields[key] = compactProperty(property);
    }
    return result;
  }
  if (!schema.name.startsWith('benchforge_') || schema.deferLoading || !schema.parameters.properties ||
      JSON.stringify(schema.parameters).length < 1600) return schema;
  const {type, properties, required, additionalProperties} = schema.parameters;
  return {...schema, description: schema.description + ' For full arguments, use ' + schemaToolName + '.',
    parameters: {type, properties: Object.fromEntries(Object.entries(properties)
      .map(([name, parameter]) => [name, compactProperty(parameter)])),
    ...(required === undefined ? {} : {required}),
    ...(typeof additionalProperties === 'boolean' ? {additionalProperties} : {})}};
}

// The registry checks admission for each step. Cache only a definition's
// projection, never availability, user results or mutable tool executions.
const projections = new WeakMap();

export function toolProjection(definition) {
  const entry = projections.get(definition);
  if (entry && entry.source.name === definition.name &&
      entry.source.description === definition.description &&
      entry.source.deferLoading === (definition.deferLoading || undefined) &&
      isDeepStrictEqual(entry.source.parameters, definition.parameters)) return entry;
  const source = projectToolSchema(definition, true);
  const full = fullToolSchema(source);
  const projection = {source, full, compact: compactToolSchema(full)};
  projections.set(definition, projection);
  return projection;
}

/** Return the exact full schema from the calling agent's native execution set. */
export function registerToolSchema(ctx) {
  const definition = defineTool({
    name: schemaToolName,
    description: 'Read the complete arguments and usage of a BenchForge tool by its exact name.',
    parameters: {name: {type: 'string', required: true}},
    output: {
      schema: {type: 'object', additionalProperties: true},
      render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}],
    },
    execute: ({name}, exec) => {
      const resolved = resolveToolName(ctx.tools, {...exec, name});
      const tool = ctx.tools.executable(resolved, exec.agent, exec.toolSet);
      if (!tool?.name.startsWith('benchforge_')) return {error: 'Unknown BenchForge tool in this session.', name};
      // Projection is bound to the admitted definition, including schema changes.
      return structuredClone(toolProjection(tool).full);
    },
  });
  ctx.tools.register(definition);
}
