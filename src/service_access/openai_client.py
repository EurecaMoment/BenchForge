import base64
from io import BytesIO
import json
from pathlib import Path
import time
import urllib.request
from urllib.parse import urlsplit

from PIL import Image

from service_access.configuration import SceneReviewConfigurationError, llm_base_url
from service_access.runtime_config import environment_value
from service_access.request_context import RunContext
from service_access.request_context import check_cancelled
from service_access.model_call_telemetry import record_model_call


_REVIEW_RESPONSE_TOKENS = 32768
_REVIEW_RESPONSE_RETRY_TOKENS = 49152


class ModelOutputLimitError(ValueError):
    """The provider ended the review before its JSON result fit the output budget."""


# Extract JSON from plain text or code fences, performing bounded parsing on object responses accompanied by explanatory text.
def _json_text(value):
    value = value.strip()
    if value.startswith('```'):
        lines = value.splitlines()[1:]
        if lines and lines[-1].strip().startswith('```'):
            lines = lines[:-1]
        value = '\n'.join(lines).strip()
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        start = value.find('{')
        if start < 0:
            raise
        depth = 0
        quoted = False
        escape = False
        for index in range(start, len(value)):
            char = value[index]
            if quoted:
                if escape:
                    escape = False
                elif char == '\\':
                    escape = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    return json.loads(value[start:index + 1])
        raise


# Parse saved model responses; write traceable diagnostic receipts upon parsing failure.
def _parse_saved(saved, path):
    try:
        return _json_text(saved['content'])
    except json.JSONDecodeError as error:
        path.parent.joinpath('parse_error.json').write_text(
            json.dumps(
                {
                    'error': 'JSONDecodeError',
                    'detail': str(error),
                    'response_file': path.name,
                },
                indent=2,
            ),
            encoding='utf8',
        )
        raise


# Read model credentials from environment configuration and construct request headers, explicitly erroring if referenced credentials are missing.
def model_request_headers(model=None):
    headers = {'Content-Type': 'application/json'}
    name = model.get('token_env') if model else environment_value('BENCHFORGE_MODEL_API_KEY_ENV')
    token = environment_value(name) if name else None
    if name and not token:
        error = SceneReviewConfigurationError if model else ValueError
        raise error(f'The scene model token_env references unset variable {name}')
    if token:
        headers['Authorization'] = 'Bearer ' + token
    return headers


def _recorded_model_matches(path, route):
    """Only recover a configured review from the same model route."""
    request = path.with_name('request.json')
    try:
        return json.loads(request.read_text(encoding='utf8')).get('model_route') == route
    except FileNotFoundError:
        return route is None
    except json.JSONDecodeError:
        return False


def _responses_text(response):
    return ''.join(block.get('text', '') for item in response.get('output', [])
                   for block in item.get('content', []) if block.get('type') == 'output_text')


# Retry malformed JSON responses up to three times, avoiding reuse of corrupted completion caches.
def completion(
    prompt,
    trace_dir,
    images=(),
    max_tokens=10000,
    *,
    bounded_review=False,
    stop=None,
    context=None,
    model=None,
    transport_timeout=None,
):
    """Recover from malformed JSON and one exhausted review output budget."""
    responses = bool(model and model.get('api') == 'openai-responses')
    initial_limit = _REVIEW_RESPONSE_TOKENS if bounded_review and responses else None
    output_limit = initial_limit
    for attempt in range(3):
        check_cancelled(stop, 'model request')
        try:
            return _completion_once(
                prompt,
                trace_dir,
                images,
                max_tokens,
                bounded_review=bounded_review,
                stop=stop,
                context=context,
                model=model,
                output_limit=output_limit,
                transport_timeout=transport_timeout,
            )
        except ModelOutputLimitError:
            if not bounded_review or output_limit != initial_limit or attempt == 2:
                raise
            output_limit = (_REVIEW_RESPONSE_RETRY_TOKENS if responses
                            else max(24576, 2 * max_tokens))
        except json.JSONDecodeError:
            if attempt == 2:
                raise


