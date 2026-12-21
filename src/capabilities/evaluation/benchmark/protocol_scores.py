"""Offline protocol scoring: no model calls and no pooling incompatible metrics."""
from collections import defaultdict
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from storage.artifacts import read_jsonl as rows
from storage.artifacts import write_jsonl as jsonl
from storage.artifacts import write_json as write
from capabilities.dataset_authoring.answer_contracts import AnswerContractError
from capabilities.dataset_authoring.answer_contracts import validate_answer
from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
from capabilities.dataset_authoring.answer_scoring import (
    _match_detections, iou, iou_3d, match_boxes_3d, parse_direction, same_located_objects, score,
)



# 在计算分数前检查记录必需字段与标识唯一性，拒绝非法提交。
def _index_records(
    records: Iterable[Mapping[str, Any]], *, kind: str, required_fields: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Reject malformed or repeated IDs before any score is calculated."""
    indexed = {}
    for position, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise ValueError(f'{kind} row {position} must be an object')
        item_id = record.get('item_id')
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f'{kind} row {position} requires a nonempty item_id')
        missing = set(required_fields) - record.keys()
        if missing:
            raise ValueError(f'{kind} {item_id} is missing fields: {sorted(missing)}')
        if item_id in indexed:
            raise ValueError(f'Duplicate {kind.lower()} item_id: {item_id}')
        indexed[item_id] = record
    return indexed


def open_interaction(gold, template, *, directory, config, execution_id, capture_store=None, context=None):
    from capabilities.dataset_authoring.retained_interaction import RetainedEpisode

    return RetainedEpisode(gold, template, config, execution_id, capture_store=capture_store)


def interaction_step(gold, template, actions, *, retained=None, step_index=None, expected_state_version=None,
                     answers=None):
    if gold.get('retained_interaction'):
        if retained is None or not isinstance(actions, list) or len(actions) > 1:
            raise ValueError('Retained interaction requires an execution ID and at most one action')
        if 'long_horizon' in retained.declaration:
            from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode

            episode = LongHorizonEpisode(retained)
            if answers is not None:
                if actions:
                    raise ValueError('Submit trajectory answers after the final skill decision')
                episode.seal(answers)
                retained.finish(terminal=True)
                return episode.public_state()
            if not actions:
                return episode.public_state()
            return episode.step(actions[0], step_index=step_index,
                                expected_state_version=expected_state_version)
        if answers is not None:
            raise ValueError('Trajectory answers require a long-horizon task protocol')
        if not actions:
            return retained.initial()
        if step_index is None or expected_state_version is None:
            raise ValueError('Retained actions require step_index and expected_state_version')
        return retained.step(actions[0], step_index=step_index, expected_state_version=expected_state_version)

    from capabilities.dataset_authoring.pipeline_interaction import initial_observation, replay_template
    from capabilities.task_catalog.execution_support import INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, fixed_program

    template_id = template.get('base_template_id', template['id'])
    if template_id not in INTERACTIVE_PROGRAM_IDS or gold.get('oracle_version') != fixed_program(template['id']):
        raise ValueError('The item has no matching published closed-loop program')
    if not isinstance(actions, list):
        raise ValueError('Provide the action prefix as a JSON array')
    parameters = gold['parameters']
    derivation = gold['source_provenance']['derivation']
    if not actions:
        return {'state': 'awaiting_action', 'observation': initial_observation(template_id, parameters, derivation)}
    result = replay_template(template, parameters, derivation, actions)
    step = result['trajectory'][-1]
    public = step['public_response'] if template_id in NATIVE_EPISODES else step['response']
    if 'success' in public:
        public = {**public, 'success': result['success']}
    return {'state': 'completed' if result['done'] else 'awaiting_action',
            'observation': public, 'steps': result['steps'], 'success': result['success']}


# 验证预测提交并输出确定性的逐题分数及汇总指标。
def evaluate(
    args: Mapping[str, Any], directory: str | Path, config: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Validate a prediction submission and write deterministic per-item scores."""
    dataset = Path(args['dataset'])
    authority = _index_records(
        rows(dataset / 'authority.jsonl'),
        kind='Authority',
        required_fields=(
            'answer', 'template_id', 'protocol_id', 'output_kind', 'output_schema', 'scorer_id'
        ),
    )
    if not authority:
        raise ValueError('Authority dataset must contain at least one item')
    if 'interaction_item' in args:
        from capabilities.task_catalog.benchmark import all_templates

        item_id = args['interaction_item']
        if 'predictions' in args or item_id not in authority:
            raise ValueError('Select exactly one existing interaction item without a batch prediction file')
        gold = authority[item_id]
        template, = [row for row in all_templates() if row['id'] == gold['template_id']]
        if gold['protocol_id'] != template['protocol_id']:
            raise ValueError('Published item protocol does not match the template')
        retained = None
        if gold.get('retained_interaction'):
            retained = open_interaction(gold, template, directory=directory, config=config,
                                        execution_id=args.get('execution_id'))
        result = interaction_step(gold, template, args.get('actions', []), retained=retained,
                                  step_index=args.get('step_index'),
                                  expected_state_version=args.get('expected_state_version'), answers=args.get('answers'))
        if retained is not None and result['state'] == 'completed':
            retained.finish()
        return {'item_id': item_id, **result}
    if 'predictions' not in args:
        raise ValueError('Batch evaluation requires a predictions path')
    predictions = _index_records(
        rows(args['predictions']), kind='Prediction', required_fields=('answer',)
    )
    unknown = predictions.keys() - authority.keys()
    if unknown:
        sample = ', '.join(sorted(unknown)[:10])
        raise ValueError(f'Unknown prediction item_id ({len(unknown)}): {sample}')
    from capabilities.task_catalog.benchmark import all_templates
    templates = {template['id']: template for template in all_templates()}
    contracts = {}
    for item_id, gold in authority.items():
        template = templates.get(gold['template_id'])
        if template is None:
            raise ValueError(f"Unknown template_id in authority: {gold['template_id']}")
        if gold['protocol_id'] != template['protocol_id']:
            raise ValueError(f"Protocol mismatch for authority item {item_id}")
        if gold['output_kind'] != template['output_kind']:
            raise ValueError(f"output_kind mismatch for authority item {item_id}")
        if gold['output_schema'] != template['output_schema']:
            raise ValueError(f"output_schema mismatch for authority item {item_id}")
        contract = validate_contract_declaration(template)
        if gold['scorer_id'] != contract['scorer']:
            raise ValueError(f"Scorer mismatch for authority item {item_id}")
        validate_answer(template, gold['answer'])
        contracts[item_id] = template
    failed = {}
    if args.get('failures'):
        failed = {row.get('item_id', row.get('id')): row for row in rows(args['failures'])}
    outcomes, grouped = [], defaultdict(list)
    for gold in authority.values():
        prediction = predictions.get(gold['item_id'])
        if prediction is None:
            failure = failed.get(gold['item_id'])
            if failure is None:
                value = {'success': False, 'metric': 'missing', 'missing': True}
            else:
                infrastructure = failure.get('kind') != 'model_output'
                value = {'success': False, 'metric': 'infrastructure_failure' if infrastructure else 'model_output',
                         'failure_detail': failure.get('error'), 'infrastructure_error': infrastructure,
                         'format_error': not infrastructure, 'scored': not infrastructure,
                         **({'execution_id': failure['execution_id']} if failure.get('execution_id') else {}),
                         **({'task_progress': failure['task_progress']} if failure.get('task_progress') else {})}
                progress = failure.get('task_progress') or {}
                if progress.get('metric') == 'long_horizon':
                    value.update(success=bool(progress['success']), task_receipt_available=True)
        else:
            try:
                if gold.get('retained_interaction'):
                    from capabilities.dataset_authoring.retained_interaction import score_execution

                    answer = prediction['answer']
                    if not isinstance(answer, dict) or set(answer) != {'execution_id'}:
                        raise AnswerContractError('Submit the retained execution_id of the completed native episode')
                    try:
                        value = score_execution(gold, contracts[gold['item_id']], config, answer['execution_id'])
                    except (ValueError, FileNotFoundError) as exc:
                        raise AnswerContractError(str(exc)) from exc
                else:
                    value = score(gold, prediction['answer'], contracts[gold['item_id']])
            except AnswerContractError as exc:
                value = {'success': False, 'metric': contracts[gold['item_id']]['output_kind'],
                         'format_error': True, 'format_error_detail': str(exc)}
            except (OSError, RuntimeError) as exc:
                value = {'success': False, 'metric': 'infrastructure_failure', 'scored': False,
                         'infrastructure_error': True, 'failure_detail': str(exc)}
        row = {'item_id': gold['item_id'], 'template_id': gold['template_id'], **value}
        outcomes.append(row)
        grouped[gold['template_id']].append(row)
    report = {'per_template': {tid: {
                  'count': len(values),
                  'scored': sum(v.get('scored', True) for v in values),
                  'success_rate': (sum(v['success'] for v in values if v.get('scored', True)) /
                                   sum(v.get('scored', True) for v in values)
                                   if any(v.get('scored', True) for v in values) else None),
                  'missing': sum(v.get('missing', False) for v in values),
                  'infrastructure_errors': sum(v.get('infrastructure_error', False) for v in values),
              } for tid, values in grouped.items()},
              'model_api_calls': 0, 'scope': 'exact document measurement variants; no aggregate 27-capability claim',
              'submission': {'validated': True, 'expected_items': len(authority),
                             'submitted_items': len(predictions),
                             'missing_items': len(authority.keys() - predictions.keys()),
                             'format_errors': sum(row.get('format_error', False) for row in outcomes),
                             'missing_policy': 'score_as_failure',
                             'infrastructure_errors': sum(row.get('infrastructure_error', False) for row in outcomes)}}
    for tid, values in grouped.items():
        task_rows = [gold for gold in authority.values() if gold['template_id'] == tid
                     and 'long_horizon' in (gold.get('retained_interaction') or {})]
        if not task_rows:
            continue
        task_ids = {gold['item_id'] for gold in task_rows}
        scores = [value for value in values if value['item_id'] in task_ids]
        eligible = {row['item_id'] for row in scores if row.get('scored', True)}
        total_qa = sum(len(gold['retained_interaction']['long_horizon']['questions']) for gold in task_rows
                       if gold['item_id'] in eligible)
        task_scores = [row for row in scores if row.get('scored', True) or row.get('task_receipt_available')]
        report['per_template'][tid]['long_horizon'] = {
            'episodes': len(task_rows), 'scored_episodes': len(eligible),
            'task_receipts': len(task_scores), 'infrastructure_errors': len(task_rows) - len(eligible),
            'task_success_rate': sum(row['success'] for row in task_scores) / len(task_scores) if task_scores else None,
            'eqa_accuracy': sum(row.get('eqa_correct', 0) for row in scores) / total_qa if total_qa else None,
            'eqa_format_errors': sum(len(row.get('eqa_format_errors', [])) for row in scores),
            'srl': sum(row.get('srl', False) for row in scores) / len(eligible) if eligible else None,
        }
    jsonl(Path(directory)/'scores.jsonl', outcomes)
    write(Path(directory)/'report.json', report)
    return {'report': str(Path(directory)/'report.json'), **report}
