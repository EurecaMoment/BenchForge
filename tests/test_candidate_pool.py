"""Bounded reserve capture never relaxes the frozen formal S3 quota."""
import json
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from pipelines.benchmark.design.candidate_supply import shard_candidate_supply
from pipelines.benchmark.execution.candidate_pool import (
    candidate_bindings, collection_attempt, record_candidate_attempt, retain_verified_progress,
)
from tests import test_collection_stage_separation


class CandidateSupplyTests(TestCase):
    def test_capture_alias_survives_merge_but_local_files_stay_bound(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.candidate_pool import _candidate_line
        from capabilities.dataset_authoring.evidence_contract import capture_observation

        with TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / 'accepted'
            name = 'capture/view_2.png'
            (source / 'capture').mkdir(parents=True)
            (source / name).write_bytes(b'accepted')
            receipt = {'source_directory': str(source), 'artifacts': [str(source / name)]}
            line = json.dumps({'media': [name], 'assets': [name], 's3_provenance': {
                'task_id': 'scene', 'revision': 1, 'view_index': 2}})
            merged = json.loads(_candidate_line(line, base))
            self.assertEqual(merged['assets'], [str(base / name)])
            self.assertEqual(merged['media'], [name])
            self.assertEqual(capture_observation(merged, base, receipt)['media'], [str(source / name)])
            with self.assertRaises(ValueError):
                capture_observation(merged, base, {**receipt, 'artifacts': []})
            (base / 'capture').mkdir()
            (base / name).write_bytes(b'other file')
            self.assertEqual(json.loads(_candidate_line(line, base))['media'], [str(base / name)])


    def test_new_binding_after_no_gain_uses_the_reserve_once(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.candidate_pool import route_candidate_revision
        from storage.file_versions import file_version

        policy = dict(lane='primary', auto_reserve=True, fallback_candidates=3)
        with TemporaryDirectory() as directory:
            old, new = [Path(directory) / name for name in ('old.jsonl', 'new.jsonl')]
            old.write_text('{}')
            new.write_text('{"view_index": 0}')
            previous = dict(stopped=True, lane='primary', input=[str(old), file_version(old)], scenes=[])
            self.assertIs(route_candidate_revision('s', policy, previous, str(old)), policy)
            fallback = route_candidate_revision('s', policy, previous, str(new))
            self.assertEqual(fallback['lane'], 'fallback')
            result, current = collection_attempt({'evidence': str(new), 'scene_sources': []},
                                                 fallback, previous, {'items': 0})
            self.assertIsNone(result)
            self.assertEqual(current['input'][0], str(new))
            self.assertEqual(policy['lane'], 'primary')
            with self.assertRaisesRegex(ValueError, 'not validated'):
                route_candidate_revision('s', policy, {**current, 'stopped': True}, str(old))
            with self.assertRaisesRegex(ValueError, 'candidate_fallback_by_step'):
                route_candidate_revision('s', dict(policy, auto_reserve=False), previous, str(new))

    def test_repair_examples_distinguish_fields_without_echoing_private_details(self):
        from pipelines.benchmark.execution.recovery_tasks import _candidate_findings, correction_samples

        reasons = ['Observation provenance requires task_id and revision, which must be a nonnegative integer',
                   'Capture index media must be a list of file paths',
                   'private oracle answer and local path']
        diagnostics = [{'record': i, 'check': 'collected_observation', 'issue': reason}
                       for i, reason in enumerate(reasons, 1)]
        samples = correction_samples(_candidate_findings({'candidate_pool': {'diagnostics': diagnostics}}))
        self.assertEqual([item.get('field') for item in samples], ['provenance', 'media', None])
        self.assertNotIn('private oracle', str(samples))
        self.assertEqual([item['record'] for item in samples], [1, 2, 3])

    def test_static_references_expand_to_one_observation_per_entry(self):
        from tempfile import TemporaryDirectory
        from pipelines.benchmark.execution.runner import step_evidence_bindings

        step = {'id': 'capture', 'uses': 'collection.validate', 'arguments': {
            'validation_contract': 'benchforge.observation-collection/v1', 'evidence_template': 'pair'}}
        plan = {'steps': [step], 'assessment': True}
        source = {'task_id': 'scene', 'revision': 0}
        selection = {**source, 'view_indices': [2, 0]}
        with TemporaryDirectory() as root:
            def bind(refs):
                supplied = {'evidence_by_step': {'capture': refs}}
                result = step_evidence_bindings(plan, {'steps': {}}, supplied, {}, root, None, source_policy={})
                return list(map(json.loads, Path(result['evidence_by_step']['capture']).read_text().splitlines()))

            pair, single = bind([selection, {**source, 'view_index': 1}, {**selection, 'split': 'external'}])
            self.assertEqual(pair, {'template_id': 'pair', 'provenance': source, 'view_indices': [2, 0]})
            self.assertEqual(single['view_indices'], [1])
            for change in ({'unrecognized': 'value'}, {'revision': False}, {'view_indices': [0, 0]}, {'answer': 2}, {'view_index': 3},
                           {'view_indices': []}, {'view_indices': [False]}, {'task_id': ''}):
                with self.assertRaises(ValueError):
                    bind([{**selection, **change}])
            step['question_group_ids'] = ['group']
            with self.assertRaises(ValueError):
                bind([selection])

    @patch('capabilities.dataset_authoring.native_questions.probe_static_instance')
    def test_seed_uses_only_complete_accepted_static_views_and_preserves_explicit_work(self, probe):
        from pipelines.benchmark.execution.candidate_pool import accepted_view_batch

        tid = 'C14-T01'
        step = {'id': 'capture', 'uses': 'collection.validate'}
        sources = [{'task_id': name, 'revision': 2} for name in ('first', 'second')]
        args = {'evidence_template': tid, 'scene_sources': sources,
                'validation_contract': 'benchforge.observation-collection/v1'}
        policy = {'template_id': tid, 'required': 2, 'primary_candidates': 3, 'auto_reserve': True}
        contract = {'id': tid, 'protocol': {'interaction_required': False}}
        env = {'inputs': {}, '_assessment': {'annotations': {}}, '_template_replay_contracts': {tid: contract}}
        receipts = Mock()
        receipts.require.return_value = [
            {**scene, 'source_directory': '/scene', 'artifacts': [
                '/scene/capture/view_' + name for name in
                ('4.png', '4.json', '1.png', '1.json', '0.png', '0-labels.json', '1-mask.png')]}
            for scene in sources]

        def collect():
            return accepted_view_batch(step, args, policy, env, receipts)

        self.assertEqual(collect(), [{**sources[0], 'view_index': 1}, {**sources[1], 'view_index': 1},
                                     {**sources[0], 'view_index': 4}])
        receipts.require.assert_called_once_with(sources)
        self.assertEqual(probe.call_count, 3)
        receipts.require.reset_mock()
        for scope, name, value in [(args, 'evidence', 'explicit.jsonl'), (env['inputs'], 'evidence', 'user.jsonl'),
                                   (step, 'question_group_ids', ['one']),
                                   (contract['protocol'], 'history_access_required', True),
                                   (env['_assessment']['annotations'], 'require_native_episode', True)]:
            scope[name] = value
            self.assertEqual(collect(), [])
            del scope[name]
        receipts.require.assert_not_called()
        policy.update(required=5, primary_candidates=6)
        self.assertEqual(collect(), [])

    def test_automatic_static_drafts_skip_unusable_views_before_reserving(self):
        from capabilities.task_catalog.execution_support import NATIVE_QUESTION_TEMPLATES, STATIC_RGB_SOURCES
        from pipelines.benchmark.execution.candidate_pool import accepted_view_batch

        origin = {'task_id': 'accepted', 'revision': 1}
        receipts = Mock()
        receipts.require.return_value = [{**origin, 'source_directory': '/scene', 'artifacts': [
            f'/scene/capture/view_{index}.{suffix}' for index in range(3) for suffix in ('png', 'json')]}]
        for tid in sorted(STATIC_RGB_SOURCES & NATIVE_QUESTION_TEMPLATES):
            with self.subTest(template=tid), patch(
                    'capabilities.dataset_authoring.native_questions.probe_static_instance',
                    side_effect=[ValueError('Insufficient visible objects'), None, None]) as probe:
                step = {'id': 'capture', 'uses': 'collection.validate'}
                args = {'evidence_template': tid, 'scene_sources': [origin],
                        'validation_contract': 'benchforge.observation-collection/v1'}
                policy = {'template_id': tid, 'required': 2, 'primary_candidates': 2, 'auto_reserve': True}
                contract = {'id': tid, 'protocol': {'interaction_required': False}}
                env = {'inputs': {}, '_assessment': {}, '_template_replay_contracts': {tid: contract}}
                proposed = set()
                batch = accepted_view_batch(step, args, policy, env, receipts, proposed=proposed)
                self.assertEqual([row['view_index'] for row in batch], [1, 2])
                self.assertEqual(probe.call_count, 3)
                self.assertEqual(len(proposed), 2)

    def test_new_plan_separates_exact_delivery_from_reserved_candidates(self):
        steps = [
            {'id': 'collection_1', 'uses': 'collection.validate', 'question_group_count': 50,
             'arguments': {'validation_contract': 'benchforge.observation-collection/v1',
                           'evidence_template': 'C15-T01'}},
            {'id': 'other', 'uses': 'collection.validate',
             'arguments': {'validation_contract': 'benchforge.collection-validation/v2'}},
        ]
        supply = shard_candidate_supply(steps, [{'template_ids': ['C15-T01'], 'count': 50}])
        self.assertEqual(supply['collection_1']['required'], 50)
        self.assertEqual(supply['collection_1']['primary_candidates'], 68)
        self.assertEqual(supply['collection_1']['fallback_candidates'], 18)
        self.assertNotIn('other', supply)

    def test_candidate_ledgers_are_routed_and_never_replace_completed_work(self):
        plan = {'assessment': True, 'inputs': {'selections': [{'template_ids': ['C43-T01'], 'count': 2}]},
                'steps': [{'id': 'collection_1', 'uses': 'collection.validate',
                           'arguments': {'validation_contract': 'benchforge.observation-collection/v1',
                                         'evidence_template': 'C43-T01'}}]}
        bindings = {'candidate_evidence_by_step': {'collection_1': 'primary.jsonl'}}
        policy = candidate_bindings(plan, bindings)
        self.assertEqual(bindings, {'evidence_by_step': {'collection_1': 'primary.jsonl'}})
        self.assertEqual(policy['collection_1']['lane'], 'primary')
        incremental = {'evidence_by_step': {'collection_1': ['second.jsonl']}}
        prior = {'collection_1': {'lane': 'fallback'}}
        self.assertEqual(candidate_bindings(plan, incremental, prior)['collection_1']['lane'], 'fallback')

    def test_candidate_batch_stops_when_the_same_receipt_is_retried(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'batch.jsonl'
            ledger.write_text('{}\\n')
            policy = {'lane': 'primary', 'max_batches_without_gain': 2}
            arguments = {'evidence': str(ledger), 'scene_sources': [{'task_id': 'scene', 'revision': 0}]}
            first, receipt = collection_attempt(arguments, policy, None, None)
            self.assertIsNone(first)
            successful = {'state': 'needs_evidence', 'items': 1, 'instance_coverage': {}, 'candidate_pool': {}}
            updated = record_candidate_attempt(successful, policy, receipt)
            unchanged, prior = collection_attempt(arguments, policy, updated, successful)
            self.assertEqual(unchanged, successful)
            ledger.write_text('{\"different\":true}\\n')
            changed, prior = collection_attempt(arguments, policy, prior, successful)
            self.assertIsNone(changed)


    def test_oversized_ledger_can_be_corrected_without_consuming_capture_attempts(self):
        import tempfile

        policy = {'lane': 'fallback', 'max_batches_without_gain': 2}
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'batch.jsonl'
            arguments = {'evidence': str(ledger), 'scene_sources': []}
            receipt = result = None
            for count in (24, 16):
                ledger.write_text('{}\n' * count)
                cached, receipt = collection_attempt(arguments, policy, receipt, result)
                self.assertIsNone(cached)
                result = {'state': 'needs_evidence', 'items': 0,
                          'candidate_pool': {'limit': 12, 'submitted': count}}
                receipt = record_candidate_attempt(result, policy, receipt)
                self.assertEqual(result['candidate_pool']['without_gain'], 0)
                self.assertFalse(receipt['stopped'])
            legacy_stopped = {**receipt, 'stopped': True, 'without_gain': 2}
            ledger.write_text('{}\n' * 12)
            cached, receipt = collection_attempt(arguments, policy, legacy_stopped, result)
            self.assertIsNone(cached)
            self.assertFalse(receipt['stopped'])
            self.assertEqual(receipt['without_gain'], 0)


class CandidateAdmissionTests(TestCase):
    def setUp(self):
        self.case = test_collection_stage_separation.CollectionStageSeparationTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_bad_and_duplicate_candidates_do_not_block_a_qualified_exact_delivery(self):
        good = self.case.observation()
        invalid = deepcopy(good)
        invalid['provenance'].pop('revision')
        self.case.fixture.environment['_candidate_pool'] = {
            'lane': 'primary', 'primary_candidates': 5, 'fallback_candidates': 2,
        }
        receipt = self.case.fixture.collect([invalid, good, deepcopy(good)])
        self.assertEqual((receipt['state'], receipt['items'], receipt['required_items']),
                         ('completed', 1, 1))
        self.assertEqual(receipt['candidate_pool']['rejected'], 2)
        rows = [json.loads(line) for line in Path(receipt['evidence']).read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['provenance']['task_id'], good['provenance']['task_id'])

    def test_candidate_pool_does_not_reduce_shortfall_or_hide_invalid_only_inputs(self):
        bad = self.case.observation()
        bad['provenance'].pop('revision')
        self.case.fixture.environment['_candidate_pool'] = {
            'lane': 'primary', 'primary_candidates': 5, 'fallback_candidates': 2,
        }
        receipt = self.case.fixture.collect([bad])
        self.assertEqual((receipt['state'], receipt['items'], receipt['shortfall']['C43-T01']),
                         ('needs_evidence', 0, 1))
        self.assertEqual(receipt['candidate_pool']['rejected'], 1)

    def test_bad_handoff_keeps_only_revalidated_partial_coverage(self):
        from unittest.mock import Mock
        from storage.file_versions import file_version

        fixture = self.case.fixture
        fixture.environment['inputs']['selections'][0]['count'] = 2
        prior = fixture.collect([self.case.observation()])
        self.assertEqual((prior['state'], prior['items']), ('needs_evidence', 1))
        old = Path(prior['evidence'])
        retained = old.with_name('accepted.jsonl')
        old.rename(retained)
        prior.update(submitted_evidence=str(retained), evidence=str(retained),
                     evidence_version=file_version(retained))
        policy = {'lane': 'primary', 'primary_candidates': 3, 'fallback_candidates': 1,
                  'max_batches_without_gain': 2}
        fixture.environment['_candidate_pool'] = policy
        bad = self.case.observation()
        bad['provenance'].pop('revision')
        rejected = fixture.collect([bad])
        check = Mock(return_value=prior)
        kept = retain_verified_progress(prior, rejected, check)
        check.assert_called_once_with(str(retained))
        self.assertEqual((kept['items'], kept['shortfall'], kept['submitted_evidence']),
                         (1, {'C43-T01': 1}, str(retained)))
        self.assertEqual(kept['candidate_pool']['diagnostics'], rejected['candidate_pool']['diagnostics'])
        self.assertEqual(kept['candidate_pool']['attempted_items'], 0)
        self.assertEqual(kept['candidate_pool']['attempted_evidence'], str(old))
        self.assertEqual(kept['candidate_pool']['rejected'], 1)
        self.assertTrue(kept['candidate_pool']['retained_previous'])
        receipt = record_candidate_attempt(kept, policy, {'best': 1})
        self.assertEqual(receipt['without_gain'], 1)
        for other in (rejected, {**prior, 'required_items': 3}, {**prior, 'state': 'completed'}):
            self.assertIs(retain_verified_progress(prior, rejected, Mock(return_value=other)), rejected)
        self.assertIs(retain_verified_progress(prior, rejected, Mock(side_effect=PermissionError)), rejected)
        retained.write_text('{}')
        self.assertIs(retain_verified_progress(prior, rejected, self.fail), rejected)

    def test_revised_partial_drafts_revalidate_rows_without_stale_rejections(self):
        from storage.artifacts import jsonl, rows
        from storage.file_versions import file_version
        from pipelines.benchmark.execution.candidate_pool import merge_candidate_ledgers

        workspace = self.case.fixture.workspace
        source = workspace / 'draft.jsonl'
        correction = workspace / 'new.jsonl'
        jsonl(source, [{'old': True}])
        prior = {'stage': 'S3', 'state': 'needs_evidence', 'evidence': str(source),
                 'submitted_evidence': str(source), 'evidence_version': file_version(source),
                 'candidate_pool': {'diagnostics': [{'record': 1}]}}
        jsonl(source, [{'corrected': True}, {'appended': True}])
        jsonl(correction, [{'appended': True}])
        for path in (source, correction):
            merged = merge_candidate_ledgers(workspace, [path], str(source), prior, {})
            self.assertNotEqual(merged, source)
            self.assertEqual(list(rows(merged)), [{'corrected': True}, {'appended': True}])
        for frozen in ({**prior, 'state': 'completed'}, {**prior, 'collection_revision': 'locked'}):
            with self.assertRaisesRegex(ValueError, 'Ledger version changed'):
                merge_candidate_ledgers(workspace, [source], str(source), frozen, {})
        source.unlink()
        recovered = merge_candidate_ledgers(workspace, [correction], str(source), prior, {})
        self.assertEqual(list(rows(recovered)), [{'appended': True}])

    def test_incremental_shards_keep_previous_rows_and_validate_the_merged_candidates(self):
        from unittest.mock import patch
        from capabilities.scene_library.acceptance import accepted_scenes
        from pipelines.benchmark.execution.runner import step_evidence_bindings, validate_collection_step
        from service_access.access_scope import access_context
        from storage.artifacts import jsonl, rows

        fixture = self.case.fixture
        step = {'id': 'collect', 'uses': 'collection.validate', 'arguments': {
            'validation_contract': 'benchforge.observation-collection/v1', 'evidence_template': 'C43-T01'}}
        plan = {'assessment': True, 'inputs': fixture.environment['inputs'], 'steps': [step]}
        old = fixture.workspace / 'first.jsonl'
        directory = fixture.workspace / 'worker'
        directory.mkdir()
        second, third = directory / 'second.jsonl', directory / 'third.jsonl'
        bad = self.case.observation()
        bad['provenance'].pop('revision')
        good = self.case.observation()
        jsonl(old, [bad])
        (directory / fixture.copy.name).write_bytes(fixture.copy.read_bytes())
        jsonl(second, [good])
        jsonl(third, [{**good, 'split': 'external', 'provenance': {**good['provenance'], 'partition': 'other'}}])
        saved = {'evidence_by_step': {'collect': str(old), 'sibling': 'untouched.jsonl'}}
        bindings = {'evidence_by_step': {'collect': ['worker/second.jsonl', str(third)]}}
        policy = candidate_bindings(plan, bindings)['collect']
        with access_context(fixture.owner), patch('capabilities.scene_library.acceptance.task_access',
                                                 return_value=fixture.owner):
            def bind(state, previous):
                return step_evidence_bindings(plan, state, bindings, previous, fixture.workspace, None,
                                              source_policy={})

            merged = bind({'steps': {}}, saved)
            self.assertEqual(merged['evidence_by_step']['sibling'], 'untouched.jsonl')
            ledger = merged['evidence_by_step']['collect']
            merged_rows = list(rows(ledger))
            self.assertEqual(len(merged_rows), 2)
            self.assertNotIn('split', merged_rows[1])
            self.assertNotIn('partition', merged_rows[1]['provenance'])
            self.assertEqual(merged_rows[1]['media'], [str(directory / fixture.copy.name)])
            self.assertEqual(bind({'steps': {}}, merged), merged)
            result = validate_collection_step(step, {**step['arguments'], 'evidence': ledger,
                'scene_sources': [fixture.scene_ref]}, fixture.root / 'run',
                {**fixture.environment, '_candidate_pool': policy, '_workspace': fixture.workspace},
                lambda route, args, config: accepted_scenes(fixture.store, args['scene_sources']))
            self.assertEqual((result['state'], result['items'], result['candidate_pool']['rejected']),
                             ('completed', 1, 1))
            with self.assertRaisesRegex(ValueError, 'formal receipt is complete'):
                bind({'steps': {'collect': {'state': 'completed'}}}, merged)
            outside = fixture.root / 'outside.jsonl'
            outside.write_text('{}')
            bindings['evidence_by_step']['collect'] = [str(outside)]
            with self.assertRaises((ValueError, PermissionError)):
                bind({'steps': {}}, merged)

    def test_candidate_limit_prevents_unbounded_review(self):
        good = self.case.observation()
        self.case.fixture.environment['_candidate_pool'] = {
            'lane': 'primary', 'primary_candidates': 1, 'fallback_candidates': 1,
        }
        receipt = self.case.fixture.collect([good, deepcopy(good)])
        self.assertEqual(receipt['state'], 'needs_evidence')
        self.assertEqual(receipt['candidate_pool']['limit'], 1)
        self.assertEqual(receipt['candidate_pool']['submitted'], 2)
