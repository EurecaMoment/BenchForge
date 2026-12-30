"""Cross-stage decisions that legacy unit tests evaluated only in isolation."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from capabilities import legacy_input as historic

from capabilities.benchmark_design.requirements import allocation_limits, validate_measurement
from capabilities.dataset_authoring.answer_contracts import scorer_for
from capabilities.dataset_authoring.pipeline_interaction import initial_observation, interaction_turn
from capabilities.dataset_authoring.quantity import evaluate_allocation
from capabilities.evaluation.benchmark.measurement import measurement_report
from capabilities.evaluation.benchmark.reports import model_eval
from capabilities.task_catalog.benchmark import catalog_definitions
from capabilities.task_catalog.execution_support import template_program_binding
from capabilities.task_catalog.measurement_claims import claim_evidence
from pipelines.benchmark.design.supply_solver import solve_supply, supply_slot
from pipelines.benchmark.execution.candidate_pool import record_candidate_attempt
from pipelines.benchmark.execution.decision_policy import initialize_budget
from pipelines.benchmark.execution.delivery_contract import verify_delivery
from pipelines.benchmark.execution.ready_queue import claim_step, refresh_ready_queue, settle_step
from storage.artifacts import jsonl, rows


def test_measurement_rejects_all_decidable_errors_and_accepts_free_text():
    draft = {'objectives': [{'id': 'distance'}, {'id': 'navigation'}],
             'coverage': [{'objective_id': 'distance', 'count': 8}],
             'scoring': {'metrics': [{'template_id': 'D', 'metric': 'choice_id', 'tolerance': '-0.2'}]},
             'quality_gates': [{'id': 'review', 'check': 'blind coverage', 'threshold': '150%'}]}
    errors = validate_measurement(draft, {'D': 'numeric'})
    assert len(errors) == 4
    draft['coverage'].append({'objective_id': 'navigation', 'count': 1})
    draft['scoring']['metrics'][0].update(metric='custom accuracy within tolerance', tolerance='1e-4 m')
    draft['quality_gates'][0]['threshold'] = '95%'
    assert not validate_measurement(draft, {'D': 'numeric'})
    for grouping in (historic.scene_limit_example, historic.alternate_scene_limit_example, 'Questions per scene <= 2', 'at most 2 items per scene'):
        assert allocation_limits({'grouping': grouping}) == {'scene': 2}
    with pytest.raises(ValueError):
        allocation_limits({'limits': {'scene': 3}, 'grouping': historic.scene_limit_example})


def test_joint_layout_direction_and_episode_witness():
    contract = {'limits': {'episode': 1}, 'layout_counts': dict.fromkeys('ABCD', 2),
                'label_counts': {'M': {'left': 4, 'right': 4}}}
    slots = [supply_slot('M', {'native_episode_id': str(i)}, key,
                         label='left' if i % 2 == 0 else 'right')
             for i, key in enumerate('AAABBBCDCD')]
    first = solve_supply(contract, slots[:8], {'M': 8})
    assert first['eligible'] == first['upper_bound'] == 6
    assert first['deficits']['layout/C'] == first['deficits']['layout/D'] == 1
    assert solve_supply({'limits': {'episode': 1}}, slots[:8], {'M': 8})['eligible'] == 8
    final = solve_supply(contract, slots, {'M': 8})
    assert final['solver_status'] == 'feasible'
    assert not final['deficits']
    assert len(set(final['selected'])) == 8
    crossed = [supply_slot('M', {'native_episode_id': episode}, layout)
               for episode, layout in [('1', 'A'), ('1', 'B'), ('2', 'A')]]
    assert solve_supply({'limits': {'episode': 1, 'layout': 1}}, crossed, {'M': 2})['selected'] == [1, 2]


def test_unnamed_layout_quota_discovers_independent_layouts():
    slots = [supply_slot('M', {'native_episode_id': str(i)}, layout)
             for i, layout in enumerate('WXYZAABBCCDD')]
    contract = {'layout_quota': {'layouts': 4, 'items_per_layout': 2}}
    witness = solve_supply(contract, slots, {'M': 8})
    assert witness['solver_status'] == 'feasible'
    assert witness['selected'] == list(range(4, 12))
    witness = solve_supply(contract, slots[:-2], {'M': 8})
    assert witness['solver_status'] == 'infeasible_proven'
    assert witness['eligible'] == 7


def test_explicit_capability_requires_an_executable_measurement():
    from capabilities.benchmark_design.requirements import compile_request

    tid = 'C01-T01'
    template = next(row for row in catalog_definitions() if row['id'] == tid)
    assessment = {'dataset': {}, 'objectives': [{'id': 'distance', 'capability_id': 'N01'}],
                  'coverage': [{'objective_id': 'distance', 'template_id': tid, 'count': 1}]}
    inputs = {'selections': [{'template_ids': [tid], 'count': 1}]}
    assert compile_request(assessment, inputs, {tid: template})['bindings'][0]['measurement']['eligible'] == ['N01']
    assessment['objectives'][0]['capability_id'] = 'N11'
    with pytest.raises(ValueError, match='no executable measurement for N11'):
        compile_request(assessment, inputs, {tid: template})


def test_shared_scene_quota_compiles_one_joint_selection():
    from pipelines.benchmark.design.production_steps import complete_production_steps
    from pipelines.benchmark.design.supply_solver import shared_supply

    contract = {'limits': {'episode': 1}, 'layout_quota': {'layouts': 2, 'items_per_layout': 2}}
    assert shared_supply(contract)
    steps = [{'id': 'questions', 'uses': 'templates.produce'},
             {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}}]
    selections = [{'template_ids': [tid], 'count': 2} for tid in ('A', 'B')]
    steps = complete_production_steps(steps, selections, shared_supply=True)
    assert [step['id'] for step in steps] == ['accepted_scenes', 'collection', 'questions', 'package']
    assert steps[1]['arguments']['validation_contract'] == 'benchforge.observation-collection/v1'


def test_blind_sample_floor_is_frozen_across_shards(tmp_path):
    from capabilities.evaluation.benchmark.delivery_quality import quality_work
    from pipelines.benchmark.execution.delivery_contract import batch_quality
    from storage.artifacts import write

    submissions = []
    questions = []
    answers = {}
    for shard in range(2):
        root = tmp_path / str(shard)
        public = [{'item_id': str(i), 'template_id': 'T', 'split': 'train',
                   'question_presentation': {'stem': 'Measure the distance.', 'context': [], 'conditions': []}}
                  for i in range(shard * 3, shard * 3 + 3)]
        authority = [{'item_id': item['item_id'], 'parameters': {}} for item in public]
        jsonl(root / 'questions.jsonl', public)
        jsonl(root / 'authority.jsonl', authority)
        write(root / 'protocols.json', {'templates': [{'id': 'T'}]})
        submissions.append({'dataset': str(root), 'per_template': {'T': 3}})
        questions.extend(public)
        answers.update({item['item_id']: item for item in authority})
    work, _ = batch_quality(submissions, review_fraction=.4)
    assert work == quality_work(questions, answers, {'T': {'id': 'T'}}, review_fraction=.4)
    assert sum(check['review'] for check in work.values()) == 3


def test_quantity_intervals():
    assert evaluate_allocation({'A': 6}, {'A': 8}, 'best_effort', bounds={'floor': 6})['quantity_status'] == 'partial_by_agreement'
    assert not evaluate_allocation({'A': 5}, {'A': 8}, 'best_effort', bounds={'floor': 6})['delivery_satisfied']
    assert evaluate_allocation({'A': 9}, {'A': 8}, 'minimum')['delivery_satisfied']
    assert not evaluate_allocation({'A': 9}, {'A': 8})['delivery_satisfied']
    assert not evaluate_allocation({'A': 9}, {'A': 8}, 'minimum', bounds={'cap': 8})['delivery_satisfied']


def test_partial_batch_uses_distinct_items_for_overlapping_objectives():
    from pipelines.benchmark.execution.delivery_contract import unmatched_objectives

    contract = {'objectives': [{'id': 'flexible'}, {'id': 'fixed'}],
                'bindings': [{'objective_id': goal, 'template_id': tid}
                             for goal, tid in [('flexible', 'A'), ('flexible', 'B'), ('fixed', 'A')]]}
    assert unmatched_objectives(contract, {'A': 1, 'B': 1}) == set()
    assert unmatched_objectives(contract, {'A': 1}) == {'fixed'}


def test_explicit_scoring_tolerance_honors_only_supported_contract_fields():
    from capabilities.benchmark_design.requirements import scoring_tolerances

    assessment = {'scoring': {'metrics': [{'template_id': 'A', 'tolerance': 'default',
                                         'tolerance_policy': {'absolute': .125, 'relative': .01}}]}}
    expected = {'A': {'absolute': .125, 'relative': .01, 'status': 'requirement_contract'}}
    assert scoring_tolerances(assessment, {'A': 'numeric'}, {'A': {}}) == expected
    with pytest.raises(ValueError, match='absolute tolerance only'):
        scoring_tolerances(assessment, {'A': 'vector3'}, {'A': {}})
    with pytest.raises(ValueError, match='admitted template'):
        scoring_tolerances(assessment, {'A': 'numeric'}, {'A': {'candidate_tolerance': {'absolute': .1}}})


def test_normalized_label_requires_exactly_one_declared_option():
    from capabilities.evaluation.benchmark.protocol_scores import normalized_shorthand

    template = {'id': 'C15-T01', 'output_kind': 'label'}
    gold = {'parameters': {'options': ['left', 'right']}}
    assert normalized_shorthand(' RIGHT ', gold, template) == {'label': 'right'}
    assert normalized_shorthand('My answer could be left or right.', gold, template) is None
    assert normalized_shorthand('I compared the frames.\n{"label":"right"}', gold, template) == {'label': 'right'}
    assert normalized_shorthand('Explanation\n{"label":"left"}\n{"label":"right"}', gold, template) is None
    assert normalized_shorthand('Explanation\n{"label":"left","label":"right"}', gold, template) is None
    assert normalized_shorthand('Explanation\n{"label":"right"}\nMaybe left.', gold, template) is None


def test_joint_supply_fills_rare_labels_with_a_large_saturated_layout():
    contract = {'limits': {'episode': 1}, 'layout_quota': {'layouts': 4, 'items_per_layout': 2},
                'label_counts': {'T': {'left': 4, 'right': 4}}}
    slots = [supply_slot('T', {'native_episode_id': f'crowded-{i}'}, 'crowded', label='left')
             for i in range(129)]
    slots.extend(supply_slot('T', {'native_episode_id': f'{layout}-{label}'}, layout, label=label)
                 for layout in ('a', 'b', 'c', 'd') for label in ('left', 'right'))
    result = solve_supply(contract, slots, {'T': 8})
    assert result['solver_status'] == 'feasible'
    assert result['selected'] == list(range(129, 137))


def test_shards_cannot_hide_choice_position_shortcut(tmp_path):
    outputs = []
    for shard in range(2):
        path = tmp_path / str(shard)
        questions = [{'item_id': str(i+4*shard), 'template_id': 'T', 'output_kind': 'choice',
                      'question_presentation': {'options': ['A: yes', 'B: no']}} for i in range(4)]
        jsonl(path / 'questions.jsonl', questions)
        jsonl(path / 'authority.jsonl', [{**q, 'answer': {'choice_id': 'A'}} for q in questions])
        outputs.append({'uses': 'templates.produce', 'result': {'dataset': str(path)}})
    plan = {'inputs': {'selections': [{'template_ids': ['T'], 'count': 8}]}}
    with pytest.raises(ValueError, match='option_position_shortcut'):
        verify_delivery(plan, outputs, 'S4')


def test_progress_and_recovery_gate(tmp_path):
    receipt = {}
    for gap in (3, 2, 1):
        result = {'items': 4, 'instance_coverage': {'M': {'missing_layouts': gap}},
                  'candidate_pool': {}, 'state': 'needs_evidence'}
        receipt = record_candidate_attempt(result, {'max_batches_without_gain': 2}, receipt)
        assert not receipt['stopped'] and receipt['coverage_gap'] == gap
    plan = {'steps': [{'id': 's', 'uses': 'data.package'}],
            'requirement_contract': {'budget': {'attempts': 2}}}
    state = {'steps': {}}
    initialize_budget(state, plan)
    now = datetime.now(timezone.utc)
    path = tmp_path/'plan.json'
    path.write_text('{}')
    refresh_ready_queue(plan, state, path, now=now)
    first = claim_step(state, 's', 'owner', now=now)
    refresh_ready_queue(plan, state, path, now=now, recover_running=True)
    second = claim_step(state, 's', 'recovered', now=now)
    assert first['execution_id'] == second['execution_id']
    settle_step(state, 's', 'waiting', retryable=True, now=now)
    state['steps']['s'] = {'state': 'waiting'}
    early = refresh_ready_queue(plan, state, path, recover_waiting=True, now=now + timedelta(seconds=14))
    assert early['items']['s']['state'] == 'waiting'
    due = refresh_ready_queue(plan, state, path, recover_waiting=True, now=now + timedelta(seconds=15))
    assert due['items']['s']['state'] == 'ready'
    claim_step(state, 's', 'owner', now=now + timedelta(seconds=15))
    settle_step(state, 's', 'waiting', retryable=True, now=now + timedelta(seconds=15))
    exhausted = refresh_ready_queue(plan, state, path, now=now + timedelta(minutes=2))
    assert exhausted['items']['s']['blocked_by'] == 'budget.attempts'


def test_expired_budget_reconciles_claimed_intent_only(tmp_path):
    steps = [{'id': key, 'uses': 'data.package'} for key in ('claimed', 'new')]
    now = datetime.now(timezone.utc)
    plan = {'steps': steps, 'requirement_contract': {'budget': {'deadline_at': (now + timedelta(seconds=1)).isoformat()}}}
    state = {'steps': {}}
    initialize_budget(state, plan)
    path = tmp_path/'plan.json'
    path.write_text('{}')
    refresh_ready_queue(plan, state, path, now=now)
    first = claim_step(state, 'claimed', 'owner', now=now)['execution_id']
    expired = now + timedelta(seconds=1)
    queue = refresh_ready_queue(plan, state, path, now=expired, recover_running=True)
    assert queue['items']['new']['blocked_by'] == 'budget.deadline_at'
    assert claim_step(state, 'claimed', 'recovered', now=expired)['execution_id'] == first
    state['bindings'] = {'evidence': str(tmp_path/'replacement.jsonl')}
    revised = refresh_ready_queue(plan, state, path, now=expired, recover_running=True)
    assert revised['items']['claimed']['blocked_by'] == 'budget.deadline_at'
    assert state['dispatch_budget']['spent'] == 1
    assert not state['dispatch_budget']['reserved']


def test_two_public_frames_certify_motion_without_a_qwen_question(tmp_path):
    from pipelines.benchmark.execution.source_collection import certified_motion_label
    from storage.artifacts import write

    path = tmp_path/'episode.json'
    matrices = [[[1, 0, 0, x], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]] for x in (0, -.5, 1)]
    write(path, {'schema': 'benchforge.registered-native-trajectory/v2', 'trajectory': [
        {'step': step, 'jobs': {'sensor_capture': f'capture-{step}'}, 'frame': {'camera_world': camera}}
        for step, camera in enumerate(matrices)]})
    stat = path.stat()
    scene = {'native_episodes': [{'id': 'episode', 'path': str(path), 'succeeded': True, 'dt': 1,
                                  'version': [stat.st_size, stat.st_mtime_ns]}]}
    frames = [{'batch_id': 'episode', 'job_id': f'capture-{index}', 'view_id': 'view'}
              for index in range(3)]
    record = {'template_id': 'C15-T01', 'provenance': {'native_episode_id': 'episode',
                                                     'retained_frames': frames[:2]}}
    assert certified_motion_label(record, scene) == 'left'
    record['provenance']['retained_frames'] = [frames[0], frames[2]]
    assert certified_motion_label(record, scene) == 'right'
    record['provenance']['retained_frames'] = frames
    assert certified_motion_label(record, scene) is None


def test_model_receipt_counts_message_parts_and_401_does_not_retry(tmp_path):
    from io import BytesIO
    from urllib.error import HTTPError
    from capabilities.evaluation.benchmark.reports import _model_request
    from storage.artifacts import read

    meter = {'calls': 0}
    config = {'model': 'fixture', 'retries': 1, '_evaluation_meter': meter}
    messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,QQ=='}}]}]
    inputs = [{'kind': 'assessment_input_contract'}, {'representation': 'image'}]
    url = 'http://localhost/v1/chat/completions'
    output = tmp_path/'packet'
    with patch('urllib.request.build_opener') as factory:
        opener = factory.return_value
        opener.open.side_effect = HTTPError(url, 401, 'Unauthorized', None, None)
        with pytest.raises(HTTPError):
            _model_request(messages, config, url, output, 'id', 'fixture', inputs)
        assert opener.open.call_count == 1
        opener.open.side_effect = None
        opener.open.return_value = BytesIO(b'{"choices":[{"message":{"content":"A"}}]}')
        assert _model_request(messages, config, url, output, 'id', 'fixture', inputs) == 'A'
        assert _model_request(messages, config, url, output, 'id', 'fixture', inputs, resume=True) == 'A'
        assert meter['calls'] == 2
    assert read(output.with_suffix('.json'))['images_sent'] == 1


def test_model_queue_refills_before_an_earlier_slow_item_finishes(tmp_path):
    from threading import Event
    from storage.artifacts import read

    public = tmp_path / 'questions.jsonl'
    template = next(row for row in catalog_definitions() if row['id'] == 'C12-T01')
    items = [str(i) for i in range(5)]
    jsonl(public, [{'item_id': item, 'template_id': template['id'], 'question': 'Solve.'} for item in items])
    authority = tmp_path / 'authority.jsonl'
    jsonl(authority, [{'item_id': item, 'template_id': template['id'], 'answer': {'choice_id': 'A'},
                      'scorer_id': scorer_for(template['output_kind']),
                      **{key: template[key] for key in ('output_kind', 'output_schema', 'protocol_id')}}
                     for item in items])
    last_started = Event()

    def request(_messages, config, _url, _path, item, _name, _inputs):
        if item == '0' and not last_started.wait(timeout=3):
            raise RuntimeError('An independent item could not start while the first request was waiting')
        if item == '4':
            last_started.set()
        config['_evaluation_meter']['calls'] += 1
        return {'choice_id': 'A'}

    with patch('capabilities.evaluation.benchmark.reports._model_request', side_effect=request):
        result = model_eval({'public_items': str(public), 'items': str(authority)}, tmp_path / 'out',
                            {'models': {'respondent': {'url': 'http://fixture', 'model': 'fixture',
                                                       'evaluation_concurrency': 2}}})
    assert result['status'] == 'completed'
    assert result['models'][0]['model_api_calls'] == len(items)
    assert read(tmp_path / 'out/model_0/report.json')['model_api_calls'] == len(items)
    assert [row['item_id'] for row in rows(tmp_path / 'out/model_0/predictions.jsonl')] == items


def test_protocol_roundtrip_with_real_program_and_public_feedback(tmp_path):
    templates = {row['id']: row for row in catalog_definitions()}
    choice, pipe = templates['C12-T01'], templates['C70-T01']
    assert 'N11' in claim_evidence(templates['C01-T01'], verified=True)['catalog_only']
    parameters = {'environment': [[[0], [0]], [[], []]], 'budget': 3}
    actions = [{'row': 0, 'col': 0, 'k': 1}, {'row': 0, 'col': 1, 'k': 3}]
    derivation = {'seed': 41, 'actions': actions, 'turn': 1}
    questions, gold = [], []
    for item_id, template in [('bare', choice), ('full', choice), ('pipe', pipe)]:
        questions.append({'item_id': item_id, 'template_id': template['id'], 'question': 'Solve.'})
        gold.append({'item_id': item_id, 'template_id': template['id'], 'answer': {'choice_id': 'A'},
                     'scorer_id': scorer_for(template['output_kind']),
                     **{key: template[key] for key in ('output_kind', 'output_schema', 'protocol_id')}})
    gold[-1].update(answer=interaction_turn(pipe['id'], parameters, derivation),
                    oracle_version=template_program_binding(pipe), parameters=parameters,
                    source_provenance={'derivation': derivation})
    questions[-1]['interaction'] = {'protocol': pipe['id'],
                                     'initial_observation': initial_observation(pipe['id'], parameters, derivation)}
    jsonl(tmp_path/'questions.jsonl', questions)
    jsonl(tmp_path/'authority.jsonl', gold)
    with patch('capabilities.evaluation.benchmark.reports._model_request',
               side_effect=['A', {'choice_id': 'A'}, *((action, False) for action in actions)]) as request:
        model_eval({'public_items': str(tmp_path/'questions.jsonl'), 'items': str(tmp_path/'authority.jsonl')},
                   tmp_path/'out', {'models': {'respondent': {'url': 'http://fixture', 'model': 'fixture',
                                                               'evaluation_concurrency': 1}}})
    assert 'choice_id' in request.call_args_list[0].args[0][0]['content'][0]['text']
    feedback = request.call_args_list[3].args[0][0]['content'][-1]['text']
    from json import JSONDecoder

    packet, _ = JSONDecoder().raw_decode(feedback)
    assert packet['observation']['steps'] == 1 and 'derivation' not in feedback
    bare, full, interaction = rows(tmp_path/'out/model_0/scores.jsonl')
    assert bare['format_error'] and bare['normalized_success'] and not bare['success']
    assert full['success'] and interaction['success'] and interaction['execution_mode'] == 'feedback_steps'
    assert interaction['model'] == 'respondent'


def test_measurement_uses_common_scored_support():
    panel = {'a': [{'id': '1', 'score': 1, 'success': True}, {'id': '2', 'score': 0, 'scored': False}],
             'b': [{'id': '1', 'score': 0, 'success': False}, {'id': '2', 'score': 1, 'success': True}]}
    result = measurement_report(panel, lambda row: row['id'], {'high': ['a'], 'low': ['b']})
    assert result['common_scored_items'] == 1
    assert result['discrimination']['estimates'][0]['difference'] == 1
