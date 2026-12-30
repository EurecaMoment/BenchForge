"""Offline protocol scoring: no model calls and no pooling incompatible metrics."""
from collections import defaultdict
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
import json
from pathlib import Path
import re
from typing import Any
from storage.artifacts import read as read_json
from storage.artifacts import read_jsonl as rows
from storage.artifacts import write_jsonl as jsonl
from storage.artifacts import write_json as write
from capabilities.dataset_authoring.answer_contracts import AnswerContractError
from capabilities.dataset_authoring.answer_contracts import validate_answer
from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
from capabilities.dataset_authoring.answer_scoring import (
    _match_detections, iou, iou_3d, match_boxes_3d, parse_direction, same_located_objects, score,
)



# Validate required fields and identifier uniqueness in records before scoring, rejecting illegal submissions.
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


def evaluation_templates(dataset, template_ids, *, read_contract=None, frozen=False):
    """Resolve plan-local V3 from the packaged private contract for this dataset."""
    from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
    from capabilities.task_catalog.composed_templates import V3_SCHEMA, merge_composition_observations
    from capabilities.task_catalog.template_admission import check_tolerance, design_for, matches_revision

    templates = {template['id']: template for template in all_templates()}
    contract_path = Path(dataset) / 'protocols.json'
    if not contract_path.is_file():
        if frozen:
            raise ValueError('A question bank requires its packaged template contracts')
        return templates
    payload = (read_contract or read_json)(contract_path)
    seen = set()
    bases = None
    for entry in payload.get('templates', ()):
        if not isinstance(entry, dict) or entry.get('id') not in template_ids:
            continue
        tid = entry['id']
        if tid in seen:
            raise ValueError(f'Duplicate template in the frozen dataset contract: {tid}')
        seen.add(tid)
        design = entry.get('candidate_design')
        if not isinstance(design, dict) or design.get('schema') != V3_SCHEMA:
            if frozen:
                validate_contract_declaration(entry)
                templates[tid] = entry
            continue
        if bases is None:
            bases = catalog_definitions()
        compiled = design_for(design, bases)
        tolerance = entry.get('candidate_tolerance')
        check_tolerance(compiled, tolerance)
        expected = {**compiled, 'id': tid, 'candidate_tolerance': tolerance}
        if 'observation_requirements' in entry:
            expected['observation_requirements'] = merge_composition_observations(
                tid, compiled.get('observation_requirements', {}), entry['observation_requirements'],
            )
        if not matches_revision(compiled, tid) or entry != expected:
            raise ValueError(f'Invalid frozen evaluation template: {tid}')
        if tid in templates and templates[tid] != expected:
            raise ValueError(f'Frozen template conflicts with registered template: {tid}')
        templates[tid] = expected
    if frozen and set(template_ids) != seen:
        raise ValueError('Question bank template is missing from the packaged contracts')
    return templates


def open_interaction(gold, template, *, directory, config, execution_id, capture_store=None, context=None):
    from capabilities.dataset_authoring.retained_interaction import RetainedEpisode

    return RetainedEpisode(gold, template, config, execution_id, capture_store=capture_store)


def interaction_step(gold, template, actions, *, retained=None, step_index=None, expected_state_version=None,
                     answers=None):
    if template.get('output_kind') == 'world_result':
        from capabilities.dataset_authoring.world_replay import WorldEpisode

        if answers is not None or retained is not None or not template['protocol']['interaction_required']:
            raise ValueError('A world interaction requires an interactive template and an action prefix')
        return WorldEpisode.from_gold(gold, template).replay(actions)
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
    from capabilities.task_catalog.execution_support import template_program_binding
    from capabilities.task_catalog.interactive_programs import INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, controller_id

    template_id = controller_id(template)
    if template_id not in INTERACTIVE_PROGRAM_IDS or gold.get('oracle_version') != template_program_binding(template):
        raise ValueError('The item has no matching published closed-loop program')
    if not isinstance(actions, list):
        raise ValueError('Provide the action prefix as a JSON array')
    parameters = gold['parameters']
    derivation = gold['source_provenance']['derivation']
    projection = gold.get('navigation_public_projection')
    if projection:
        from capabilities.dataset_authoring.navigation_public import SUPPORTED_PROJECTIONS, project_observation
        if projection not in SUPPORTED_PROJECTIONS:
            raise ValueError('Unrecognized public navigation projection')
    if not actions:
        observation = initial_observation(template_id, parameters, derivation)
        if projection:
            observation = project_observation(derivation, observation)
        return {'state': 'awaiting_action', 'observation': observation}
    result = replay_template(template, parameters, derivation, actions)
    step = result['trajectory'][-1]
    public = step['public_response'] if template_id in NATIVE_EPISODES else step['response']
    if 'success' in public:
        public = {**public, 'success': result['success']}
    if projection:
        public = project_observation(derivation, public)
    return {'state': 'completed' if result['done'] else 'awaiting_action',
            'observation': public, 'steps': result['steps'], 'success': result['success']}


