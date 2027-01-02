"""Model-based functional tests, with the GPU and LLM replaced at the service boundary."""

from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from capabilities.evaluation.benchmark import delivery_quality as quality
from pipelines.benchmark.execution.decision_policy import initialize_budget
from pipelines.benchmark.execution.candidate_pool import accepted_view_batch
from pipelines.benchmark.execution.decision_state import transition
from pipelines.benchmark.execution.delivery_contract import (
    bind_quality_slots,
    retain_quality_slots,
    verify_delivery,
)
from pipelines.benchmark.execution.ready_queue import claim_step, refresh_ready_queue, settle_step
from pipelines.benchmark.execution.recovery_tasks import readiness_tasks
from pipelines.benchmark.execution.runner import run
from pipelines.benchmark.execution.s4_revisions import retained_counts
from storage.artifacts import rows, write
from storage.review_progress import check_reason, checked
from tests.test_counterfactual_proofs import sample
from tests.test_pipeline_shard_recovery import production_runner, two_shard_plan
from tests.test_production_repair_progress import collection
from tests.test_recovery_handles import control_recovery, production
from tests.test_s4_row_revisions import revision, write_rows
from storage.file_versions import file_version
from tests.test_slot_evidence_revisions import source_receipt
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.execution.source_collection import (
    observation_identity,
    require_collected_question_sources,
)


@pytest.mark.parametrize('mode', ['automatic', 'manual'])
@pytest.mark.parametrize('n', [1, 3, 10])
def test_stage_gate_is_stable_across_polling_retries_and_pause(mode, n):
    row = {
        'policy_version': 1,
        'state': 'waiting_user',
        'deadline': 0,
        'progress': {'continuation_mode': mode, 'pending_check': True, 'rounds': []},
    }
    for i in range(n + 1):
        now = 100 + i
        for paused in ['paused', 'needs_input']:
            assert check_reason(dict(row, state=paused), now, retry=True) is None
        reason = check_reason(row, now, retry=i > 0)
        assert reason
        state, end, progress = checked(row, reason, {'passed': i == n}, now)
        row.update(state=state, deadline=end, progress=progress)
        row = json.loads(json.dumps(row))
        if i != n:
            assert state == 'check_failed'
            assert check_reason(row, 9999999) is None
    assert state == ('elapsed' if mode == 'automatic' else 'waiting_user')


@pytest.mark.parametrize('parallel', [1, 2, 4, 16])
@pytest.mark.parametrize('seed', [31, 317, 1009])
def test_scheduler_restarts_reordering_and_redundant_results(tmp_path, parallel, seed):
    rng = random.Random(seed)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    plan_file = tmp_path / 'plan.json'
    plan = {
        'requirement_contract': {'budget': {'attempts': 48, 'concurrency': parallel}},
        'steps': [],
    }
    parents = {}
    for shard in range(16):
        previous = None
        for op in ('collection.validate', 'templates.produce', 'data.package'):
            name = op.split('.')[0] + str(shard)
            args = {} if previous is None else {'input': '$' + previous + '.dataset'}
            plan['steps'].append({'id': name, 'uses': op, 'arguments': args})
            parents[name] = previous
            previous = name
    write(plan_file, plan)
    state = {'steps': {}}
    initialize_budget(state, plan)
    done, launched = set(), {}
    # Independently compute enabled steps. The runner may choose any of them.
    for tick in range(60):
        now += timedelta(seconds=1)
        eligible = {
            s for s, parent in parents.items() if s not in done and (not parent or parent in done)
        }
        queue = refresh_ready_queue(plan, state, plan_file, workspace=tmp_path, now=now)['items']
        assert {name for name, v in queue.items() if v['state'] == 'ready'} == eligible
        order = sorted(eligible)
        rng.shuffle(order)
        picked = order[:parallel]
        for name in picked:
            entry = claim_step(state, name, 'worker', now=now)
            launched[name] = entry['execution_id']
        if len(order) > parallel:
            with pytest.raises(ValueError, match='concurrency'):
                claim_step(state, order[parallel], 'overbooked', now=now)
        if tick % 3 == 0:
            state = json.loads(json.dumps(state))
            initialize_budget(state, plan)
            refresh_ready_queue(
                plan, state, plan_file, workspace=tmp_path, recover_running=True, now=now
            )
            for name in picked:
                assert claim_step(state, name, 'resumed', now=now)['execution_id'] == launched[name]
        rng.shuffle(picked)
        for name in picked:
            state['steps'][name] = {'state': 'completed', 'result': {'dataset': name}}
            settle_step(state, name, 'completed', now=now)
            done.add(name)
            if name == picked[0]:
                with pytest.raises(ValueError, match='duplicate'):
                    settle_step(state, name, 'completed', now=now)
        ledger = state['dispatch_budget']
        assert ledger['spent'] == len(done) and not ledger['reserved']
        if done == set(parents):
            break
    assert len(done) == len(set(launched.values())) == 48


