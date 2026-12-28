"""Apply the calibration design at the normal real-model evaluation entry point."""
from collections import defaultdict
from pathlib import Path
from statistics import mean

from capabilities.evaluation.benchmark.calibration import (
    FEEDBACK_PARTITIONS, calibrate, pilot_design, pilot_sample, source_interval,
)
from service_access.access_scope import current_access
from storage.artifacts import read_jsonl, write_json
from storage.operation_outputs import logical_path, logical_value, publish_current, trusted_output_path


def model_reference(config):
    ref = {'configured_model': config['model'], 'revision': config.get('revision'),
           'api': config.get('api', 'openai-completions')}
    for key in ('checkpoint', 'reasoning_effort', 'feedback_reasoning_effort', 'max_tokens',
                'temperature', 'top_p', 'seed', 'context_window'):
        if key in config:
            ref[key] = config[key]
    return ref


def _model_identity(config):
    endpoint = config['url'].rstrip('/').removesuffix('/chat/completions').removesuffix('/responses')
    return (endpoint.removesuffix('/v1'), config['model'], config.get('revision'), config.get('checkpoint'))


def prepare_calibration(args, scope, public_path, authority, configs, names):
    from capabilities.dataset_authoring.dataset_bank import input_identity

    explicit = 'calibration' in args
    bank, dataset, selected, _ = scope
    partitions = {item['partition'] for item in (selected or {}).values()}
    trusted_public = public_path == dataset / 'questions.jsonl'
    eligible = (bank is not None and bank['acceptance'] in ('formal_s4_pilot', 'formal_s5') and trusted_public
                and len(partitions) == 1 and partitions <= FEEDBACK_PARTITIONS)
    if not eligible:
        if explicit:
            raise ValueError('Calibration needs an audited development partition or committed S4 pilot and its registered questions.jsonl')
        return None
    # Non-managed exports can produce descriptive reports, but only scoped
    # official receipts are eligible for automatic production feedback.
    if not explicit and current_access() is None:
        return None
    if len({_model_identity(configs[name]) for name in names}) != len(names):
        if explicit:
            raise ValueError('Calibration requires distinct configured model or checkpoint identities')
        return None
    design = pilot_design(args['calibration'] if explicit else {'max_items': len(selected)}, names)
    difficulty = {row['item_id']: row['difficulty'].get('structural_band', '')
                  for row in authority if isinstance(row.get('difficulty'), dict)}
    controls = bank.get('measurement_controls', ())
    sample = pilot_sample(selected, controls, difficulty, design['max_items'], anchors=design['anchors'])
    return {
        'partition': next(iter(partitions)), 'design': design,
        'dataset': str(logical_path(dataset)), 'dataset_snapshot': bank['files'],
        'input_identity': input_identity(bank),
        'acceptance': bank['acceptance'],
        'controls': controls, 'items': {item_id: item for item_id, item in selected.items() if item_id in sample},
        'models': {name: model_reference(configs[name]) for name in names},
        'population_items': len(selected),
    }


def publish_calibration(directory, context, results):
    from storage.benchmark_feedback import save_feedback

    path = Path(directory) / 'measurement-calibration.json'
    matrix = (row for model in results for row in read_jsonl(model['scores']))
    report = calibrate(matrix, context['items'], context['controls'], context['models'],
                       context['design'], accepted=context['acceptance'] == 'formal_s5')
    report.update({key: context[key] for key in (
        'partition', 'dataset', 'dataset_snapshot', 'input_identity', 'acceptance', 'population_items')})
    report['response_artifacts'] = {model['model']: {
        key: model[key] for key in ('scores', 'predictions', 'failures')} for model in results}
    report['usage'] = {model['model']: {key: model[key] for key in ('model_api_calls', 'inference_seconds')}
                       for model in results}
    usable = current_access() is not None and trusted_output_path(path) and any(
        row['complete_source_families'] or row['interface_action'] for row in report['diagnostics'])
    report['production_feedback'] = 'available' if usable else 'report_only'
    report['calibrated_items'] = sum(row['empirical_band'] != 'unknown' for row in report['items'])
    write_json(path, report)
    if usable:
        publish_current([path, *(file for model in report['response_artifacts'].values() for file in model.values())])
        save_feedback(Path(directory).name, logical_value({
            key: report[key] for key in ('schema', 'partition', 'dataset', 'dataset_snapshot', 'input_identity',
                                        'acceptance', 'design', 'models', 'calibrated_items', 'response_artifacts',
                                        'diagnostics')
        } | {'calibration': str(path)}))
    summary = {
        'path': str(path), 'partition': report['partition'], 'items': len(report['items']),
        'calibrated_items': report['calibrated_items'], 'acceptance': report['acceptance'],
        'population_items': report['population_items'], 'production_feedback': report['production_feedback'],
        'model_api_calls': sum(model['model_api_calls'] for model in results),
        'diagnostics': [{key: row[key] for key in (
            'template_id', 'claim', 'scope', 'complete_source_families', 'empirical_bands',
            'panel_contrast', 'contrast_source_families', 'conditional_contrast95',
            'action', 'interface_action')} for row in report['diagnostics'][:12]],
    }
    return summary


