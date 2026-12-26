"""Send annotation requests to the configured OpenAI endpoint."""
import json
import os
from urllib.parse import urlsplit
import urllib.request

from service_access import configuration as provider_config
from service_access.request_context import RunContext


def responses_payload(payload, model):
    """Translate annotation chat messages while retaining image URLs and detail."""
    payload = dict(payload)
    messages = payload.pop('messages', None)
    if messages is not None:
        inputs = []
        for message in messages:
            content = message.get('content', '')
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part.get('type') == 'text':
                        kind = 'output_text' if message.get('role') == 'assistant' else 'input_text'
                        parts.append({'type': kind, 'text': part['text']})
                    elif part.get('type') == 'image_url':
                        image = part['image_url']
                        image = {'url': image} if isinstance(image, str) else image
                        parts.append({'type': 'input_image', 'image_url': image['url'],
                                      **({'detail': image['detail']} if 'detail' in image else {})})
                    else:
                        parts.append(part)
                content = parts
            inputs.append({'role': message['role'], 'content': content})
        payload['input'] = inputs
    limit = payload.pop('max_completion_tokens', payload.pop('max_tokens', None))
    if limit is not None:
        payload.setdefault('max_output_tokens', limit)
    response_format = payload.pop('response_format', None)
    if response_format:
        if response_format.get('type') == 'json_schema':
            response_format = {'type': 'json_schema', **response_format['json_schema']}
        payload['text'] = {**payload.get('text', {}), 'format': response_format}
    requested_effort = payload.pop('reasoning_effort', None)
    effort = model.get('reasoning_effort') or requested_effort
    if effort:
        payload['reasoning'] = {**payload.get('reasoning', {}), 'effort': effort}
    payload.setdefault('store', False)
    return {**payload, 'model': model['model'], 'stream': False}


# Send requests using model configurations for annotated roles, validating credentials and returning structured annotation results.
def annotation(args, config):
    context = RunContext.from_request(args.get('context'))
    config = (provider_config.session_model(config, context)
              or provider_config.selected_model(config, 'annotation'))
    if not config.get('url'):
        raise ValueError('Configure the annotation model in the selected language model provider roles.annotation')
    base_url = provider_config.llm_base_url(config['url'])
    headers = {'Content-Type': 'application/json'}
    if token_env := config.get('token_env'):
        token = os.environ.get(token_env)
        if not token:
            raise ValueError(f'Annotation model token_env references unset {token_env}')
        headers['Authorization'] = f'Bearer {token}'
    if args.get('action') == 'models':
        request = urllib.request.Request(base_url + '/models', headers=headers)
    else:
        payload = args.get('payload', {})
        if config.get('api') == 'openai-responses':
            body = responses_payload(payload, config)
            endpoint = '/responses'
        else:
            defaults = {'reasoning_effort': config['reasoning_effort']} if config.get('reasoning_effort') else {}
            body = {**defaults, **payload, 'model': config['model']}
            if context is not None and context.review_provider and config.get('reasoning_effort'):
                body['reasoning_effort'] = config['reasoning_effort']
            endpoint = '/chat/completions'
        data = json.dumps(body).encode('utf8')
        request = urllib.request.Request(base_url + endpoint, data=data, headers=headers)
    local = urlsplit(base_url).hostname in ('localhost', '127.0.0.1', '::1')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
    with opener.open(request, timeout=args.get('timeout_seconds', 300)) as response:
        return {'service_result': json.load(response), 'evidence_kind': 'model_prediction', 'gt_written': False}
