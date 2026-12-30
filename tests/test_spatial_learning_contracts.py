"""Training configuration boundaries and feedback never corrupt curriculum state."""
from copy import deepcopy
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.task_catalog.registry import profile_templates
from pipelines.spatial_learning.curriculum import allocate, curriculum, summarize, update_state
from pipelines.spatial_learning.experiments import experiment
from pipelines.spatial_learning.training import run
from storage.artifacts import jsonl, read, write


class FixedSolver:
    def __init__(self):
        self.updates = 0

    def predict(self, question):
        return '1'

    def update(self, batch):
        self.updates += 1
        return {'loss': 0.}

    def save(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'fixed-solver-state').write_text(str(self.updates))

    def restore(self, directory):
        self.updates = int((Path(directory) / 'fixed-solver-state').read_text())


class CurriculumInputTests(unittest.TestCase):
    def feedback(self, **overrides):
        return {'template_id': profile_templates()[0]['id'], 'capabilities': ['N01'],
                'partition': 'curriculum_dev', 'scene_group': 'room',
                'success': True, 'parse_ok': True, 'cost': 1, **overrides}

    def test_success_endpoints_and_numeric_rates_are_valid(self):
        for value in (False, 0, 0., .5, 1., 1, True):
            with self.subTest(value=value):
                result = next(iter(summarize([self.feedback(success=value)]).values()))
                self.assertEqual(result['success_rate'], float(value))

    def test_invalid_feedback_rejects_before_state_changes(self):
        invalid = (('success', -1), ('success', math.nextafter(0., -1)),
                   ('success', math.nextafter(1., 2)), ('success', 2),
                   ('success', math.nan), ('success', math.inf),
                   ('success', '1'), ('success', None),
                   ('cost', -1), ('cost', math.nan), ('cost', math.inf),
                   ('cost', True), ('parse_ok', 1), ('parse_ok', 'true'))
        original = {'config': {}, 'reference': {}, 'windows': []}
        for name, value in invalid:
            state = deepcopy(original)
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                update_state(state, [self.feedback(**{name: value})], 'checkpoint', 'new')
            self.assertEqual(state, original)

    def test_finite_nonnegative_cost_including_zero_is_valid(self):
        for value in (0, 0., .5, 100):
            with self.subTest(value=value):
                result = next(iter(summarize([self.feedback(cost=value)]).values()))
                self.assertEqual(result['average_cost'], value)

    def test_budget_is_a_nonnegative_integer_and_total_is_exact(self):
        eligible = [row['id'] for row in profile_templates()[:3]]
        for budget in (0, 1, 3, 17):
            for condition in ('A', 'B', 'C'):
                with self.subTest(budget=budget, condition=condition):
                    result = allocate({}, budget, condition, eligible, seed=11)
                    self.assertEqual(sum(row['count'] for row in result['allocation']), budget)
        for budget in (-1, True, False, 1.5, 1., '1', None, math.inf):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                allocate({}, budget, eligible_ids=eligible)

    def test_unknown_condition_stage_and_category_reject(self):
        eligible = [profile_templates()[0]['id']]
        for condition in ('Z', '', None, 1):
            with self.subTest(condition=condition), self.assertRaises(ValueError):
                allocate({}, 1, condition, eligible)
        for stage in ('S0', 'S6', [], 1):
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                allocate({}, 1, eligible_ids=eligible, stage=stage)
        with self.assertRaisesRegex(ValueError, 'category'):
            allocate({}, 1, eligible_ids=eligible, stage='S1', categories={})
        result = allocate({}, 1, eligible_ids=eligible, stage='S1',
                          categories={eligible[0]: 'single'})
        self.assertEqual(sum(row['count'] for row in result['allocation']), 1)

    def test_invalid_curriculum_settings_reject(self):
        for settings in ({'min_scenes': 0}, {'promotion_windows': True},
                         {'coverage_floor': math.nan}, {'promotion_success': 1.01},
                         {'alpha': -1}, None):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                allocate({'config': settings}, 1)

    def test_public_invalid_budget_preserves_feedback_checkpoint(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / 'state.json'
            original = {'config': {}, 'reference': {}, 'windows': []}
            write(state, original)
            feedback = root / 'feedback.jsonl'
            jsonl(feedback, [self.feedback()])
            for budget in (-1, 1.5, True):
                with self.subTest(budget=budget), self.assertRaises(ValueError):
                    curriculum({'state': str(state), 'feedback': str(feedback),
                                'budget': budget, 'window_id': 'one',
                                'checkpoint': 'checkpoint'}, root)
                self.assertEqual(read(state), original)
                self.assertFalse((root / 'allocation.json').exists())


class TrainingBoundaryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.dataset = self.root / 'dataset'
        tid = profile_templates()[0]['id']
        common = {'template_id': tid, 'capabilities': ['N01'], 'scene_group': 'room',
                  'condition': 'natural', 'difficulty': 1, 'input_mode': 'structured',
                  'question': 'Read the distance.', 'inputs': {}, 'images': []}
        jsonl(self.dataset / 'train/sft.jsonl',
              [{'id': 'train', **common, 'messages': [
                  {'role': 'user', 'content': 'Read the distance.'},
                  {'role': 'assistant', 'content': '1'}]}])
        for partition in ('curriculum_dev', 'selection_dev'):
            jsonl(self.dataset / partition / 'questions.jsonl',
                  [{'id': partition, 'partition': partition, **common}])
            jsonl(self.dataset / partition / 'authority.jsonl',
                  [{'id': partition, 'scorer': 'numeric', 'answer': 1}])
        self.config = {'dataset': str(self.dataset), 'model': 'fixed-only', 'windows': 1,
                       'steps_per_window': 1, 'batch_size': 1, 'template_ids': [tid]}

    def test_invalid_execution_counts_reject_before_loading_or_writing(self):
        for name, values in (('windows', (-1, True, 1.5, '1')),
                             ('steps_per_window', (0, -1, True, 1.5, '1')),
                             ('batch_size', (0, -1, True, 1.5, '1'))):
            for value in values:
                output = self.root / 'invalid'
                solver = FixedSolver()
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    run({**self.config, name: value}, output, solver)
                self.assertEqual(solver.updates, 0)
                self.assertFalse(output.exists())

    def test_zero_windows_writes_the_baseline_state_without_updates(self):
        solver = FixedSolver()
        result = run({**self.config, 'windows': 0}, self.root / 'baseline', solver)
        self.assertEqual(result['steps'], 0)
        self.assertEqual(solver.updates, 0)
        self.assertTrue(Path(result['checkpoint']).is_dir())
        self.assertEqual(read(result['state'])['windows'], ['baseline'])

    def test_valid_training_and_finished_resume_keep_state_receipts(self):
        output = self.root / 'run'
        result = run(self.config, output, FixedSolver())
        self.assertEqual(result['steps'], 1)
        state = Path(result['state'])
        state.unlink()
        resumed = run({**self.config, 'resume': result['checkpoint']}, output, FixedSolver())
        self.assertEqual(resumed['steps'], 1)
        self.assertTrue(state.is_file())
        continued = run({**self.config, 'windows': 2, 'resume': result['checkpoint']},
                        output, FixedSolver())
        self.assertEqual(continued['steps'], 2)

    def test_resume_requires_original_settings_and_data(self):
        output = self.root / 'run'
        checkpoint = run(self.config, output, FixedSolver())['checkpoint']
        with self.assertRaisesRegex(ValueError, 'original configuration'):
            run({**self.config, 'seed': 88, 'resume': checkpoint}, output, FixedSolver())
        path = self.dataset / 'selection_dev/authority.jsonl'
        jsonl(path, [{'id': 'selection_dev', 'scorer': 'numeric', 'answer': 9}])
        with self.assertRaisesRegex(ValueError, 'dataset versions'):
            run({**self.config, 'resume': checkpoint}, output, FixedSolver())

    def test_invalid_condition_and_stages_fail_before_initialization(self):
        for override in ({'condition': 'Z'}, {'stages': 'S1'}, {'stages': ['S0']},
                         {'curriculum': {'min_scenes': 0}}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                run({**self.config, **override}, self.root / 'invalid', FixedSolver())
            self.assertFalse((self.root / 'invalid').exists())

    def test_empty_seeds_persists_a_truthful_empty_comparison(self):
        config = self.root / 'config.json'
        write(config, self.config)
        with patch('pipelines.spatial_learning.experiments.run') as trainer:
            result = experiment({'config': str(config), 'seeds': []}, self.root)
        trainer.assert_not_called()
        self.assertEqual(result['runs'], [])
        self.assertEqual(read(result['comparison'])['runs'], [])

    def test_invalid_or_duplicate_seeds_do_not_start_an_arm(self):
        config = self.root / 'config.json'
        write(config, self.config)
        for seeds in (None, '11', [True], [1.5], [11, 11], [-(2**63)-1], [2**64]):
            with self.subTest(seeds=seeds), patch('pipelines.spatial_learning.experiments.run') as trainer:
                with self.assertRaises(ValueError):
                    experiment({'config': str(config), 'seeds': seeds}, self.root)
                trainer.assert_not_called()


if __name__ == '__main__':
    unittest.main()
