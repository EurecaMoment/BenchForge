"""Persist per-call model token telemetry without storing prompts or responses."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4
import json
import os
import re


_CURRENT_CALL = ContextVar('benchforge_model_call_context', default=None)


@contextmanager
def model_call_scope(run_root, run_id, stage, step_id):
    value = {
        'run_root': str(Path(run_root).resolve()),
        'run_id': run_id,
        'stage': stage,
        'step_id': step_id,
    }
    token = _CURRENT_CALL.set(value)
    try:
        yield
    finally:
        _CURRENT_CALL.reset(token)


def _token_count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _usage_values(usage):
    input_tokens = _token_count(usage.get('input_tokens', usage.get('prompt_tokens')))
    output_tokens = _token_count(usage.get('output_tokens', usage.get('completion_tokens')))
    total_tokens = _token_count(usage.get('total_tokens')) or input_tokens + output_tokens
    input_details = usage.get('input_tokens_details') or usage.get('prompt_tokens_details') or {}
    output_details = usage.get('output_tokens_details') or usage.get('completion_tokens_details') or {}
    cached_tokens = _token_count(input_details.get('cached_tokens', input_details.get('cache_read_input_tokens')))
    reasoning_tokens = _token_count(output_details.get('reasoning_tokens'))
    cache_usage_reported = any(
        key in input_details for key in ('cached_tokens', 'cache_read_input_tokens'))
    return {
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'total_tokens': total_tokens,
        'cached_input_tokens': cached_tokens,
        'reasoning_tokens': reasoning_tokens,
        'cache_usage_reported': cache_usage_reported,
    }


def record_model_call(route, usage, elapsed_seconds, outcome, error_type=None, trace_file=None):
    context = _CURRENT_CALL.get()
    if not context:
        return None
    route = route or {}
    event = {
        'schema': 'benchforge.model-call/v1',
        **context,
        'provider': route.get('provider'),
        'model': route.get('model'),
        'api': route.get('api'),
        'reasoning_effort': route.get('reasoning_effort'),
        'usage': _usage_values(usage or {}),
        'usage_reported': bool(usage),
        'elapsed_seconds': round(max(0.0, float(elapsed_seconds or 0.0)), 3),
        'outcome': outcome,
        'error_type': error_type,
        'trace_file': trace_file,
    }
    safe_stage = re.sub(r'[^A-Za-z0-9_.-]+', '_', context['stage'])
    safe_step = re.sub(r'[^A-Za-z0-9_.-]+', '_', context['step_id'])
    folder = Path(context['run_root']) / 'telemetry' / 'model_calls' / safe_stage / safe_step
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (uuid4().hex + '.json')
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(event, ensure_ascii=False, separators=(',', ':')), encoding='utf8')
    os.replace(temporary, target)
    return str(target)


def _empty_totals():
    return {
        'calls': 0,
        'completed_calls': 0,
        'failed_calls': 0,
        'usage_reported_calls': 0,
        'usage_missing_calls': 0,
        'cache_usage_reported_calls': 0,
        'input_tokens': 0,
        'output_tokens': 0,
        'total_tokens': 0,
        'cached_input_tokens': 0,
        'reasoning_tokens': 0,
        'elapsed_seconds': 0.0,
    }


def _add_event(totals, event):
    totals['calls'] += 1
    totals['completed_calls' if event.get('outcome') == 'completed' else 'failed_calls'] += 1
    if event.get('usage_reported'):
        totals['usage_reported_calls'] += 1
    else:
        totals['usage_missing_calls'] += 1
    usage = event.get('usage') or {}
    if usage.get('cache_usage_reported'):
        totals['cache_usage_reported_calls'] += 1
    for key in ('input_tokens', 'output_tokens', 'total_tokens',
                'cached_input_tokens', 'reasoning_tokens'):
        totals[key] += _token_count(usage.get(key))
    totals['elapsed_seconds'] = round(
        totals['elapsed_seconds'] + max(0.0, float(event.get('elapsed_seconds') or 0.0)), 3)


def summarize_model_calls(run_root, stage=None, step_id=None):
    root = Path(run_root) / 'telemetry' / 'model_calls'
    if stage:
        root /= re.sub(r'[^A-Za-z0-9_.-]+', '_', stage)
    if step_id:
        root /= re.sub(r'[^A-Za-z0-9_.-]+', '_', step_id)
    all_models = _empty_totals()
    qwen = _empty_totals()
    by_stage = {}
    by_model = {}
    if root.is_dir():
        for path in sorted(root.rglob('*.json')):
            try:
                event = json.loads(path.read_text(encoding='utf8'))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            _add_event(all_models, event)
            stage = event.get('stage') or 'unassigned'
            stage_totals = by_stage.setdefault(stage, {'all_models': _empty_totals(), 'qwen': _empty_totals()})
            _add_event(stage_totals['all_models'], event)
            model = event.get('model') or 'unknown'
            by_model.setdefault(model, _empty_totals())
            _add_event(by_model[model], event)
            if 'qwen' in (model + ' ' + str(event.get('provider') or '')).casefold():
                _add_event(qwen, event)
                _add_event(stage_totals['qwen'], event)
    return {
        'schema': 'benchforge.model-usage/v1',
        'all_models': all_models,
        'qwen': qwen,
        'by_stage': by_stage,
        'by_model': by_model,
    }


def combine_model_usage(summaries):
    all_models = _empty_totals()
    qwen = _empty_totals()
    by_stage = {}
    by_model = {}

    def merge(target, source):
        for key in _empty_totals():
            target[key] += source.get(key, 0)
        target['elapsed_seconds'] = round(target['elapsed_seconds'], 3)

    for summary in summaries:
        merge(all_models, summary.get('all_models') or {})
        merge(qwen, summary.get('qwen') or {})
        for stage, values in (summary.get('by_stage') or {}).items():
            target = by_stage.setdefault(stage, {
                'all_models': _empty_totals(), 'qwen': _empty_totals()})
            merge(target['all_models'], values.get('all_models') or {})
            merge(target['qwen'], values.get('qwen') or {})
        for model, values in (summary.get('by_model') or {}).items():
            merge(by_model.setdefault(model, _empty_totals()), values)

    return {
        'schema': 'benchforge.model-usage/v1',
        'all_models': all_models,
        'qwen': qwen,
        'by_stage': by_stage,
        'by_model': by_model,
    }
