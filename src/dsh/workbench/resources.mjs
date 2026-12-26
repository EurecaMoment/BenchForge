import assessmentTemplate from '../../capabilities/benchmark_design/resources/assessment_template.json' with {type: 'json'};
import taskTemplates from '../../capabilities/task_catalog/resources/benchmark_templates.json' with {type: 'json'};
import {qualifyToolNames} from '../tools/benchmark/names.mjs';
import {stageContract} from '../production/stages.mjs';

/** Load the static task template directory used by the workbench. */
export async function readTaskTemplates() {
  return structuredClone(taskTemplates);
}

/** Load evaluation plan templates, supplement stage contracts, and normalize tool name references within them. */
export async function readAssessmentTemplate() {
  const template = structuredClone(assessmentTemplate);
  return {...template, stage_contract: stageContract,
    instructions: qualifyToolNames(template.instructions), scene_binding: qualifyToolNames(template.scene_binding)};
}
