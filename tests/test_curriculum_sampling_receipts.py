"""Curriculum probabilities describe the actual weighted sampler."""
from unittest import TestCase
from unittest.mock import patch

from pipelines.spatial_learning.curriculum import allocate


class CurriculumSamplingReceiptTests(TestCase):
    def test_stage_probabilities_zero_weight_costs_and_fixed_seed(self):
        pool = [{'id': kind, 'primary_capabilities': ['N1']}
                for kind in ('single', 'joint', 'interactive')]
        with patch('pipelines.spatial_learning.curriculum.synthetic_selection', return_value=pool):
            result = allocate({}, 10000, 'A', seed=7, categories={t['id']: t['id'] for t in pool}, stage='S1')
            self.assertEqual([row['probability'] for row in result['allocation']], [.85, .15, 0])
            self.assertEqual(result['allocation'][-1]['count'], 0)
            self.assertEqual(result['sampling']['eligible_ids'], ['single', 'joint', 'interactive'])
            again = allocate({}, 10000, 'A', seed=7, categories={t['id']: t['id'] for t in pool}, stage='S1')
            self.assertEqual(result, again)
            costly = allocate({'training_cost': {'single': 2}}, 100, 'A', seed=7,
                              categories={t['id']: t['id'] for t in pool}, stage='S1')
            self.assertAlmostEqual(costly['allocation'][0]['probability'], .425 / (.425 + .15))
            coverage = allocate({}, 10, 'A', seed=7)
            self.assertEqual(coverage['sampling']['coverage_draws'], 1)
            self.assertEqual(sum(row['sampled_count'] for row in coverage['allocation']), 9)
