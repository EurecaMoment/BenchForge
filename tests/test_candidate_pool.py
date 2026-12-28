"""Bounded reserve capture never relaxes the frozen formal S3 quota."""
import json
from copy import deepcopy
from pathlib import Path
from unittest import TestCase

from pipelines.benchmark.design.candidate_supply import shard_candidate_supply
from pipelines.benchmark.execution.candidate_pool import candidate_bindings, collection_attempt, record_candidate_attempt
from tests.test_collection_stage_separation import CollectionStageSeparationTests


class CandidateSupplyTests(TestCase):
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
        self.case = CollectionStageSeparationTests()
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

    def test_candidate_limit_prevents_unbounded_review(self):
        good = self.case.observation()
        self.case.fixture.environment['_candidate_pool'] = {
            'lane': 'primary', 'primary_candidates': 1, 'fallback_candidates': 1,
        }
        receipt = self.case.fixture.collect([good, deepcopy(good)])
        self.assertEqual(receipt['state'], 'needs_evidence')
        self.assertEqual(receipt['candidate_pool']['limit'], 1)
        self.assertEqual(receipt['candidate_pool']['submitted'], 2)
