"""Regress session model inheritance and native Responses annotation requests."""
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from service_access.configuration import scene_review_model, session_model
from service_access.model_inference import annotation
from service_access.request_context import RunContext


class AnnotationSessionModelTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'providers': {'FastQwen': {
                'url': 'http://127.0.0.1:29027/v1', 'model': 'qwen',
                'roles': {'annotation': {'model': 'fixed-annotation'},
                          'scene': {'model': 'fixed-scene'}},
            }},
            'models': {'sol': {
                'dsh_provider': 'ephone-sol-max', 'model': 'gpt-6.2-sol',
                'url': 'https://api.ephone.ai/v1', 'api': 'openai-responses',
                'token_env': 'TEST_EPHONE_KEY', 'input': ['text', 'image'],
                'reasoning_efforts': {'max': 'max'}, 'reasoning_effort': 'max',
            }},
        }
        self.context = {'review_provider': 'ephone-sol-max', 'review_model': 'gpt-6.2-sol',
                        'review_effort': 'max'}

    def request(self, args, response=None):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(response or {'ok': True}).encode())
        with patch.dict(os.environ, {'TEST_EPHONE_KEY': 'test-key'}, clear=True), \
                patch('service_access.model_inference.urllib.request.build_opener', return_value=opener):
            result = annotation(args, self.config)
        return opener.open.call_args.args[0], opener.open.call_args.kwargs, result

    def test_responses_uses_selected_model_images_effort_and_token_limit(self):
        image = 'data:image/png;base64,dGVzdA=='
        payload = {
            'model': 'payload-cannot-change-model', 'max_tokens': 900,
            'reasoning_effort': 'low', 'stream': True,
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': 'Describe the image'},
                {'type': 'image_url', 'image_url': {'url': image, 'detail': 'high'}},
            ]}],
        }
        request, options, result = self.request({'context': self.context, 'payload': payload})
        self.assertEqual(request.full_url, 'https://api.ephone.ai/v1/responses')
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-key')
        body = json.loads(request.data)
        self.assertEqual(body['model'], 'gpt-6.2-sol')
        self.assertEqual(body['reasoning'], {'effort': 'max'})
        self.assertEqual(body['max_output_tokens'], 900)
        self.assertFalse(body['stream'])
        self.assertEqual(body['input'][0]['content'], [
            {'type': 'input_text', 'text': 'Describe the image'},
            {'type': 'input_image', 'image_url': image, 'detail': 'high'},
        ])
        self.assertNotIn('messages', body)
        self.assertNotIn('max_tokens', body)
        self.assertNotIn('reasoning_effort', body)
        self.assertEqual(options['timeout'], 300)
        self.assertFalse(result['gt_written'])
        self.assertEqual(payload['model'], 'payload-cannot-change-model')

    def test_legacy_cli_retains_annotation_role_and_chat_payload(self):
        payload = {'messages': [{'role': 'user', 'content': 'Describe'}], 'max_tokens': 200}
        request, _, _ = self.request({'payload': payload})
        self.assertEqual(request.full_url, 'http://127.0.0.1:29027/v1/chat/completions')
        self.assertEqual(json.loads(request.data), {**payload, 'model': 'fixed-annotation'})

    def test_native_responses_input_and_explicit_output_limit_are_retained(self):
        payload = {'input': 'Describe', 'max_tokens': 200, 'max_output_tokens': 300}
        request, _, _ = self.request({'context': self.context, 'payload': payload})
        body = json.loads(request.data)
        self.assertEqual(body['input'], 'Describe')
        self.assertEqual(body['max_output_tokens'], 300)

    def test_models_action_uses_selected_provider(self):
        request, _, _ = self.request({'context': self.context, 'action': 'models'})
        self.assertEqual(request.full_url, 'https://api.ephone.ai/v1/models')
        self.assertIsNone(request.data)

    def test_chat_json_schema_is_translated_to_responses_text_format(self):
        schema = {'name': 'annotation', 'strict': True, 'schema': {'type': 'object'}}
        request, _, _ = self.request({'context': self.context, 'payload': {
            'messages': [{'role': 'user', 'content': 'Describe'}],
            'response_format': {'type': 'json_schema', 'json_schema': schema},
        }})
        body = json.loads(request.data)
        self.assertEqual(body['text']['format'], {'type': 'json_schema', **schema})
        self.assertNotIn('response_format', body)

    def test_scene_override_is_independent_from_session_annotation(self):
        context = RunContext.from_request(self.context)
        self.assertIsNone(scene_review_model(self.config, context))
        self.assertEqual(session_model(self.config, context)['model'], 'gpt-6.2-sol')

    def test_invalid_selected_route_and_service_owned_context_fail_before_network(self):
        with patch('service_access.model_inference.urllib.request.build_opener') as build:
            with self.assertRaisesRegex(ValueError, 'not in the BenchForge model configuration'):
                annotation({'context': {**self.context, 'review_model': 'unconfigured'}}, self.config)
            with self.assertRaisesRegex(ValueError, 'service-owned'):
                annotation({'context': {**self.context, 'run_id': 'untrusted'}}, self.config)
            build.assert_not_called()


if __name__ == '__main__':
    unittest.main()
