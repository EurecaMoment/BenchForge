import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.task_catalog.allocation import counts_for
from pipelines.benchmark.design.production_allocation import step_allocations
from pipelines.benchmark.execution.delivery_contract import verify_delivery, verify_difficulty
from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.execution.runner import run


class DeliveryAllocationTests(unittest.TestCase):
    # Establish fixtures for planning, production, and packaging steps for actual delivery quota verification.
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    # Verify that production shards fully cover the planned quota and that each shard is packaged.
    def test_shards_must_cover_plan_and_each_be_packaged(self):
        selection = [{"template_ids": ["C01-T01"], "count": 2}]
        steps = [
            {"id": "one", "uses": "templates.produce", "arguments": {"selections": selection[:]}},
            {"id": "pack", "uses": "data.package", "arguments": {"dataset": "$one.dataset"}},
        ]
        self.assertEqual(step_allocations(steps, selection)["one"], dict(counts_for(selection)))
        steps[0]["arguments"]["selections"] = [{"template_ids": ["C01-T01"], "count": 1}]
        with self.assertRaisesRegex(ValueError, "exact"):
            step_allocations(steps, selection)
        steps += [
            {"id": "two", "uses": "templates.produce", "arguments": steps[0]["arguments"]},
            {"id": "pack_two", "uses": "data.package", "arguments": {"dataset": "$two.dataset"}},
        ]
        self.assertEqual(len(step_allocations(steps, selection)), 2)

    def test_instance_quotas_accept_declared_observation_identity(self):
        from capabilities.task_catalog.allocation import instance_quotas

        quota = {'layouts': 1, 'instances': 2, 'max_items_per_instance': 1,
                 'instance_kind': 'observation'}
        selections = [{'template_ids': ['C01-T01'], 'count': 2, 'instance_quota': quota}]
        self.assertEqual(instance_quotas(selections)['C01-T01']['instance_kind'], 'observation')
        quota['instance_kind'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'instance_kind'):
            instance_quotas(selections)

    def test_plan_checks_static_supply_against_the_item_cap(self):
        from pipelines.benchmark.design.planner import _validate_instance_supply

        template = {'id': 'T', 'protocol': {'interaction_required': False}}
        quota = {'items': 8, 'instances': 2, 'layouts': 1, 'max_items_per_instance': 2,
                 'conditions': {}}
        scenes = {'target_scene_count': 3}
        with self.assertRaisesRegex(ValueError, '4 independent states exceed the planned 3'):
            _validate_instance_supply({'T': quota}, scenes, [template], {'T': template})
        _validate_instance_supply({'T': quota}, {'target_scene_count': 4}, [template], {'T': template})
        _validate_instance_supply({'T': {**quota, 'instance_kind': 'observation'}},
                                  scenes, [template], {'T': template})

    def test_match_instance_supply_prioritizes_coverage_over_ledger_order(self):
        from capabilities.task_catalog.allocation import coverage_ready, instance_progress, instance_quotas, match_instances

        selections = [{'template_ids': ['T'], 'count': 3, 'instance_quota': {
            'layouts': 2, 'instances': 2, 'max_items_per_instance': 2, 'conditions': {'multi_view': 1}}}]
        quota = instance_quotas(selections)
        observations = [{'layout': layout, 'instance': source, 'conditions': conditions}
                        for layout, source, conditions in [
                            ('A', 'A1', []), ('A', 'A1', []), ('A', 'A1', []),
                            ('B', 'B1', ['multi_view'])]]
        picked = match_instances(quota['T'], observations)
        self.assertEqual(picked, [0, 1, 3])
        self.assertTrue(coverage_ready(instance_progress(quota, {'T': [observations[i] for i in picked]})))
        self.assertEqual(instance_quotas([{'template_ids': ['T'], 'count': 3}]), {})

    def test_match_instance_supply_recovers_when_greedy_conflicts_with_layout_quota(self):
        from capabilities.task_catalog.allocation import coverage_ready, instance_progress, match_instances

        quota = {'items': 2, 'layouts': 2, 'instances': 2, 'max_items_per_instance': 1,
                 'conditions': {'multi_view': 1, 'native_motion': 1, 'interactive': 1}}
        observations = [
            {'layout': 'A', 'instance': 'A1', 'conditions': ['multi_view']},
            {'layout': 'A', 'instance': 'A2', 'conditions': ['native_motion', 'interactive']},
            {'layout': 'B', 'instance': 'B1', 'conditions': []},
            {'layout': 'B', 'instance': 'B2', 'conditions': ['native_motion', 'interactive']},
        ]

        picked = match_instances(quota, observations)
        self.assertEqual(picked, [0, 3])
        report = instance_progress({'T': quota}, {'T': [observations[index] for index in picked]})
        self.assertTrue(coverage_ready(report))

    def test_matching_preserves_mandatory_group_slot_in_its_coverage_fallback(self):
        from capabilities.task_catalog.allocation import match_instances

        quota = {'items': 3, 'layouts': 3, 'instances': 3, 'max_items_per_instance': 1,
                 'conditions': {'multi_view': 1, 'native_motion': 1, 'interactive': 1}}
        observations = [
            {'layout': 'A', 'instance': 'A1', 'conditions': ['multi_view']},
            {'layout': 'A', 'instance': 'A2', 'conditions': ['native_motion', 'interactive']},
            {'layout': 'B', 'instance': 'B1', 'conditions': []},
            {'layout': 'B', 'instance': 'B2', 'conditions': ['native_motion', 'interactive']},
            {'layout': 'C', 'instance': 'C1', 'conditions': []},
        ]
        self.assertEqual(match_instances(quota, observations, required=[4]), [0, 3, 4])

    def test_instance_progress_reports_capped_item_shortage(self):
        from capabilities.task_catalog.allocation import coverage_ready, instance_progress

        quota = {'items': 4, 'layouts': 1, 'instances': 1, 'max_items_per_instance': 2, 'conditions': {}}
        row = {'layout': 'room', 'instance': 'state', 'conditions': []}
        report = instance_progress({'T': quota}, {'T': [row, row]})
        self.assertEqual(report['T']['eligible_slots'], 2)
        self.assertEqual(report['T']['missing_items'], 2)
        self.assertEqual(report['T']['minimum_additional_instances'], 1)
        self.assertFalse(coverage_ready(report))

    def test_multi_view_requires_distinct_certified_camera_poses(self):
        from capabilities.dataset_authoring.collection_recovery import certified_instance

        def pose(x):
            return [[1, 0, 0, x], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]

        refs = [{'batch_id': 'batch', 'job_id': job, 'view_id': 'view_0'} for job in ('one', 'two')]
        frames = [{**ref, 'frame': {'camera_world': pose(0)}} for ref in refs]
        receipt = {'layout_id': 'room', 'retained_frames': frames}
        record = {'media': ['one.png', 'two.png'], 'provenance': {'retained_frames': refs}}
        options = {'trajectory': False, 'interactive': False, 'cache': {}, 'base': self.root}
        self.assertEqual(certified_instance(receipt, record, None, **options)['conditions'], [])
        frames[1]['frame']['camera_world'] = pose(1)
        self.assertEqual(certified_instance(receipt, record, None, **options)['conditions'], ['multi_view'])

        artifact = self.root / 'accepted.json'
        artifact.write_text(json.dumps({'camera': {'matrix_layout': 'usd_row_vectors',
                                                    'T_world_camera_usd': list(zip(*pose(2)))}}))
        record['media'][1] = 'accepted.png'
        record['provenance']['retained_frames'][1] = None
        receipt['artifacts'] = [str(artifact)]
        self.assertEqual(certified_instance(receipt, record, None, **options)['conditions'], ['multi_view'])

    def test_balanced_independent_packages_keep_every_slot(self):
        from pipelines.benchmark.design.production_allocation import step_allocations
        from pipelines.benchmark.execution.delivery_contract import streaming_template_ids

        recipe = [
            {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
            {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
        ]
        for count in (40, 41, 81, 200):
            selections = [{'template_ids': ['C01-T01'], 'count': count}]
            steps = complete_production_steps(recipe, selections)
            sizes = [part['C01-T01'] for part in step_allocations(steps, selections).values()]
            self.assertEqual(sum(sizes), count)
            self.assertLessEqual(max(sizes), 40)
            self.assertLessEqual(max(sizes) - min(sizes), 1)
            if count > 40:
                self.assertEqual(streaming_template_ids({'steps': steps}), {'C01-T01'})
                shards = [s for s in steps if s['uses'] == 'templates.produce']
                self.assertEqual([s['question_group_slot_start'] for s in shards],
                                 [sum(sizes[:i]) for i in range(len(shards))])
            coupled = complete_production_steps(recipe, selections, coupled_templates={'C01-T01'})
            self.assertEqual(len(step_allocations(coupled, selections)), 1)

    def test_ready_shard_advances_while_another_waits_and_reuses_frozen_receipt(self):
        selections = [{'template_ids': [tid], 'count': 1, 'instance_quota': {
            'layouts': 1, 'instances': 1, 'max_items_per_instance': 1}}
            for tid in ('C01-T01', 'C01-T02')]
        steps = complete_production_steps([
            {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
            {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
        ], selections)
        evidence = self.root / 'submitted.jsonl'
        evidence.write_text('{}')
        frozen = self.root / 'frozen.jsonl'
        frozen.write_text('{}')
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps({'steps': steps, 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                                    'inputs': {'selections': selections, 'evidence': str(evidence), 'scene_sources': []}}))
        args = {'plan': str(plan), 'run': str(self.root / 'run'), '_workspace': str(self.root)}
        calls = []

        def execute(step, arguments, directory, environment, client):
            calls.append(step['id'])
            if step['uses'] == 'scene.acceptance':
                return {'scene_sources': []}
            if step['id'] == 'collection_1':
                return {'state': 'needs_evidence', 'stage': 'S3', 'shortfall': {'C01-T01': 1}}
            if step['id'] == 'collection_2':
                stat = frozen.stat()
                return {'state': 'completed', 'evidence': str(frozen), 'collection_revision': 'frozen',
                        'submitted_evidence': str(evidence), 'evidence_version': [stat.st_size, stat.st_mtime_ns]}
            if step['id'] == 'questions_2':
                self.assertEqual(arguments['evidence'], str(frozen))
                return {'state': 'completed', 'dataset': str(self.root / 'dataset')}
            if step['id'] == 'package_2':
                return {'state': 'completed', 'count': 1}
            self.fail('Unexpected execution: ' + step['id'])

        with patch('pipelines.benchmark.execution.runner.load_policy', return_value={'execution_mode': 'production'}), \
             patch('pipelines.benchmark.execution.runner.execute_step', side_effect=execute):
            result = run(args, self.root)
            self.assertEqual(result['state'], 'needs_evidence')
            self.assertEqual(calls[:1], ['accepted_scenes'])
            self.assertCountEqual(calls[1:3], ['collection_1', 'collection_2'])
            self.assertEqual(calls[3:], ['questions_2', 'package_2'])
            self.assertEqual(result['steps']['questions_2']['state'], 'completed')
            self.assertEqual(result['steps']['package_2']['state'], 'completed')
            revised = self.root / 'resubmitted.jsonl'
            revised.write_text('{}')
            calls.clear()
            result = run({**args, 'bindings': {'evidence': str(revised)}}, self.root)
            self.assertEqual(result['state'], 'needs_evidence')
            self.assertEqual(calls, ['collection_1'])

    # Verify that delivery checks read real entries and do not accept self-reported request counts from production reports.
    def test_delivery_reads_items_instead_of_trusting_producer_report(self):
        (self.root / "questions.jsonl").write_text('{"template_id":"C01-T01"}\n')
        plan = {"inputs": {"selections": [{"template_ids": ["C01-T01"], "count": 2}]}}
        outputs = [{"uses": "data.package", "result": {"dataset": str(self.root), "accepted": 2}}]
        with self.assertRaisesRegex(ValueError, "active S1"):
            verify_delivery(plan, outputs, "S5")

    # Verify that execution stops before question generation if saved plans and run plans are inconsistent.
    def test_mismatched_saved_plan_stops_before_production(self):
        steps = complete_production_steps([
            {"id": "questions", "uses": "templates.produce", "arguments": {
                "evidence": "$inputs.evidence",
                "selections": [{"template_ids": ["C01-T01"], "count": 1}]}},
            {"id": "package", "uses": "data.package", "arguments": {"dataset": "$questions.dataset"}},
        ])
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"steps": steps, "assessment": {"execution": ["S1", "S2", "S3", "S4", "S5"]},
            "inputs": {"selections": [{"template_ids": ["C01-T01"], "count": 2}]}}))
        with patch("pipelines.benchmark.execution.runner.load_policy", return_value={"execution_mode": "production"}), \
             patch("pipelines.benchmark.execution.runner.produce") as producer:
            result = run({"plan": str(plan), "run": str(self.root / "run"), "_workspace": str(self.root)}, self.root)
        self.assertEqual(result["state"], "needs_plan_revision")
        self.assertIn("exact per-template S1 plan", result["error"])
        producer.assert_not_called()


