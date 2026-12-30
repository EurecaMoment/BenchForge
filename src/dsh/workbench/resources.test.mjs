import test from 'node:test';
import assert from 'node:assert/strict';
import {readAssessmentTemplate, readTaskTemplates} from './resources.mjs';

test('production inputs use the bundled English assessment and task templates', async () => {
  const plan = await readAssessmentTemplate();
  const tasks = await readTaskTemplates();
  assert.ok(plan.scene_authoring.scene_brief.name);
  const templates = tasks.tasks.flatMap(task => task.templates);
  assert.equal(templates.length, tasks.meta.template_count);
  assert.ok(templates.every(template => template.title && template.output_kind && template.prompt_template));
  assert.equal(templates.find(template => template.id === 'N23.route').measurement_variant, 'route');
  assert.doesNotMatch(JSON.stringify([plan, tasks]), /\p{Script=Han}/u);
  plan.scene_authoring.scene_brief.name = '';
  assert.ok((await readAssessmentTemplate()).scene_authoring.scene_brief.name);
});
