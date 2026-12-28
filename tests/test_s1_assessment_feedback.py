"""S1 accepts unambiguous public example text and explains empty retrievals."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from capabilities.benchmark_design.assessment import AssessmentValidationError, validate_assessment
from pipelines.benchmark.design.planner import plan
from service_access.tool_names import qualify
from tests.test_benchmark_calibration_loop import assessment


class AssessmentFeedbackTests(TestCase):
    def setUp(self):
        self.draft = assessment('C12-T01', 3)
        self.selections = [{'template_ids': ['C12-T01'], 'count': 3}]

    def test_public_preview_preserves_text_and_source(self):
        text = 'Which side of the table is the lamp on?'
        self.draft['questions']['example'] = text
        expected = deepcopy(self.draft)
        self.assertEqual(validate_assessment(self.draft, self.selections, {}), expected)
        example = {'schema': 'benchforge.question-writing/v3', 'question_text': text, 'stem': text,
                   'options': [{'id': 'A', 'value': 'left'}]}
        self.draft['questions']['example'] = example
        original = deepcopy(self.draft)
        self.assertEqual(validate_assessment(self.draft, self.selections, {}), expected)
        self.assertEqual(self.draft, original)

    def test_ambiguous_or_unrecognized_example_requires_explicit_repair(self):
        for example in ({'question_text': 'Which side?'},
                        {'schema': 'benchforge.question-writing/v3', 'question_text': 'Which side?',
                         'stem': 'Which color?'},
                        {'schema': 'benchforge.question-writing/v3', 'question_text': '   '},
                        ['left', 'right']):
            with self.subTest(example=example):
                self.draft['questions']['example'] = example
                with self.assertRaisesRegex(AssessmentValidationError, r'assessment.questions.example.*JSON string'):
                    validate_assessment(self.draft, self.selections, {})

    def test_empty_search_distinguishes_missing_objective_and_lexical_miss(self):
        with TemporaryDirectory() as temp, patch('pipelines.benchmark.design.planner.relevance', return_value=0) as rank:
            directory = Path(temp) / 'operations' / 'validate'
            directory.mkdir(parents=True)
            for objective in ('', None, '  '):
                result = plan({'objective': objective, 'validate_only': True}, directory)
                self.assertEqual(result['retrieval_status'], 'missing_objective')
                self.assertIn('objective', result['next'])
            rank.assert_not_called()
            result = plan({'objective': 'Trace the route', 'validate_only': True}, directory)
            self.assertEqual(result['retrieval_status'], 'no_lexical_match')
            self.assertEqual(result['state'], 'needs_template_selection')
            self.assertEqual(result['candidates'], [])
            self.assertIn(qualify('pipeline_catalog'), result['next'])
            self.assertGreater(result['catalog_count'], 0)
            self.assertEqual(rank.call_count, result['catalog_count'])