def _model_route(model, suffix):
    route = None
    if model:
        selected_endpoint = urlsplit(llm_base_url(model['url']) + suffix)
        route = {
            'provider': model.get('provider'), 'model': model['model'],
            'api': model.get('api'), 'reasoning_effort': model.get('reasoning_effort'),
            'endpoint': selected_endpoint._replace(
                netloc=selected_endpoint.netloc.rsplit('@', 1)[-1], query='', fragment='').geturl(),
        }
    return route


_NO_RECEIPT = object()


def _saved_completion(trace_dir, model, stop):
    # Nested tasks (e.g. visual fidelity) have independent prompts and receipts.
    previous = [path for path in trace_dir.glob('retry_*/response.json')
                if path.parent.name.removeprefix('retry_').isdigit() and path.is_file()]
    direct = trace_dir / 'response.json'
    if direct.is_file():
        previous.append(direct)
    invalid_json=False
    responses = bool(model and model.get('api') == 'openai-responses')
    suffix = '/responses' if responses else '/chat/completions'
    route = _model_route(model, suffix)
    for path in sorted(previous,key=lambda p:p.stat().st_mtime,reverse=True):
        check_cancelled(stop, 'model response recovery')
        if not _recorded_model_matches(path, route):
            continue
        saved=json.loads(path.read_text(encoding='utf8'))
        if saved.get('done') and saved.get('finish_reason')=='stop':
            try:
                return _parse_saved(saved, path), True, invalid_json
            except json.JSONDecodeError:
                invalid_json = True
    return _NO_RECEIPT, bool(previous), invalid_json


def recorded_completion(trace_dir, *, model=None, stop=None):
    """Read a prior task without issuing a request if no matching receipt exists."""
    saved = _saved_completion(Path(trace_dir), model, stop)[0]
    return None if saved is _NO_RECEIPT else saved


