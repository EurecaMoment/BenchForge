"""Plan admission and scene admission share declaration and reference contracts."""
from unittest import TestCase
from unittest.mock import patch

from pipelines.benchmark.design.scene_supply import reconcile_scene_supply

from capabilities.benchmark_design.assessment import AssessmentValidationError, validate_assessment
from capabilities.benchmark_design.scene_quotas import scene_plan_issues
from capabilities.scene_authoring.contracts.scene_design import saved_design, validate_geometry_declarations


class ScenePlanContractTests(TestCase):
    # Verify that misplaced exception declarations are identified at S1, rather than treated as undeclared during scene production.
    def test_misplaced_declaration_is_not_silently_approved(self):
        scenes = {'designs': [{'id': 'villa', 'geometry_exceptions': [{'object_ids': ['wall']}]}]}
        with self.assertRaisesRegex(ValueError, r'scenes.designs\[0\].geometry_exceptions is misplaced'):
            validate_geometry_declarations(scenes)

    # Verify that valid top-level declarations remain compatible with in-design metadata of historical copies, not breaking saved production plans.
    def test_canonical_declaration_is_authoritative_over_old_nested_metadata(self):
        declaration = dict(scene_design_id='villa', scene_id='villa', object_ids=['wall'],
                           purpose='Navigation test', reason='Architectural shell',
                           simplifications='Composite walls', retained_constraints='Physical wall clearance',
                           excluded_claims='Photorealistic interior')
        scenes = {'designs': [{'id': 'villa', 'geometry_exceptions': [{'object_ids': ['wall']}]}],
                  'geometry_exceptions': [declaration]}
        self.assertEqual(validate_geometry_declarations(scenes), [declaration])

    # Verify that reference errors provide accurate fields and local fix locations, avoiding misleading the model into rebuilding audited plans.
    def test_reference_error_points_to_program_field_not_plan_recreation(self):
        program = {'provenance': {'sources': [{'kind': 'scene_plan', 'plan': '/saved/plan.json'}]}}
        with self.assertRaisesRegex(ValueError, 'field "path".*do not recreate the plan'):
            saved_design(program)


    def test_tagged_design_does_not_require_a_theme_quota(self):
        design = {'theme_ids': ['places365:318'], 'state_key': 'default'}
        self.assertEqual(scene_plan_issues({'designs': [design]}), [])

    def test_malformed_theme_and_quota_return_field_errors(self):
        issues = scene_plan_issues({'designs': [{'theme_ids': [{}], 'state_key': 'default'}],
                                    'theme_quotas': False})
        self.assertEqual([field for field, _ in issues], ['theme_quotas', 'designs[0].theme_ids'])

    def test_declared_cross_state_recipe_has_planned_scene_sources(self):
        groups = [{'id': 'contrast', 'template_id': 'example', 'members': [
            {'member_id': 'before', 'state_key': 'default'},
            {'member_id': 'after', 'state_key': 'moved', 'answer_relation': 'changed'},
        ]}]
        scenes = {'allow_new_scenes': True, 'designs': [{'id': 'base'}]}
        report = reconcile_scene_supply(scenes, None, question_groups=groups)
        self.assertEqual(report['question_group_plan_gaps'], {'contrast': ['moved']})
        scenes['designs'].append({'id': 'variant', 'state_key': 'moved'})
        report = reconcile_scene_supply(scenes, None, question_groups=groups)
        self.assertNotIn('question_group_plan_gaps', report)

    def test_reuse_does_not_require_authoring_a_duplicate_scene_design(self):
        for selected, designs, blocked in (
            ([{'task_id': 'accepted', 'revision': 1}], [], False),
            ([], [], True),
            ([{'task_id': 'accepted', 'revision': 1}], [{}], True),
        ):
            with self.subTest(selected=selected, designs=designs), self.assertRaises(AssessmentValidationError) as error:
                validate_assessment({'scenes': {'selected_scenes': selected, 'designs': designs}}, [], {})
            self.assertEqual(any('assessment.scenes.designs' in issue for issue in error.exception.issues), blocked)

    def test_reused_question_group_states_must_share_a_layout_and_split(self):
        group = {'id': 'contrast', 'template_id': 'C04-T01', 'members': [
            {'member_id': 'base', 'state_key': 'base'},
            {'member_id': 'contrast', 'state_key': 'moved', 'answer_relation': 'changed'},
        ]}
        def receipt(task, state, layout, split):
            return {'task_id': task, 'revision': 0, 'split': split, 'scene_group_id': layout,
                    'layout_id': layout, 'state_id': f'{layout}:{state}', 'state_key': state,
                    'state_fingerprint': state, 'capture_token': task, 'state': 'accepted',
                    'authority': 'production-service-task-record'}
        baseline = receipt('source-1', 'base', 'layout-a', 'dev')
        for other, complete in (
            (receipt('source-2', 'moved', 'layout-b', 'dev'), False),
            (receipt('source-2', 'moved', 'layout-a', 'test'), False),
            (receipt('source-2', 'moved', 'layout-a', 'dev'), True),
            ({**receipt('source-2', 'moved', 'layout-a', 'dev'), 'state_fingerprint': 'base'}, False),
        ):
            selected = [{key: row[key] for key in ('task_id', 'revision')} for row in (baseline, other)]
            with self.subTest(other=other), patch(
                'pipelines.benchmark.design.scene_supply.read_scene_candidates', return_value=[baseline, other]
            ):
                report = reconcile_scene_supply(
                    {'selected_scenes': selected, 'allow_new_scenes': False}, 'config', question_groups=[group])
            self.assertEqual('question_group_plan_gaps' not in report, complete)

    def test_partition_supply_uses_receipts_and_keeps_only_compatible_scenes(self):
        selected = [{'task_id': 'first', 'revision': 0, 'split': 'test'},
                    {'task_id': 'second', 'revision': 2, 'split': 'test'}]
        receipts = [{'task_id': 'first', 'revision': 0, 'split': 'dev', 'scene_group_id': 'layout-a'},
                    {'task_id': 'second', 'revision': 2, 'split': 'test', 'scene_group_id': 'layout-b'}]
        for allow_new in (False, True):
            with self.subTest(allow_new=allow_new), patch(
                'pipelines.benchmark.design.scene_supply.read_scene_candidates', return_value=receipts
            ):
                scenes = {'selected_scenes': selected, 'allow_new_scenes': allow_new}
                supply, compatible = reconcile_scene_supply(
                    scenes, 'test-config', include_receipts=True, expected_split='test')
                self.assertEqual(supply['verified_selected'], 1)
                self.assertEqual(compatible, receipts[1:])
                self.assertEqual(supply['partition_conflicts'], [
                    {'task_id': 'first', 'revision': 0, 'accepted_split': 'dev', 'planned_split': 'test'}])
                preserved, compatible = reconcile_scene_supply(scenes, 'test-config', include_receipts=True)
                self.assertEqual(compatible, receipts)
                self.assertNotIn('partition_conflicts', preserved)
