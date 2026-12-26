import {defineTool, projectToolSchema} from '@deepseek-ai/dsh-tools';
import {resolveToolName} from './identifiers.mjs';

export const schemaToolName = 'benchforge_tool_schema';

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
  return {
    ...(type === undefined ? {} : {type}),
    ...(choices === undefined ? {} : {enum: choices}),
    ...(constant === undefined ? {} : {const: constant}),
    ...(type === 'array' ? {items: items && !Array.isArray(items) ? compactProperty(items) : {}} : {}),
  };
}

/** Only defer large BenchForge parameter contracts. Keep native tools intact. */
export function compactToolSchema(schema) {
  if (!schema.name.startsWith('benchforge_') || schema.deferLoading || !schema.parameters.properties ||
      JSON.stringify(schema.parameters).length < 1600) return schema;
  const {type, properties, required, additionalProperties} = schema.parameters;
  return {...schema, description: schema.description + ' For full arguments, use ' + schemaToolName + '.',
    parameters: {type, properties: Object.fromEntries(Object.entries(properties)
      .map(([name, parameter]) => [name, compactProperty(parameter)])),
    ...(required === undefined ? {} : {required}),
    ...(typeof additionalProperties === 'boolean' ? {additionalProperties} : {})}};
}

/** Return the exact full schema from the calling agent's native execution set. */
export function registerToolSchema(ctx) {
  ctx.tools.register(defineTool({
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
      return fullToolSchema(tool);
    },
  }));
}