class PlannedDifficultyTests(unittest.TestCase):
    def test_challenge_requires_structural_evidence(self):
        from capabilities.task_catalog.composed_templates import planned_difficulty

        requirement = planned_difficulty([{'template_ids': ['x'], 'difficulty_band': 'Challenge'}])
        with self.assertRaisesRegex(ValueError, 'different admitted template version'):
            planned_difficulty([{'template_ids': ['x'], 'difficulty_band': band} for band in ('Advanced', 'Challenge')])

        profile = {'critical_step_count': 8, 'critical_dependency_depth': 4,
                   'required_reasoning': ['spatial_relation']}
        record = {'template_id': 'x', 'item_id': 'one',
                  'difficulty': {**profile, 'structural_band': 'Challenge',
                                 'verification': 'fixed_operator_program_and_omission_controls'}}
        catalog = {'templates': [{'id': 'x', 'reasoning_contract': {'critical_steps': ['distance']},
                                 'reasoning_profile': profile}]}
        with patch('pipelines.benchmark.execution.delivery_contract.read', return_value=catalog):
            verify_difficulty(Path('.'), [record], requirement)
            record['difficulty']['critical_dependency_depth'] = 2
            with self.assertRaisesRegex(ValueError, 'missing verified Challenge reasoning'):
                verify_difficulty(Path('.'), [record], requirement)