# Execute a single cancellable multimodal model request, reusing valid receipts and logging request/response for recovery support.
def _completion_once(
    prompt,
    trace_dir,
    images,
    max_tokens,
    *,
    bounded_review=False,
    stop=None,
    context=None,
    model=None,
    output_limit=None,
    transport_timeout=None,
):
    check_cancelled(stop, 'model request')
    trace_dir=Path(trace_dir); trace_dir.mkdir(parents=True,exist_ok=True)
    saved, previous, invalid_json = _saved_completion(trace_dir, model, stop)
    if saved is not _NO_RECEIPT:
        return saved
    responses = bool(model and model.get('api') == 'openai-responses')
    suffix = '/responses' if responses else '/chat/completions'
    route = _model_route(model, suffix)
    if previous or (trace_dir/'request.json').exists():
        attempt=1
        while (trace_dir/f'retry_{attempt}').exists():attempt+=1
        trace_dir=trace_dir/f'retry_{attempt}';trace_dir.mkdir()
    if invalid_json:
        prompt+='\nYour previous response was not valid JSON. Return strict JSON only: double-quoted strings and keys, no single-quoted strings or trailing commas. Keep the original task criteria unchanged.'
    scene_review = bounded_review and (trace_dir.name == 'scene_review' or
                                       any(parent.name == 'scene_review' for parent in trace_dir.parents))
    content = [{'type': 'text', 'text': prompt}]
    for path in images:
        check_cancelled(stop, 'model image preparation')
        if scene_review:
            # Full-resolution review images need a smaller wire representation.
            # The captured RGB files and annotations remain the source evidence.
            with Image.open(path) as image, BytesIO() as buffer:
                image.convert('RGB').save(buffer, 'JPEG', quality=95, subsampling=0)
                data = buffer.getvalue()
            mime = 'image/jpeg'
        else:
            data = Path(path).read_bytes()
            mime = 'image/png'
        url = f'data:{mime};base64,' + base64.b64encode(data).decode('ascii')
        content.append({'type': 'image_url', 'image_url': {'url': url}})
    thinking_budget=min(8192,max(1024,max_tokens//2))
    model_id = model['model'] if model else environment_value('BENCHFORGE_MODEL_ID')
    if not model_id:
        raise ValueError('BENCHFORGE_MODEL_ID is required for model-assisted scene review or planning')
    model_url = model['url'] if model else environment_value('BENCHFORGE_MODEL_URL')
    if not model_url:
        raise ValueError('BENCHFORGE_MODEL_URL is required for model-assisted scene review or planning')
    effort = model.get('reasoning_effort') if model else environment_value('BENCHFORGE_MODEL_REASONING_EFFORT')
    token_limit = max(4096, max_tokens + thinking_budget)
    if responses:
        items = [{'type':'input_text', 'text':prompt}, *(
            {'type':'input_image', 'image_url':item['image_url']['url']} for item in content[1:]
        )]
        input_field = 'input'
        token_limit = max(token_limit, output_limit or 0)
        body = {'model': model_id, 'input': [{'role':'user', 'content':items}],
                'max_output_tokens': token_limit, 'stream': True}
        if output_limit:
            body['text'] = {'format': {'type': 'json_object'}}
            body['instructions'] = (
                'Complete all requested checks in one pass and return only the JSON object. '
                'Use the supplied native measurements for established geometry and inspect the '
                'images for requested visual evidence. Keep observations short and specific. '
                'If a required fact cannot be established, record it as unresolved and continue '
                'to the remaining checks. Include every required index and view.'
            )
        if effort:
            body['reasoning'] = {'effort': effort}
    else:
        input_field = 'messages'
        body = {'model':model_id,'messages':[{'role':'user','content':content}],
                'max_tokens':token_limit,'stream':True,'stream_options':{'include_usage':True}}
        if model and 'qwen' not in model_id.lower():
            if effort:
                body['reasoning_effort'] = effort
        else:
            body.update(reasoning_effort=effort or 'xhigh', thinking_token_budget=thinking_budget,
                        temperature=.7, top_p=.9,
                        chat_template_kwargs={'enable_thinking':True,'preserve_thinking':True})
            if effort in ('off', 'none') or bounded_review and not effort:
                # Qwen accepts the template switch directly. The string "none"
                # is not a supported reasoning effort on every compatible endpoint.
                body.pop('reasoning_effort', None)
                body.update(max_tokens=max_tokens, temperature=.2,
                            chat_template_kwargs={'enable_thinking':False})
                body.pop('thinking_token_budget',None)
                token_limit = max_tokens
        token_limit = max(token_limit, output_limit or 0)
        body['max_tokens'] = token_limit
    run_context = RunContext.from_record(context)
    url = llm_base_url(model_url) + suffix
    endpoint=urlsplit(url)
    request_body = json.dumps(body).encode()
    request_record = {
        **body,
        input_field:[{'role':'user','content':prompt}],
        'image_files':[str(p) for p in images],
        'image_mime': 'image/jpeg' if scene_review else 'image/png',
        'request_bytes': len(request_body),
        'endpoint':endpoint._replace(netloc=endpoint.netloc.rsplit('@',1)[-1], query='', fragment='').geturl(),
    }
    if route:
        request_record['model_route'] = route
    if run_context:
        request_record['run_context'] = run_context.to_dict()
    (trace_dir/'request.json').write_text(json.dumps(request_record,ensure_ascii=False,indent=2),encoding='utf8')
    request=urllib.request.Request(url,data=request_body,headers=model_request_headers(model))
    pieces=[];thinking=[];usage={};finish=None;done=False;start=time.time()
    last_progress=0;characters=0;error=None
    headers_seconds = first_event_seconds = None
    provider_response_id = None
    progress_at = time.monotonic()
    wall_start = progress_at
    wall_seconds = (720 if output_limit == _REVIEW_RESPONSE_RETRY_TOKENS else
                    480 if output_limit else 420 if bounded_review else 900)
    try:
        socket_timeout = transport_timeout or (90 if bounded_review else 600)
        with (trace_dir/'stream.jsonl').open('w',encoding='utf8') as trace, urllib.request.urlopen(request,timeout=socket_timeout) as response:
            headers_seconds = time.time() - start
            for raw in response:
                check_cancelled(stop, 'model response stream')
                now=time.time()
                clock = time.monotonic()
                if clock - wall_start > wall_seconds:
                    raise TimeoutError('model wall-time budget exceeded')
                if clock - progress_at > socket_timeout:
                    raise TimeoutError('model stream stopped delivering output')
                line=raw.decode().strip()
                if not line.startswith('data:'): continue
                data=line[5:].strip()
                if data=='[DONE]': done=True; break
                event=json.loads(data)
                response_id = event.get('response', {}).get('id') if responses else event.get('id')
                if isinstance(response_id, str) and response_id:
                    provider_response_id = response_id
                if first_event_seconds is None:
                    first_event_seconds = now - start
                trace.write(json.dumps(event,ensure_ascii=False)+'\n');trace.flush()
                if responses:
                    kind = event.get('type')
                    if (kind in {'response.output_text.delta', 'response.reasoning_summary_text.delta',
                                 'response.reasoning_text.delta'} and event.get('delta')):
                        progress_at = clock
                    if kind == 'response.output_text.delta':
                        part = event.get('delta') or ''
                        pieces.append(part)
                        characters += len(part)
                    elif kind in {'response.completed', 'response.incomplete', 'response.failed'}:
                        final = event['response']
                        usage = final.get('usage') or {}
                        if kind == 'response.failed':
                            detail = (final.get('error') or {}).get('message') or kind
                            raise RuntimeError(f'Model Responses request failed: {detail}')
                        finish = 'stop' if kind == 'response.completed' else (
                            (final.get('incomplete_details') or {}).get('reason') or 'incomplete')
                        if not pieces:
                            pieces.append(_responses_text(final))
                        done = True
                        break
                    elif kind == 'error':
                        raise RuntimeError(f'Model Responses request failed: {event.get("message") or "stream error"}')
                else:
                    if event.get('usage'): usage=event['usage']
                    for choice in event.get('choices',[]):
                        delta=choice.get('delta',{})
                        part = delta.get('content') or ''
                        thought = delta.get('reasoning_content') or delta.get('reasoning') or ''
                        if part or thought or delta.get('tool_calls'):
                            progress_at = clock
                        pieces.append(part)
                        characters += len(part)
                        thinking.append(thought)
                        if choice.get('finish_reason'): finish=choice['finish_reason']
                if scene_review:
                    if now-last_progress>=2:
                        from service_access.progress import record_progress
                        record_progress(trace_dir,'scene_review',generated_characters=characters,elapsed_seconds=round(now-start),message='Reviewing images one by one')
                        last_progress=now
    except Exception as exc:
        error=exc
    finally:
        elapsed = time.time() - start
        response_path = trace_dir/'response.json'
        response_path.write_text(json.dumps({'model':body['model'],'content':''.join(pieces),'reasoning':''.join(thinking),'usage':usage,'finish_reason':finish,'done':done,'seconds':elapsed,'headers_seconds':headers_seconds,'first_event_seconds':first_event_seconds,'provider_response_id':provider_response_id,'error':type(error).__name__ if error else None},ensure_ascii=False,indent=2),encoding='utf8')
        try:
            record_model_call(route or {'model': body['model']}, usage, elapsed,
                              'failed' if error else 'completed',
                              type(error).__name__ if error else None, str(response_path))
        except OSError:
            # Keep a successful provider response usable if telemetry storage is temporarily unavailable.
            pass
    if error:raise error
    text=''.join(pieces)
    if (responses and finish == 'max_output_tokens') or (bounded_review and not responses and finish == 'length'):
        reasoning_details = usage.get('output_tokens_details') or usage.get('completion_tokens_details') or {}
        reasoning = reasoning_details.get('reasoning_tokens')
        raise ModelOutputLimitError(
            f'Model output budget exhausted ({token_limit} tokens, reasoning_tokens={reasoning}); '
            'the scene review JSON was incomplete'
        )
    if not done or finish!='stop' or not text:
        raise ValueError(f'model response incomplete: done={done}, finish_reason={finish}, completion_tokens={usage.get("completion_tokens", usage.get("output_tokens"))}, max_tokens={token_limit}. If length-limited, return compact JSON or field edits when the task accepts them.')
    return _parse_saved({'content':text},trace_dir/'response.json')
