import test from 'node:test';
import assert from 'node:assert/strict';
import {readAssessmentTemplate, readTaskTemplates} from './resources.mjs';

test('production inputs use the bundled English assessment and task templates', async () => {
  const plan = await readAssessmentTemplate();
  const tasks = await readTaskTemplates();
  assert.ok(plan.scene_authoring.scene_brief.name);
  assert.ok(Object.keys(tasks).length);
  assert.doesNotMatch(JSON.stringify([plan, tasks]), /\p{Script=Han}/u);
  plan.scene_authoring.scene_brief.name = '';
  assert.ok((await readAssessmentTemplate()).scene_authoring.scene_brief.name);
});