@pytest.mark.parametrize('failure', ['collection', 'questions', 'package'])
@pytest.mark.parametrize('shard', [1, 2])
def test_two_shard_injected_delay_and_recovery(tmp_path, failure, shard):
    target = f'{failure}_{shard}'
    other = f'package_{3 - shard}'
    ledger = tmp_path / 'accepted.jsonl'
    ledger.write_text('{}')
    plan = two_shard_plan(tmp_path, ledger)
    args = {'plan': str(plan), 'run': str(tmp_path / 'run'), '_workspace': str(tmp_path)}
    calls = []

    def simulate(step, *unused):
        name = step['id']
        calls.append(name)
        if name == target and calls.count(target) == 1:
            raise TimeoutError('one-shot provider delay')
        if step['uses'] == 'scene.acceptance':
            return {'scene_sources': []}
        if name.startswith('collection_'):
            return {
                'state': 'completed',
                'evidence': str(ledger),
                'collection_revision': 'frozen',
                'evidence_version': [ledger.stat().st_size, ledger.stat().st_mtime_ns],
            }
        if name.startswith('questions_'):
            return {'state': 'completed', 'dataset': str(tmp_path / name)}
        return {'state': 'completed', 'count': 1}

    # This test checks dispatch only. No mock release is counted as delivery.
    with production_runner(simulate), patch('pipelines.benchmark.execution.runner.verify_delivery'):
        first = run(args, tmp_path)
        assert first['steps'][other]['state'] == 'completed'
        second = run(args, tmp_path)
        assert second['steps'][other] == first['steps'][other]
        assert second['steps'][target]['state'] == 'completed'
        expected = Counter(step['id'] for step in json.loads(plan.read_text())['steps'])
        expected[target] += 1
        assert Counter(calls) == expected