def prepare_comparison(args, scope, public_path, configs, names):
    baseline, candidate = args.get('baseline_model'), args.get('candidate_model')
    if (not isinstance(baseline, str) or not isinstance(candidate, str)
            or baseline == candidate or {baseline, candidate} != set(names)
            or _model_identity(configs[baseline]) == _model_identity(configs[candidate])):
        raise ValueError('A progress comparison needs two distinct configured model or checkpoint identities')
    bank, dataset, selected, _ = scope
    partitions = {item['partition'] for item in (selected or {}).values()}
    if (current_access() is None or not bank or bank['acceptance'] != 'formal_s5'
            or len(partitions) != 1 or not partitions <= {'test', 'sealed'}
            or public_path != dataset / 'questions.jsonl'):
        raise ValueError('A progress comparison needs the registered public inputs of one audited held-out partition')
    return {'baseline': baseline, 'candidate': candidate, 'items': selected, 'models': {
        name: model_reference(configs[name]) for name in names}, 'partition': next(iter(partitions)),
        'dataset': str(logical_path(dataset)), 'dataset_snapshot': bank['files']}


def publish_comparison(directory, context, results):
    from capabilities.evaluation.benchmark.calibration import content_outcome, family, measurement_claim

    indexed = {model['model']: {row['item_id']: row for row in read_jsonl(model['scores'])} for model in results}
    before, after = (indexed[context[key]] for key in ('baseline', 'candidate'))
    sources = defaultdict(list)
    expected = defaultdict(int)
    for item_id, item in context['items'].items():
        base, candidate = before[item_id], after[item_id]
        if base['protocol_id'] != candidate['protocol_id']:
            raise ValueError('Paired scoring requires the same protocol version')
        left, right = content_outcome(base), content_outcome(candidate)
        scope, claim = measurement_claim(base if left is not None else candidate, item, True)
        key = (item['template_id'], base['protocol_id'], item['contract_version'], scope, claim)
        expected[key] += 1
        if left is not None and right is not None:
            sources[(key, family(item))].append((right - left, int(candidate['success']) - int(base['success'])))
    scopes = defaultdict(list)
    for (key, _), deltas in sources.items():
        content, strict = zip(*deltas)
        scopes[key].append((len(deltas), mean(content), mean(strict)))
    estimates = []
    for (tid, protocol, version, scope, claim), total in sorted(expected.items()):
        groups = scopes[(tid, protocol, version, scope, claim)]
        effect = mean(content for _, content, _ in groups) if groups else None
        strict = mean(value for _, _, value in groups) if groups else None
        estimates.append({'template_id': tid, 'protocol_id': protocol, 'contract_version': version,
                          'scope': scope, 'claim': claim, 'source_families': len(groups),
                          'pairs': sum(count for count, _, _ in groups), 'expected_pairs': total,
                          'mean_paired_delta': effect, 'strict_delta_on_common_support': strict,
                          'conditional95': source_interval(effect, len(groups))})
    paired = sum(row['pairs'] for row in estimates)
    path = Path(directory) / 'heldout-comparison.json'
    write_json(path, {key: value for key, value in context.items() if key != 'items'} | {
        'schema': 'benchforge.heldout-comparison/v1', 'evidence': 'paired_configured_model_comparison',
        'interval': 'bounded_source_means_hoeffding_assumes_independent_source_families',
        'estimates': estimates, 'eligible_pairs': paired, 'expected_pairs': len(context['items']),
        'score_artifacts': {model['model']: model['scores'] for model in results},
    })
    return {'path': str(path), 'eligible_pairs': paired, 'expected_pairs': len(context['items']),
            'partition': context['partition']}
