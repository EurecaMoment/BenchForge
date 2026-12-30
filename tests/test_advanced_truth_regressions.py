"""Regressions for decimal thresholds, certified reviews, budgets and allocation."""
import copy
from dataclasses import replace
from decimal import Decimal
import json
import random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.spatial.environments import environment
from capabilities.dataset_authoring.spatial.generation import make_item
from capabilities.task_catalog.allocation import match_instances
from capabilities.task_catalog.benchmark import catalog_definitions
from capabilities.task_catalog.registry import profile_templates
from database.access import AccessScope
from pipelines.benchmark.execution import template_review
from service_access.access_scope import TrustedAccess, access_context, decode_ticket, sign_ticket


class AdvancedTruthRegressions(TestCase):
    def test_decimal_absolute_boundaries_and_neighboring_rejections(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
        for index in range(1000):
            truth = Decimal(index) / 1000
            tolerance = Decimal('0.1')
            gold = {'answer': {'value': float(truth), 'unit': 'm'},
                    'tolerance': {'absolute': float(tolerance), 'relative': 0}}
            boundary = {'value': float(truth + tolerance), 'unit': 'm'}
            outside = {'value': float(truth + tolerance + Decimal('0.0000001')), 'unit': 'm'}
            with self.subTest(index=index):
                self.assertTrue(score(gold, boundary, template)['success'])
                self.assertFalse(score(gold, outside, template)['success'])

    def test_relative_decimal_boundary_and_zero_tolerance(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
        gold = {'answer': {'value': .7, 'unit': 'm'},
                'tolerance': {'absolute': 0, 'relative': .1}}
        self.assertTrue(score(gold, {'value': .77, 'unit': 'm'}, template)['success'])
        self.assertFalse(score(gold, {'value': .770001, 'unit': 'm'}, template)['success'])
        gold['tolerance']['relative'] = 0
        self.assertFalse(score(gold, {'value': .700000000001, 'unit': 'm'}, template)['success'])
        gold = {'answer': {'value': 0, 'unit': 'm'},
                'tolerance': {'absolute': 10**60, 'relative': 0}}
        self.assertFalse(score(gold, {'value': 10**60 + 1, 'unit': 'm'}, template)['success'])
        gold = {'answer': {'value': -5e-324, 'unit': 'm'},
                'tolerance': {'absolute': 1e308, 'relative': 0}}
        self.assertFalse(score(gold, {'value': 1e308, 'unit': 'm'}, template)['success'])

    def test_finite_extreme_numeric_answers_publish_strict_json(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
        gold = {'answer': {'value': -1e308, 'unit': 'm'},
                'tolerance': {'absolute': .1, 'relative': 0}}
        result = score(gold, {'value': 1e308, 'unit': 'm'}, template)
        self.assertFalse(result['success'])
        published = json.loads(json.dumps(result, allow_nan=False))
        self.assertEqual(Decimal(str(published['absolute_error'])), Decimal('2e308'))

    def test_extreme_angles_keep_periodic_equivalence_and_finite_diagnostics(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C17-T01')
        gold = {'answer': {'degrees': 1e308}, 'tolerance': {'absolute': .02}}
        equivalent = {'degrees': 1e308 % 360}
        self.assertTrue(score(gold, equivalent, template)['success'])
        actual = score(gold, {'degrees': -1e308}, template)
        self.assertFalse(actual['success'])
        self.assertEqual(actual['absolute_error'], 128.)
        json.dumps(actual, allow_nan=False)

    def test_extreme_vector_error_keeps_wrong_answer_and_serializable_diagnostic(self):
        template = next(row for row in catalog_definitions() if row['id'] == 'C60-T01')
        gold = {'answer': {'vector': [-1e308, 0, 0], 'unit': 'm', 'frame': 'worldXYZ'},
                'tolerance': {'absolute': .02}}
        result = score(gold, {'vector': [1e308, 0, 0], 'unit': 'm', 'frame': 'worldXYZ'}, template)
        self.assertFalse(result['success'])
        json.dumps(result, allow_nan=False)

    def test_extreme_numeric_prediction_does_not_abort_normal_batch_scoring(self):
        from pathlib import Path
        from capabilities.dataset_authoring.answer_contracts import scorer_for
        from capabilities.evaluation.benchmark.protocol_scores import evaluate
        from storage.artifacts import jsonl, rows

        template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
        common = {key: template[key] for key in
                  ('protocol_id', 'output_kind', 'output_schema')}
        common.update(template_id=template['id'], scorer_id=scorer_for(template['output_kind']),
                      tolerance={'absolute': .1, 'relative': 0})
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            jsonl(root / 'authority.jsonl', [
                {**common, 'item_id': 'overflow', 'answer': {'value': -1e308, 'unit': 'm'}},
                {**common, 'item_id': 'normal', 'answer': {'value': .7, 'unit': 'm'}},
            ])
            jsonl(root / 'predictions.jsonl', [
                {'item_id': 'overflow', 'answer': {'value': 1e308, 'unit': 'm'}},
                {'item_id': 'normal', 'answer': {'value': .8, 'unit': 'm'}},
            ])
            result = evaluate({'dataset': str(root), 'predictions': str(root / 'predictions.jsonl')},
                              root / 'scores')
            self.assertEqual(result['per_template'][template['id']]['success_rate'], .5)
            scored = rows(root / 'scores' / 'scores.jsonl')
            self.assertEqual([row['success'] for row in scored], [False, True])

    def test_large_allocation_visits_each_candidate_a_bounded_number_of_times(self):
        class CountedObservations(list):
            visits = 0

            def __getitem__(self, index):
                self.visits += 1
                return super().__getitem__(index)

        size = 400
        observations = CountedObservations(
            {'layout': str(index), 'instance': str(index), 'conditions': []}
            for index in range(size))
        quota = {'items': size, 'layouts': size, 'instances': size,
                 'max_items_per_instance': 1, 'conditions': {}}
        selected = match_instances(quota, observations)
        self.assertEqual(selected, list(range(size)))
        # A repeated full scan performs over 80,000 indexed visits on this input.
        self.assertLess(observations.visits, size * 12)

    def test_delayed_inquiry_replays_every_hidden_hypothesis_within_budget(self):
        template = next(row for row in profile_templates() if row['id'] == 'N26.budget_query.delayed_feedback.v1')
        public, authority = make_item(template, 33001, 2, 'regression')
        self.assertTrue(authority['demonstration']['success'])
        actions = []
        for hidden in range(6):
            env = environment(copy.deepcopy(authority['scene']), 'N26', 'budget_query')
            env.hidden = hidden
            actions.append(env.expert_action())
            while not env.done:
                env.step(env.expert_action())
            self.assertTrue(env.success(), (hidden, env.spent))
            self.assertLessEqual(env.spent, env.budget)
        self.assertTrue(all(action == actions[0] for action in actions))

    def test_inquiry_reuses_a_paid_unconfirmed_observation_within_tighter_budget(self):
        template = next(row for row in profile_templates()
                        if row['id'] == 'N26.budget_query.delayed_feedback.v1')
        _, authority = make_item(template, 0, 3, 'regression')
        costs = []
        for hidden in range(6):
            env = environment(copy.deepcopy(authority['scene']), 'N26', 'budget_query')
            env.hidden, env.budget = hidden, 10
            env.step({'action': 'observe', 'sensor_id': 'axis_1_below_5'})
            while not env.done:
                env.step(env.expert_action())
            costs.append(env.spent)
            with self.subTest(hidden=hidden):
                self.assertTrue(env.success())
                self.assertLessEqual(env.spent, 10)
        self.assertEqual(max(costs), 10)

    def test_inquiry_policy_respects_reveal_and_confirmation_cost(self):
        candidates = [row for row in profile_templates() if row['id'].startswith('N26.')
                      and any('.' + profile + '.' in row['id']
                              for profile in ('multi_stage', 'blocked_route', 'delayed_feedback'))]
        for template in candidates:
            with self.subTest(template=template['id']):
                _, authority = make_item(template, 117, 3, 'regression')
                self.assertTrue(authority['demonstration']['success'], authority['demonstration'])

    def test_admission_requires_managed_review_identity(self):
        with TemporaryDirectory() as directory:
            access = TrustedAccess(AccessScope('host', 'parent', 'workspace', 'owner', 1, 1),
                                   directory, 'fixture-key')
            request = {'candidate_key': 'one', 'reviewers': ['one', 'two', 'three'],
                       'blind_ids': ['boundary'], 'holdout_ids': ['control']}
            with access_context(access):
                with self.assertRaisesRegex(PermissionError, 'Host-certified'):
                    template_review.admit(request, {})
            with access_context(replace(access, template_review={key: request[key] for key in ('candidate_key', 'reviewers')})):
                invalid = {**request, 'reviewers': ['one'] * 3}
                with self.assertRaisesRegex(PermissionError, 'Host-certified'):
                    template_review.admit(invalid, {})

    def test_review_identity_survives_existing_access_ticket(self):
        with TemporaryDirectory() as directory:
            context = {'candidate_key': 'one', 'reviewers': ['one', 'two', 'three']}
            access = TrustedAccess(AccessScope('host', 'parent', 'workspace', 'owner', 1, 1),
                                   directory, template_review=context)
            with patch('service_access.access_scope.time.time', return_value=1000):
                token = sign_ticket(access, 'secret')
            decoded = decode_ticket(token, 'secret', now=1001)
            self.assertEqual(decoded.template_review, context)
            invalid = replace(access, template_review={**context, 'reviewers': ['one'] * 3})
            with patch('service_access.access_scope.time.time', return_value=1000):
                token = sign_ticket(invalid, 'secret')
            with self.assertRaises(PermissionError):
                decode_ticket(token, 'secret', now=1001)

    def test_allocation_keeps_frozen_coverage_and_required_slots(self):
        from capabilities.task_catalog.allocation import coverage_ready, instance_progress
        import itertools

        rng = random.Random(26)
        condition_keys = ('multi_view', 'native_motion', 'interactive')
        for case in range(250):
            size = rng.randint(1, 8)
            observations = [
                {'layout': str(index % 3), 'instance': str(index),
                 'conditions': [name for name in condition_keys if rng.randrange(2)]}
                for index in range(size)]
            count = rng.randint(1, size)
            quota = {'items': count, 'layouts': rng.randint(1, min(3, count)),
                     'instances': count, 'max_items_per_instance': 1,
                     'conditions': {name: 1 for name in condition_keys if rng.randrange(2)}}
            required = {rng.randrange(size)} if rng.randrange(2) else set()
            def valid(indices):
                return (required.issubset(indices) and coverage_ready(instance_progress(
                    {'T': quota}, {'T': [observations[index] for index in indices]})))
            possible = any(valid(set(indices)) for indices in itertools.combinations(range(size), count))
            actual = match_instances(quota, observations, required=required)
            with self.subTest(case=case):
                self.assertEqual(valid(set(actual)), possible)