@pytest.mark.parametrize('n', [10, 40, 100, 200])
@pytest.mark.parametrize('mode', ['exact', 'minimum'])
def test_excess_in_one_template_and_other_template_catchup(tmp_path, mode, n):
    plan, state = production(tmp_path)
    plan['requirement_contract']['quantity']['mode'] = mode
    plan['inputs']['selections'] = [
        {'template_ids': [key], 'count': n // 2} for key in ('C01-T01', 'C01-T02')
    ]
    plan['steps'][0]['arguments'].pop('evidence_template')
    result = state['steps']['collect']['result']
    result.update(
        required_items=n,
        per_template={'C01-T01': n // 2, 'C01-T02': 0},
        shortfall={'C01-T02': n // 2},
    )
    before = transition(plan, state)['decision']
    for extra in (1, n, n * 10):
        result['per_template']['C01-T01'] = n // 2 + extra
        view = transition(plan, state)['decision']
        assert view['certified_coverage'] == n // 2
        assert view['recovery_revision'] == before['recovery_revision']
        assert view['delivered'] == 0
    for recovered in (1, n // 2 - 1, n // 2):
        result['per_template']['C01-T02'] = recovered
        result['shortfall'] = {'C01-T02': n // 2 - recovered}
        view = transition(plan, state)['decision']
        assert view['certified_coverage'] == n // 2 + recovered
        assert view['delivered'] == 0 and view['authored'] == 0


@pytest.mark.parametrize('size', [10, 41, 100, 200])
@pytest.mark.parametrize('field', ['evidence_id', 'revision', 'evidence_row_id'])
def test_shuffled_evidence_one_change_then_corrected(tmp_path, field, size):
    templates = all_templates()[:size]
    collection, candidates = source_receipt(tmp_path, templates)
    rng = random.Random(size)
    rng.shuffle(candidates)
    wrong = rng.randrange(size)
    original = deepcopy(candidates)
    candidates[wrong]['provenance'][field] = 99 if field == 'revision' else 'changed'
    path = tmp_path / 'proposed.jsonl'
    for proposal, expected in ((candidates, size - 1), (original, size)):
        path.write_text(''.join(json.dumps(row) + '\n' for row in proposal))
        excluded = []
        accepted = require_collected_question_sources(path, collection, excluded=excluded)
        assert len(accepted) == expected
        assert [r['record'] for r in excluded] == ([wrong + 1] if expected < size else [])
        assert [r['evidence_id'] for _, r in accepted] == [
            source['provenance']['evidence_id']
            for i, source in enumerate(original)
            if expected == size or i != wrong
        ]


@pytest.mark.parametrize(
    'kind',
    [
        'native_container_geometry',
        'native_body_tracks',
        'public_view_binding',
        'native_entity_geometry',
        'shared_visible_landmark',
    ],
)
def test_source_exhaustion_redirects_to_collection(kind):
    collect = {'id': 'collect', 'uses': 'collection.validate', 'arguments': {}}
    draft = {
        'id': 'draft',
        'uses': 'templates.produce',
        'arguments': {'evidence': '$collect.evidence'},
    }
    plan = {'steps': [collect, draft], 'inputs': {}, 'assessment': {}}
    issue = {
        'record': 1,
        'template_id': 'C01-T01',
        'evidence_row_id': 'r1',
        'check': 'missing_source',
        'dependency': {'kind': kind, 'available': 0, 'required': 1, 'checked_views': 3},
    }
    state = {
        'steps': {
            'collect': {'state': 'completed', 'result': {}},
            'draft': {
                'state': 'needs_input',
                'result': {'state': 'needs_input', 'issues': [issue]},
            },
        }
    }
    (work,) = readiness_tasks(plan, state)
    assert work['operation'] == 'replace_collection_evidence' and work['target_step'] == 'collect'
    assert work['completion']['requires'] == ['evidence']


@pytest.mark.parametrize('seed', [13, 41, 80, 234, 490])
def test_delta_reordering_group_invalidation_and_disk_resume(revision, seed):
    original, state, docs, submit = revision
    rng = random.Random(seed)
    batch = deepcopy(original)
    selected = rng.choice([0, 1, 2, 3])
    batch[selected]['parameters'] = {'value': seed}
    rng.shuffle(batch)
    state['bindings'] = submit(batch)
    state = json.loads(json.dumps(state))
    expected = {'other': 2 - int(selected >= 2)}
    assert retained_counts(state, 'q', docs) == expected
    merged = rows(state['bindings']['question_evidence_by_step']['q'])
    assert len(merged) == 4
    for i, row in enumerate(merged):
        if i != selected:
            assert row == original[i]
        else:
            assert row['parameters']['value'] == seed


@pytest.mark.parametrize('role', ['review', 'control', 'ablation'])
@pytest.mark.parametrize('replacement', ['new_item', 'lost_slot', 'other_template'])
def test_sample_duty_follows_frozen_slot(tmp_path, role, replacement):
    _, state = control_recovery(tmp_path, tmp_path)
    report = tmp_path / 'sample.json'
    write(report, {'sample': {'A': {}, 'B': {role: True}}})
    retain_quality_slots(state, 'draft', 'publish', str(report))
    retained = json.loads(json.dumps(state['quality_slots']['draft']))
    scope = {'slots': deepcopy(retained['links'])}
    if replacement == 'new_item':
        scope['slots']['goal:2']['item_id'] = 'B-new'
        bind_quality_slots(scope, retained)
        duties = scope['quality_slots']
        assert duties['goal:2'][role] and not duties['goal:2']['unchanged']
        assert duties['goal:1']['unchanged']
    else:
        if replacement == 'lost_slot':
            del scope['slots']['goal:2']
        else:
            scope['slots']['goal:2']['template_id'] = 'unrelated'
        with pytest.raises(ValueError, match='original measurement slot'):
            bind_quality_slots(scope, retained)


@pytest.mark.parametrize('fault', ['review', 'baseline', 'invariant', 'changed', 'draw'])
def test_issue_only_after_recovery_and_reject_invalid_proofs(sample, monkeypatch, fault):
    sealed = sample.root / 'review.json'
    sealed.write_text('sealed')
    monkeypatch.setattr(
        quality,
        'current_access',
        lambda: SimpleNamespace(root_path=sample.root, template_key='test'),
    )
    monkeypatch.setattr(quality, 'review_key', lambda *args: sealed.name)
    monkeypatch.setattr(
        quality,
        'review_receipt',
        lambda *args: {
            'public': {'item': {}},
            'reviewer': 'independent',
            'result': {'status': 'answerable', 'answer': {'label': 'A'}, 'findings': []},
        },
    )
    for invalid in (sample.record(), sample.record('chair', 'wrong'), sample.record('invalid')):
        assert sample.audit({'changed': invalid})['issues_by_check'].get('template_controls')
    report = sample.audit({'changed': sample.record('chair')})
    assert report['state'] == 'passed', report['issues']

    def verify(proofs):
        quality.verify_delivery_proofs(
            proofs,
            questions=[sample.question],
            answers=sample.answers,
            templates=sample.templates,
            batch_work={},
        )

    verify(report)
    broken = deepcopy(report)
    if fault == 'review':
        broken['checked'][0]['review_receipts'] = []
    elif fault == 'baseline':
        sample.gold['answer'] = {'label': 'B'}
    elif fault == 'draw':
        broken['sample']['base']['review'] = False
    else:
        del broken['control_proofs']['base'][fault]
    with pytest.raises(ValueError):
        verify(broken)


@pytest.mark.parametrize('mode', ['absent', 'duplicate'])
def test_s5_never_counts_missing_or_repeated_dataset(tmp_path, mode):
    plan = {'inputs': {'selections': [{'template_ids': ['C01-T01'], 'count': 2}]}}
    output = {'uses': 'data.package', 'result': {}}
    if mode == 'duplicate':
        output['result']['dataset'] = str(tmp_path)
        (tmp_path / 'questions.jsonl').write_text('{"item_id":"q1","template_id":"C01-T01"}\n')
    with pytest.raises(ValueError, match='dataset'):
        verify_delivery(plan, [output, deepcopy(output)], 'S5')


@pytest.mark.parametrize('spelling', ['native', 'posix'])
def test_static_view_inventory_round_trip(tmp_path, spelling):
    tid = 'C14-T01'
    step = collection('d', tid)
    scene = {'task_id': 'scene', 'revision': 0}
    args = {**step['arguments'], 'scene_sources': [scene]}
    supply = {'template_id': tid, 'auto_reserve': True, 'required': 2, 'primary_candidates': 3}
    contract = {'id': tid, 'protocol': {'interaction_required': False}, 'operator_program': None}
    env = {'inputs': {}, '_assessment': {}, '_template_replay_contracts': {tid: contract}}
    folder = tmp_path / 'capture'
    folder.mkdir()
    files = []
    for index in range(6):
        for suffix in ('png', 'json'):
            file = folder / f'view_{index}.{suffix}'
            file.touch()
            files.append(file.as_posix() if spelling == 'posix' else str(file))
    assert all(Path(file).exists() for file in files)
    receipt = dict(scene, source_directory=str(tmp_path), artifacts=files)
    receipts = SimpleNamespace(require=lambda sources: [receipt])
    key = observation_identity(
        {'template_id': tid, 'provenance': scene, 'media': [files[0]]}, tmp_path
    )
    proposed = set()
    batches = []
    with patch('capabilities.dataset_authoring.native_questions.probe_static_instance'):
        for _ in range(2):
            refs = accepted_view_batch(
                step, args, supply, env, receipts, reserved={key}, proposed=proposed
            )
            batches.append([row['view_index'] for row in refs[:2]])
    assert batches == [[1, 2], [3, 4]], (
        'Equivalent artifact paths must provide the same frame sequence'
    )


@pytest.mark.parametrize('size', [10, 40, 100, 200])
@pytest.mark.parametrize('location', ['first', 'middle', 'last'])
def test_single_repair_after_large_batch_freeze(tmp_path, revision, size, location):
    """A late quality rejection may only invalidate its own independent row."""
    _, state, docs, submit = revision
    index = {'first': 0, 'middle': size // 2, 'last': size - 1}[location]
    records = [
        {
            'template_id': 'C01-T01',
            'evidence_row_id': f'row-{i}',
            'question_spec': {'stem': f'Measure distance for object {i}.'},
        }
        for i in range(size)
    ]
    original = write_rows(tmp_path / 'original.jsonl', records)
    frozen = write_rows(tmp_path / 'frozen.jsonl', records)
    authority = [
        {'item_id': str(i), 'template_id': 'C01-T01', 'quality_input': {'record': record}}
        for i, record in enumerate(records)
    ]
    random.Random(size).shuffle(authority)
    write_rows(tmp_path / 'authority.jsonl', authority)
    docs.save(
        'audit.json', {'issues': [{'item_id': str(index), 'check': 'blind_answer_disagreement'}]}
    )
    receipt = docs.load('collection.json')
    receipt.update(items=size, evidence_version=file_version(frozen))
    docs.save('collection.json', receipt)
    state['ready_queue']['items']['q']['input_version']['sources'] = [
        [original, ['file', *file_version(original)]]
    ]
    state['steps']['q']['result'].update(requested=size, accepted=size)
    patch_row = {**records[index], 'parameters': {'value': 42}}
    state['bindings'] = submit([patch_row])
    state = json.loads(json.dumps(state))
    assert state['targeted_replays'][0]['affected_items'] == [str(index)]
    state['steps']['q'] = {'state': 'failed', 'error': 'replacement rejected'}
    assert retained_counts(state, 'q', docs) == {'C01-T01': size - 1}
    merged = rows(state['bindings']['question_evidence_by_step']['q'])
    assert merged == records[:index] + [patch_row] + records[index + 1 :]
