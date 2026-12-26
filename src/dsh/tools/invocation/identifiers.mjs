import {toolName} from '../benchmark/names.mjs';
import names from '../../../capabilities/benchmark_design/resources/tool-names.json' with {type: 'json'};

/** Exact compatibility spellings only. The registry still decides admission. */
/** Uniformly remove optional BenchForge prefixes for business operation matching. */
export function canonicalToolName(name) {
  if (Object.hasOwn(names, name)) return toolName(name);
  return name.replace(/^benchmarkforge_/, 'benchforge_');
}

/** Resolve requested names within tools visible to the current Agent, supporting qualified names and existing native names. */
export function resolveToolName(tools, input) {
  const {name, agent, toolSet} = input;
  if (tools.executable(name, agent, toolSet)) return name;
  const canonical = canonicalToolName(name);
  return canonical !== name && tools.executable(canonical, agent, toolSet) ? canonical : name;
}
