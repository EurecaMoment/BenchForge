"""The scene reviewer honors operator model settings across the startup boundary."""
import base64
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from dsh.presets.build_preset import model_patches
from service_access.configuration import scene_review_model
from service_access.openai_client import completion, recorded_completion
from service_access.request_context import RunContext
from service_access.runtime_config import apply_runtime_environment, load_service_config


class ModelReasoningTests(unittest.TestCase):
    def test_completion_uses_only_own_response_and_numbered_retries(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for stamp, task in enumerate(('.', 'retry_1', 'retry_other', 'recovery/retry_2'), 1):
                receipt = root / task / 'response.json'
                receipt.parent.mkdir(parents=True, exist_ok=True)
                receipt.write_text(json.dumps({'done': True, 'finish_reason': 'stop',
                                               'content': json.dumps({'task': task})}))
                os.utime(receipt, (stamp, stamp))
            self.assertEqual(completion('main', root), {'task': 'retry_1'})
            self.assertEqual(recorded_completion(root / 'recovery'), {'task': 'recovery/retry_2'})
            self.assertIsNone(recorded_completion(root / 'absent'))
            self.assertFalse((root / 'absent').exists())

    def test_completed_json_null_is_not_a_cache_miss(self):
        with TemporaryDirectory() as temp:
            receipt = Path(temp) / 'response.json'
            receipt.write_text(json.dumps({'done': True, 'finish_reason': 'stop', 'content': 'null'}))
            self.assertIsNone(completion('main', temp))
            self.assertFalse((receipt.parent / 'retry_1').exists())

    def test_scene_review_sends_native_dimensions_without_changing_capture(self):
        environment = {
            'BENCHFORGE_MODEL_ID': 'review-model',
            'BENCHFORGE_MODEL_URL': 'http://127.0.0.1:8000/v1',
        }
        with TemporaryDirectory() as temporary, patch.dict(os.environ, environment, clear=True):
            root = Path(temporary)
            photo = root / 'view_0.png'
            Image.new('RGB', (96, 64), '#3486a5').save(photo)
            original = photo.read_bytes()
            request_bodies = []

            def respond(request, **_):
                request_bodies.append(request.data)
                event = {'choices': [{'delta': {'content': '{"passed":true}'}, 'finish_reason': 'stop'}]}
                return io.BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n').encode())

            trace = root / 'scene_review' / 'policy_3'
            with patch('service_access.openai_client.urllib.request.urlopen', side_effect=respond):
                result = completion('Review this scene', trace, [photo], bounded_review=True)
            self.assertEqual(result, {'passed': True})
            body = json.loads(request_bodies[0])
            url = body['messages'][0]['content'][1]['image_url']['url']
            header, encoded = url.split(',', 1)
            self.assertEqual(header, 'data:image/jpeg;base64')
            with Image.open(io.BytesIO(base64.b64decode(encoded))) as uploaded:
                self.assertEqual(uploaded.size, (96, 64))
            self.assertEqual(photo.read_bytes(), original)
            record = json.loads((trace / 'request.json').read_text(encoding='utf-8'))
            self.assertEqual(record['request_bytes'], len(request_bodies[0]))

    # Verify that the configured reasoning intensity is passed to bounded review requests and does not disable model thinking.
    def test_configured_effort_reaches_bounded_review_without_disabling_thinking(self):
        with TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            root = Path(temporary)
            models = root / 'models.json'
            models.write_text(json.dumps({'providers': {'FastQwen': {
                'model': 'Qwen3.8-Flash-Next', 'url': 'http://127.0.0.1:8000/v1',
                'reasoning_effort': 'xhigh'}}}))
            config = root / 'service.json'
            config.write_text(json.dumps({'execution_mode': 'exploration', 'models_config': 'models.json'}))
            apply_runtime_environment(load_service_config(config, required_tokens=()))
            bodies = []
            # Capture model request bodies and return minimal streaming JSON completion events for inference parameter assertions.
            def respond(request, **_):
                bodies.append(json.loads(request.data))
                event = {'choices': [{'delta': {'content': '{"passed":true}'}, 'finish_reason': 'stop'}]}
                return io.BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n').encode())
            with patch('service_access.openai_client.urllib.request.urlopen', side_effect=respond):
                self.assertEqual(completion('Review this scene', root / 'review', bounded_review=True), {'passed': True})
            self.assertEqual(bodies[0]['reasoning_effort'], 'xhigh')
            self.assertTrue(bodies[0]['chat_template_kwargs']['enable_thinking'])
            self.assertGreater(bodies[0]['max_tokens'], 10000)
            apply_runtime_environment({})
            self.assertNotIn('BENCHFORGE_MODEL_REASONING_EFFORT', os.environ)

    def test_disabled_thinking_uses_the_qwen_template_switch(self):
        for effort in ('none', 'off', ''):
            env = {'BENCHFORGE_MODEL_ID': 'Qwen4', 'BENCHFORGE_MODEL_URL': 'http://127.0.0.1:8000/v1',
                   'BENCHFORGE_MODEL_REASONING_EFFORT': effort}
            with self.subTest(effort=effort), TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=True):
                event = {'choices': [{'delta': {'content': '{"passed":true}'}, 'finish_reason': 'stop'}]}
                response = io.BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n').encode())
                with patch('service_access.openai_client.urllib.request.urlopen', return_value=response) as send:
                    completion('Review scene', Path(tmp), bounded_review=True)
                body = json.loads(send.call_args.args[0].data)
                self.assertFalse(body['chat_template_kwargs']['enable_thinking'])
                self.assertNotIn('reasoning_effort', body)
                self.assertNotIn('thinking_token_budget', body)

    def test_scene_review_uses_selected_dsh_responses_route_and_reuses_its_own_trace(self):
        registry = {
            'providers': {'FastQwen': {'model': 'qwen-flash', 'url': 'http://127.0.0.1:18008/v1'}},
            'models': {'sol': {'dsh_provider': 'sol-max', 'model': 'sol',
                'url': 'https://configured.example/v1', 'api': 'openai-responses',
                'token_env': 'TEST_REVIEW_TOKEN', 'input': ['text', 'image'],
                'reasoning_efforts': {'max': 'max'}, 'reasoning_effort': 'max',
                'max_tokens': 4096, 'context_window': 500000}},
        }
        context = RunContext.from_request({'review_provider': 'sol-max', 'review_model': 'sol'})
        model = scene_review_model(registry, context)
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {'TEST_REVIEW_TOKEN':'test-token'}, clear=True):
            root = Path(tmp)
            config = root / 'models.json'
            config.write_text(json.dumps(registry), encoding='utf8')
            providers = model_patches(config)[0]['config']['providers']
            self.assertEqual(providers['sol-max']['api'], model['api'])
            self.assertEqual(providers['sol-max']['reasoning'], 'max')
            self.assertEqual(providers['sol-max']['models'][0]['contextWindow'], 500000)
            self.assertNotIn('maxTokens', providers['sol-max']['models'][0])
            trace = root / 'scene_review'
            trace.mkdir()
            (trace / 'request.json').write_text('{"model":"qwen-flash"}', encoding='utf8')
            (trace / 'response.json').write_text(
                json.dumps({'content':'{"old_route":true}', 'done':True, 'finish_reason':'stop'}), encoding='utf8')
            photo = root / 'view_0.png'
            Image.new('RGB', (32, 24), 'red').save(photo)
            events = [
                {'type':'response.output_text.delta', 'delta':'{"passed":true}'},
                {'type':'response.completed', 'response':{'status':'completed', 'usage':{'output_tokens':8}}},
            ]
            wire = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()
            with patch('service_access.openai_client.urllib.request.urlopen', return_value=io.BytesIO(wire)) as call:
                for _ in range(2):
                    self.assertEqual(completion('Review', trace, [photo], bounded_review=True,
                                                context=context, model=model), {'passed': True})
                call.assert_called_once()
                request = call.call_args.args[0]
                self.assertEqual(request.full_url, 'https://configured.example/v1/responses')
                self.assertEqual(request.get_header('Authorization'), 'Bearer test-token')
                body = json.loads(request.data)
                self.assertEqual(body['reasoning'], {'effort':'max'})
                self.assertNotIn('chat_template_kwargs', body)
                image = body['input'][0]['content'][1]
                self.assertEqual(image['type'], 'input_image')
                self.assertTrue(image['image_url'].startswith('data:image/jpeg;base64,'))
            record = json.loads((trace / 'retry_1' / 'request.json').read_text(encoding='utf8'))
            self.assertEqual(record['model_route']['provider'], 'sol-max')
        self.assertEqual(scene_review_model(registry, RunContext(
            review_provider='benchforge-models', review_model='qwen-flash'))['model'], 'qwen-flash')
        with self.assertRaisesRegex(ValueError, 'not in the BenchForge model configuration'):
            scene_review_model(registry, RunContext(review_provider='sol-max', review_model='different'))
        registry['providers']['FastQwen']['roles'] = {'scene': {'model': 'fixed-reviewer'}}
        self.assertIsNone(scene_review_model(registry, context))

    def test_responses_review_retries_an_exhausted_budget_once_with_the_same_images_and_effort(self):
        model = {'model': 'sol', 'url': 'https://configured.example/v1',
                 'api': 'openai-responses', 'reasoning_effort': 'max'}
        incomplete = {'type':'response.incomplete', 'response':{
            'incomplete_details':{'reason':'max_output_tokens'}, 'usage':{
                'output_tokens':32768, 'output_tokens_details':{'reasoning_tokens':32768},
            },
        }}
        completed = {'type':'response.completed', 'response': {'output':[
            {'content':[{'type':'output_text','text':'{"passed":true}'}]},
        ]}}
        bodies = []

        def respond(request, **_):
            bodies.append(json.loads(request.data))
            event = incomplete if len(bodies) == 1 else completed
            return io.BytesIO(('data: ' + json.dumps(event) + '\n\n').encode())

        with TemporaryDirectory() as tmp, patch('service_access.openai_client.urllib.request.urlopen',
                                                 side_effect=respond):
            p = Path(tmp)
            image = p / 'view.png'
            Image.new('RGB', (32, 24), 'red').save(image)
            result = completion('Review this image with JSON.', p / 'scene_review',
                                [image], bounded_review=True, model=model)
        self.assertEqual(result, {'passed': True})
        self.assertEqual([body['max_output_tokens'] for body in bodies], [32768, 49152])
        for key in ('input', 'reasoning', 'text'):
            self.assertEqual(bodies[0][key], bodies[1][key])


    def test_chat_review_retries_truncated_output_on_the_same_capture(self):
        model = {'model': 'Qwen4-35B-A3B', 'url': 'http://127.0.0.1:18035/v1',
                 'reasoning_effort': 'medium'}
        bodies = []

        def respond(request, **_):
            bodies.append(json.loads(request.data))
            finished = len(bodies) > 1
            event = {'choices': [{'delta': {'content': '{"passed":true}' if finished else '{"passed":'},
                                  'finish_reason': 'stop' if finished else 'length'}]}
            return io.BytesIO(('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n').encode())

        with TemporaryDirectory() as temporary, patch(
                'service_access.openai_client.urllib.request.urlopen', side_effect=respond):
            root = Path(temporary)
            photo = root / 'view_0.png'
            Image.new('RGB', (32, 24), 'red').save(photo)
            trace = root / 'scene_review'
            self.assertEqual(completion('Inspect the scene.', trace, [photo], bounded_review=True, model=model),
                             {'passed': True})
            self.assertEqual(json.loads((trace / 'response.json').read_text())['finish_reason'], 'length')
            self.assertEqual(json.loads((trace / 'retry_1/response.json').read_text())['finish_reason'], 'stop')
        self.assertEqual([body['max_tokens'] for body in bodies], [15000, 24576])
        self.assertEqual({key: value for key, value in bodies[0].items() if key != 'max_tokens'},
                         {key: value for key, value in bodies[1].items() if key != 'max_tokens'})
