"""Model usage is persisted by real provider route and pipeline stage."""
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from service_access.openai_client import completion
from service_access.model_call_telemetry import (
    model_call_scope, record_model_call, summarize_model_calls,
)


class ModelCallTelemetryTests(TestCase):
    def test_qwen_token_usage_is_grouped_by_stage_and_keeps_cache_counts(self):
        with TemporaryDirectory() as directory:
            with model_call_scope(directory, 'run-1', 'S4', 'questions_1'):
                record_model_call(
                    {'provider': 'ephone', 'model': 'Qwen3.8-Flash-Next',
                     'api': 'openai-responses', 'reasoning_effort': 'high'},
                    {'input_tokens': 120, 'output_tokens': 34, 'total_tokens': 154,
                     'input_tokens_details': {'cached_tokens': 48},
                     'output_tokens_details': {'reasoning_tokens': 9}},
                    2.75, 'completed')
            summary = summarize_model_calls(directory)
        self.assertEqual(summary['qwen']['calls'], 1)
        self.assertEqual(summary['qwen']['input_tokens'], 120)
        self.assertEqual(summary['qwen']['output_tokens'], 34)
        self.assertEqual(summary['qwen']['cached_input_tokens'], 48)
        self.assertEqual(summary['qwen']['reasoning_tokens'], 9)
        self.assertEqual(summary['by_stage']['S4']['qwen']['total_tokens'], 154)
        self.assertEqual(summary['by_model']['Qwen3.8-Flash-Next']['calls'], 1)

    def test_openai_client_persists_provider_usage_from_a_real_response_shape(self):
        model = {
            'provider': 'ephone',
            'model': 'Qwen3.8-Flash-Next',
            'url': 'http://127.0.0.1:8000/v1',
            'api': 'chat-completions',
            'reasoning_effort': 'high',
        }
        event = {
            'choices': [{'delta': {'content': '{"ok":true}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 13, 'completion_tokens': 4, 'total_tokens': 17,
                      'prompt_tokens_details': {'cached_tokens': 5}},
        }
        stream = ('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n').encode()
        with TemporaryDirectory() as directory:
            trace = Path(directory) / 'trace'
            with model_call_scope(directory, 'run-2', 'S3', 'collection_4'), \
                    patch('service_access.openai_client.urllib.request.urlopen',
                          return_value=BytesIO(stream)):
                result = completion('Return a JSON object.', trace, model=model)
            summary = summarize_model_calls(directory)
        self.assertEqual(result, {'ok': True})
        self.assertEqual(summary['qwen']['input_tokens'], 13)
        self.assertEqual(summary['qwen']['output_tokens'], 4)
        self.assertEqual(summary['qwen']['cached_input_tokens'], 5)
        self.assertEqual(summary['by_stage']['S3']['qwen']['calls'], 1)

    def test_calls_without_a_pipeline_scope_are_not_attributed_to_a_run(self):
        with TemporaryDirectory() as directory:
            record_model_call({'model': 'Qwen3.8'}, {'input_tokens': 10}, 1.0, 'completed')
            summary = summarize_model_calls(directory)
        self.assertEqual(summary['qwen']['calls'], 0)