def _development_items(dataset, partition):
    from service_access.access_scope import current_access
    from storage.dataset_partitions import read_partitions
    from storage.files import safe_path

    access = current_access()
    if access is None:
        return None
    if partition != 'dev':
        raise ValueError('Managed evaluation requires an accepted publication or an explicit dev partition')
    public = rows(safe_path(dataset, 'questions.jsonl', must_exist=True))
    questions = _index_records(public, kind='Development', required_fields=('split', 'scene_group_id'))
    authority = rows(safe_path(dataset, 'authority.jsonl', must_exist=True))
    sources = {row['item_id']: row.get('source_keys') for row in authority}
    groups = {key for item, row in questions.items() for key in (sources.get(item) or [row['scene_group_id']])}
    actual = read_partitions(access.root_path, groups)
    if not groups or any(row['split'] != 'dev' for row in questions.values()) or any(
            actual.get(group) != 'dev' for group in groups):
        raise ValueError('Managed development dataset has unverified source partitions')
    return questions.keys()


# Verify prediction submission and output deterministic per-question scores and aggregate metrics.
def normalized_shorthand(answer, gold, template):
    """Recover an explicit choice or label without changing the strict score."""
    if not isinstance(answer, str):
        return None
    answer = answer.strip()
    field = {'choice': 'choice_id', 'label': 'label'}.get(template['output_kind'])
    if not field:
        return None
    if '\n' in answer:
        # A standalone final JSON object is an explicit answer. Keep raw
        # text and reject conflicting or ambiguous structured submissions.
        lines = answer.splitlines()
        if lines[-1].strip() == '```' and len(lines) >= 3 and lines[-3].strip() in ('```', '```json'):
            lines.pop()
        values = []
        for line in lines:
            line = line.strip()
            if not line.startswith('{') or not line.endswith('}'):
                continue
            try:
                fields = json.loads(line, object_pairs_hook=list)
            except ValueError:
                return None
            if len(fields) != 1 or fields[0][0] != field or not isinstance(fields[0][1], str):
                return None
            values.append((line, fields[0][1]))
        if values and values[-1][0] == lines[-1].strip() and len({value for _, value in values}) == 1:
            return {field: values[-1][1]}
        return None
    if field == 'choice_id' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,31}', answer):
        return {field: answer}
    if template['output_kind'] == 'label':
        from capabilities.dataset_authoring.legacy_answers import canonical_label

        tid = template.get('base_template_id', template['id'])
        options = (gold.get('parameters') or {}).get('options', ())
        matches = {canonical_label(tid, option) for option in options
                   if isinstance(option, str) and option.strip().casefold() == answer.strip().casefold()}
        if len(matches) == 1:
            return {'label': matches.pop()}
    return None


def evaluation_scope(args, *, allow_pilot=False):
    """Resolve a publication and authorized item membership before model inference."""
    from capabilities.dataset_authoring.dataset_bank import resolve_bank, select_items
    from storage.dataset_partitions import canonical_partition

    bank, dataset = resolve_bank(args['dataset'])
    selected = None
    if bank is not None:
        if bank['layout'] != 'dataset':
            raise ValueError('Protocol scoring requires a frozen protocols.json and item-indexed authority')
        partition = args.get('partition')
        if partition is not None:
            partition = canonical_partition(partition)
        purpose = 'calibration' if allow_pilot and bank['acceptance'] == 's4_pilot' else 'evaluation'
        selected = {row['id']: row for row in select_items(
            bank, purpose=purpose, template_ids=args.get('template_ids', ()),
        ) if partition is None or row['partition'] == partition}
    development = _development_items(dataset, args.get('partition')) if bank is None else None
    return bank, dataset, selected, development


