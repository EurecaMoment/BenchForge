import assessmentTemplate from '../../capabilities/benchmark_design/resources/assessment_template.json' with {type: 'json'};
import taskTemplates from '../../capabilities/task_catalog/resources/benchmark_templates.json' with {type: 'json'};
import {qualifyToolNames} from '../tools/benchmark/names.mjs';
import {stageContract} from '../production/stages.mjs';

/** Load the static task template directory used by the workbench. */
export async function readTaskTemplates() {
  const catalog = structuredClone(taskTemplates);
  for (const task of catalog.tasks) {
    for (const template of task.templates) {
      if (!template.world_program) continue;
      const query = template.world_program.split('.')[1].replaceAll('_', ' ');
      template.task_id = task.id;
      template.title = task.name + ' / ' + query;
      template.measurement_variant = query;
      template.output_kind = 'world_result';
      template.prompt_template = 'Generate ' + query + ' with profile {profile_id}, seed {seed}, difficulty {difficulty}.';
      template.effective_measurement_conditions =
        'Generate the registered ' + task.input_mode + ' input from a frozen profile, seed and difficulty.';
    }
  }
  return catalog;
}

/** Load evaluation plan templates, supplement stage contracts, and normalize tool name references within them. */
export async function readAssessmentTemplate() {
  const template = structuredClone(assessmentTemplate);
  return {...template, stage_contract: stageContract,
    instructions: qualifyToolNames(template.instructions), scene_binding: qualifyToolNames(template.scene_binding)};
}
