"""S1 scene supply bounds and the corresponding S3 capacity witness."""
from unittest import TestCase

from capabilities.benchmark_design.requirements import validate_scene_capacity
from pipelines.benchmark.design.supply_solver import solve_supply, supply_slot


class SceneCapacityContractTests(TestCase):
    def test_frozen_scene_cap_conflict_is_detected_before_production(self):
        scenes = {'allow_new_scenes': True, 'selected_scenes': [
            {'task_id': 'a', 'revision': 0}, {'task_id': 'b', 'revision': 0}], 'designs': []}
        counts = {'first': 2, 'second': 2, 'third': 2}
        with self.assertRaisesRegex(ValueError, 'at most 4 items; at least 6'):
            validate_scene_capacity(scenes, {'scene': 2}, {'mode': 'minimum'}, counts)
        validate_scene_capacity(scenes, {'scene_template': 2}, {'mode': 'minimum'}, counts)
        validate_scene_capacity({**scenes, 'designs': [{'id': 'c'}]},
                                {'scene': 2}, {'mode': 'minimum'}, counts)
        validate_scene_capacity(scenes, {'scene': 2}, {'mode': 'best_effort'}, counts)

    def test_scene_revisions_do_not_increase_unique_scene_capacity(self):
        scenes = {'selected_scenes': [{'task_id': 'a', 'revision': 0}, {'task_id': 'a', 'revision': 1}]}
        with self.assertRaisesRegex(ValueError, 'at most 2 items; at least 3'):
            validate_scene_capacity(scenes, {'scene': 2}, {'mode': 'exact'}, {'first': 3})
        with self.assertRaisesRegex(ValueError, 'at most 2 first items'):
            validate_scene_capacity(scenes, {'scene_template': 2}, {'mode': 'exact'}, {'first': 3})

    def test_s3_witness_explains_plan_capacity_even_with_enough_candidates(self):
        counts = {'first': 2, 'second': 2, 'third': 2}
        slots = [supply_slot(tid, {'task_id': name}, name) for tid in counts for name in ('a', 'b')]
        witness = solve_supply({'limits': {'scene': 2}}, slots, counts)
        self.assertEqual(witness['certified_candidates'], 6)
        self.assertEqual(witness['capacity_bottlenecks'], {'scene': 4})
        self.assertEqual(witness['upper_bound'], 4)
        self.assertEqual(witness['solver_status'], 'infeasible_proven')

    def test_closed_s2_shortage_routes_to_plan_revision_without_scanning_candidates(self):
        from pipelines.benchmark.execution.production_stages import validate_collection

        selections = [{'template_ids': ['C01-T01'], 'count': 5}]
        sources = [{'task_id': 'a', 'revision': 0}, {'task_id': 'b', 'revision': 0}]
        env = {'inputs': {'selections': selections}, '_requirement_contract': {
            'limits': {'scene': 2}, 'quantity': {'mode': 'minimum'}},
            'accepted_scenes': {'state': 'completed', 'scenes': sources}}
        result = validate_collection({}, '/unused', env, None)
        self.assertEqual(result['state'], 'needs_plan_revision')
        self.assertIn('at most 4 items; at least 5', result['issue'])
        from pipelines.benchmark.execution.production_stages import closed_scene_supply_conflict
        self.assertIsNone(closed_scene_supply_conflict({**env, '_partial_scene_supply': True}))
        self.assertIsNone(closed_scene_supply_conflict({
            **env, 'accepted_scenes': {'state': 'needs_evidence', 'scenes': sources}}))
        self.assertIsNone(closed_scene_supply_conflict({
            **env, 'accepted_scenes': {'state': 'completed', 'scenes': [
                *sources, {'task_id': 'c', 'revision': 0}]}}))