def evaluate(
    args: Mapping[str, Any], directory: str | Path, config: Mapping[str, Any] | None = None,
    *, model_api_calls: int = 0, prepared=None, sample_ids=None, template_contracts=None,
) -> dict[str, Any]:
    """Validate a prediction submission and write deterministic per-item scores."""
    bank, dataset, selected, development = prepared if prepared is not None else evaluation_scope(args)
    acceptance = bank['acceptance'] if bank is not None else 'development'
    authority = _index_records(
        rows(dataset / 'authority.jsonl'),
        kind='Authority',
        required_fields=(
            'answer', 'template_id', 'protocol_id', 'output_kind', 'output_schema', 'scorer_id'
        ),
    )
    if development is not None:
        if development != authority.keys():
            raise ValueError('Development authority must match its verified public questions')
        wanted = set(args.get('template_ids', ()))
        if wanted:
            authority = {item_id: row for item_id, row in authority.items() if row['template_id'] in wanted}
    if selected is not None:
        if any(item_id not in authority or authority[item_id]['template_id'] != item['template_id']
               for item_id, item in selected.items()):
            raise ValueError('Question bank selection does not match its authority items')
        authority = {item_id: {**authority[item_id], 'contract_id': item['contract_id'],
                               'contract_version': item['contract_version']}
                     for item_id, item in selected.items()}
    if sample_ids is not None:
        if not sample_ids <= authority.keys():
            raise ValueError('Evaluation sample must be part of the authorized scoring cohort')
        authority = {item_id: gold for item_id, gold in authority.items() if item_id in sample_ids}
    if not authority:
        raise ValueError('Authority dataset must contain at least one item')
    if 'interaction_item' in args:
        item_id = args['interaction_item']
        if 'predictions' in args or item_id not in authority:
            raise ValueError('Select exactly one existing interaction item without a batch prediction file')
        gold = authority[item_id]
        templates = evaluation_templates(dataset, {gold['template_id']}, frozen=selected is not None)
        template = templates.get(gold['template_id'])
        if template is None:
            raise ValueError(f"Unknown template_id in authority: {gold['template_id']}")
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
        return {'item_id': item_id, 'dataset_acceptance': acceptance, **result}
    if 'predictions' not in args:
        raise ValueError('Batch evaluation requires a predictions path')
    predictions = _index_records(
        rows(args['predictions']), kind='Prediction', required_fields=('answer',)
    )
    unknown = predictions.keys() - authority.keys()
    if unknown:
        sample = ', '.join(sorted(unknown)[:10])
        raise ValueError(f'Unknown prediction item_id ({len(unknown)}): {sample}')
    templates = template_contracts if template_contracts is not None else evaluation_templates(
        dataset, {gold['template_id'] for gold in authority.values()},
        frozen=selected is not None or (dataset / 'protocols.json').is_file())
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
    from capabilities.task_catalog.measurement_claims import claim_evidence

    outcomes, grouped = [], defaultdict(list)
    for gold in authority.values():
        item_id = gold['item_id']
        prediction = predictions.get(item_id)
        failure = failed.get(item_id)
        scored_template = contracts[item_id]
        if prediction is None:
            if failure is None:
                value = {'success': False, 'metric': 'missing', 'missing': True}
            else:
                kind = failure.get('kind')
                unsupported = kind == 'input_unsupported'
                illegal = kind == 'illegal_action'
                infrastructure = kind not in ('input_unsupported', 'model_output', 'illegal_action')
                metric = 'infrastructure_failure' if infrastructure else kind
                value = {'success': False, 'metric': metric,
                         'failure_detail': failure.get('error'), 'infrastructure_error': infrastructure,
                         **({'input_unsupported': True} if unsupported else {}),
                         **({'illegal_action': True} if illegal else {}),
                         'format_error': kind == 'model_output', 'scored': not (infrastructure or unsupported),
                         **({'execution_id': failure['execution_id']} if failure.get('execution_id') else {}),
                         **({'task_progress': failure['task_progress']} if failure.get('task_progress') else {})}
                progress = failure.get('task_progress') or {}
                if progress.get('metric') == 'long_horizon':
                    value.update(success=bool(progress['success']), task_receipt_available=True)
        else:
            try:
                value = score(gold, prediction['answer'], scored_template, config=config)
            except AnswerContractError as exc:
                value = {'success': False, 'metric': scored_template['output_kind'],
                         'format_error': True, 'format_error_detail': str(exc)}
                shorthand = normalized_shorthand(prediction['answer'], gold, scored_template)
                if shorthand is not None:
                    try:
                        normalized = score(gold, shorthand, scored_template, config=config)
                    except AnswerContractError:
                        pass
                    else:
                        value['normalized_success'] = normalized['success']
                        value['normalized_answer'] = shorthand
            except (OSError, RuntimeError) as exc:
                value = {'success': False, 'metric': 'infrastructure_failure', 'scored': False,
                         'infrastructure_error': True, 'failure_detail': str(exc)}
        source = prediction or failure or {}
        verified = acceptance == 's5_audited' and value.get('scored', True) and prediction is not None
        row = {'item_id': item_id, 'template_id': gold['template_id'],
               'protocol_id': gold['protocol_id'],
               'claim_evidence': claim_evidence(scored_template, verified=verified),
               **({'item_measurement': claim_evidence(scored_template, verified=True)}
                  if acceptance == 's5_audited' and not verified else {}),
               'difficulty': (gold['difficulty'].get('structural_band', 'unmeasured')
                              if isinstance(gold.get('difficulty'), dict) else 'unmeasured'),
               'dataset_acceptance': acceptance,
               'model': args.get('model') or source.get('model') or 'submitted_predictions',
               'score': value.get('score', float(value['success'])),
               'present': prediction is not None,
               **({'execution_mode': source['execution_mode']} if source.get('execution_mode') else {}),
               **{k: source[k] for k in ('format_retries', 'normalized_actions') if k in source},
               **({'model_ref': args['model_ref']} if args.get('model_ref') else {}), **value}
        outcomes.append(row)
        grouped[gold['template_id']].append(row)
    report = {'dataset_acceptance': acceptance, 'per_template': {tid: {
                  'count': len(values),
                  'scored': sum(v.get('scored', True) for v in values),
                  'success_rate': (sum(v['success'] for v in values if v.get('scored', True)) /
                                   sum(v.get('scored', True) for v in values)
                                   if any(v.get('scored', True) for v in values) else None),
                  'missing': sum(v.get('missing', False) for v in values),
                  'format_errors': sum(v.get('format_error', False) for v in values),
                  'infrastructure_errors': sum(v.get('infrastructure_error', False) for v in values),
                  **({'normalized_success_rate': sum(v.get('normalized_success', v['success'])
                                                    for v in values if v.get('scored', True)) /
                                                sum(v.get('scored', True) for v in values)}
                     if any('normalized_success' in v for v in values) else {}),
                  **({'input_unsupported': sum(v.get('input_unsupported', False) for v in values)}
                     if any(v.get('input_unsupported') for v in values) else {}),
              } for tid, values in grouped.items()},
              'model_api_calls': model_api_calls, 'scope': 'exact document measurement variants; no aggregate 27-capability claim',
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
    from capabilities.evaluation.benchmark.measurement import score_summary

    report['execution'] = score_summary(outcomes)
    if any(row.get('execution_mode') == 'feedback_steps' for row in outcomes):
        report['execution'].update(
            illegal_actions=sum(row.get('illegal_action', False) for row in outcomes),
            format_retries=sum(row.get('format_retries', 0) for row in outcomes),
            normalized_actions=sum(row.get('normalized_actions', 0) for row in outcomes),
        )
    report['execution']['answered'] = len(predictions)
    report['execution']['successful'] = sum(row['success'] for row in outcomes if row.get('scored', True))
    jsonl(Path(directory)/'scores.jsonl', outcomes)
    write(Path(directory)/'report.json', report)
    return {'report': str(Path(directory)/'report.json'), **report}
