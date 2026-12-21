"""Regressions for decimal thresholds, certified reviews, budgets and allocation."""
import copy
from dataclasses import replace
from decimal import Decimal
import random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.spatial.environments import environment
from capabilities.dataset_authoring.spatial.generation import make_item
from capabilities.task_catalog.allocation import match_instances
from capabilities.task_catalog.benchmark import builtin_templates
from capabilities.task_catalog.spatial import templates
from database.access import AccessScope
from pipelines.benchmark.execution import template_review
from service_access.access_scope import TrustedAccess, access_context, decode_ticket, sign_ticket


class AdvancedTruthRegressions(TestCase):
    def test_decimal_absolute_boundaries_and_neighboring_rejections(self):
        template = next(row for row in builtin_templates() if row['id'] == 'C01-T01')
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
        template = next(row for row in builtin_templates() if row['id'] == 'C01-T01')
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

    def test_delayed_inquiry_replays_every_hidden_hypothesis_within_budget(self):
        template = next(row for row in templates() if row['id'] == 'N26.budget_query.delayed_feedback.v1')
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

    def test_inquiry_policy_respects_reveal_and_confirmation_cost(self):
        candidates = [row for row in templates() if row['id'].startswith('N26.')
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
