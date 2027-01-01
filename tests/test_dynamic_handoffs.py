"""From S2 inventory through recovery and release, using operation-scoped files."""

import json
from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

import pytest

from capabilities.dataset_authoring.evidence_contract import (
    calibrated_static_images,
    capture_observation,
    observation_source_keys,
)
from capabilities.dataset_authoring.question_controls import static_view_trials
from capabilities.dataset_authoring.item_bindings import record_binding, verify_binding
from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.benchmark.design.measurement_slots import bind_items
from pipelines.benchmark.execution.candidate_pool import (
    collection_attempt,
    merge_candidate_ledgers,
    record_candidate_attempt,
    route_candidate_revision,
)
from pipelines.benchmark.execution.delivery_contract import (
    InvalidPackageShards,
    bind_quality_slots,
    retain_quality_slots,
    verify_delivery,
)
from pipelines.benchmark.execution.source_collection import require_collection_receipts
from service_access.production_receipts import SceneReceipts
from storage.artifacts import jsonl, read, rows, write
from storage.file_versions import file_version
from tests.test_control_diagnostics import released
from tests.test_counterfactual_proofs import sample
from tests import test_collection_stage_separation
from tests.test_slot_evidence_revisions import sampled_package, source_receipt
from tests.test_template_proposal_v3 import proposal


@pytest.mark.parametrize('duty', ['review', 'ablation', 'control'])
def test_catalog_replacement_preserves_each_sampled_duty(tmp_path, duty):
    design = proposal({'task_id': 'C19', 'base_template_id': 'C19-T01'})
    with planned_template_scope(
        [{'design': design, 'candidate_key': 'trial'}], catalog_definitions()
    ) as custom:
        templates = all_templates()
        collection, _ = source_receipt(tmp_path, templates)
        allocation = {t['id']: ['goal-' + t['id']] for t in templates}
        assert all(t['id'] in allocation for t in custom.values())
        proof_rows = collection['measurement_feasibility']['rows']
        authority = [
            {
                'template_id': row['template_id'],
                'item_id': 'item-' + row['template_id'],
                'quality_input': {'record': dict(row)},
                'source': 'source.json',
            }
            for row in proof_rows
        ]
        slots = bind_items(allocation, authority, collection)
        assert len(slots) == len(templates)
        scope = {'step': 'q', 'slots': slots}
        jsonl(tmp_path / 'authority.jsonl', authority)
        jsonl(tmp_path / 'questions.jsonl', [{'item_id': row['item_id']} for row in authority])
        jsonl(tmp_path / 'sft.jsonl', [])
        for name in ('protocols.json', 'quality_report.json', 'source.json'):
            write(tmp_path / name, {})
        binding = record_binding(tmp_path, scope, {})
        product = {'dataset': str(tmp_path), 'production_binding': binding}
        state = {'steps': {'q': {'state': 'completed', 'result': product}}}
        report = tmp_path / 'quality.json'
        write(report, {'sample': {row['item_id']: {duty: True} for row in authority}})
        retain_quality_slots(state, 'q', 'package', str(report))
        retained = json.loads(json.dumps(state['quality_slots']['q']))
        # Two complementary edits make every template both the changed row
        # and an unaffected sibling, with unrelated row order on each side.
        for offset in (0, 1):
            replacement = deepcopy(authority)
            for row in replacement[offset::2]:
                row['item_id'] += '-new'
            revised = {'slots': bind_items(allocation, list(reversed(replacement)), collection)}
            bind_quality_slots(revised, retained)
            for index, row in enumerate(replacement):
                (slot,) = allocation[row['template_id']]
                assert revised['slots'][slot]['item_id'] == row['item_id']
                checks = revised['quality_slots'][slot]
                assert checks[duty] and checks['unchanged'] == (index % 2 != offset)
        assert verify_binding(tmp_path, binding)['scope'] == scope


@pytest.mark.parametrize(
    'fault', ['view_id', 'capture_job_id', 'revision', 'pixels', 'answer_selector']
)
def test_recorded_capture_reject_correct_and_replay(fault):
    # Reuse the real retained frame, calibration, archive and S3/S4 entry points.
    stages = test_collection_stage_separation.CollectionStageSeparationTests()
    stages.setUp()
    try:
        fixture = stages.fixture
        row = stages.observation()
        original = fixture.copy.read_bytes()
        if fault == 'pixels':
            fixture.copy.write_bytes(b'incomplete')
        elif fault == 'revision':
            row['provenance']['revision'] += 1
        elif fault in ('view_id', 'capture_job_id'):
            field = 'frame_id' if fault == 'view_id' else fault
            row['provenance'][field] = 'unrecorded'
        if fault != 'answer_selector':
            rejected = fixture.collect([row])
            assert rejected['state'] == 'needs_evidence' and rejected['items'] == 0
        if fault == 'pixels':
            fixture.copy.write_bytes(original)
        collection = fixture.collect([stages.observation()])
        assert collection['state'] == 'completed' and collection['items'] == 1
        frozen = deepcopy(collection)
        source = fixture.workspace / 'questions.jsonl'
        if fault == 'answer_selector':
            jsonl(source, [dict(fixture.record, answer_selector='/missing')])
            rejected, producer, _ = stages.execute_questions(collection, source)
            assert rejected['state'] == 'needs_input'
            producer.assert_not_called()
        jsonl(source, [fixture.record])
        result, producer, _ = stages.execute_questions(collection, source)
        assert result['state'] == 'completed'
        producer.assert_called_once()
        assert collection == frozen
    finally:
        stages.doCleanups()


@pytest.mark.parametrize('repeat', [False, True])
def test_camera_discovery_survives_cache_warming_and_incremental_frame_claims(repeat):
    """The same episode may first be queried alone, then with discovery or extra frames."""
    scene = {'task_id': 'circuit', 'revision': 3}
    basic = {**scene, 'native_episode_id': 'run-1'}
    discovery = {**basic, 'discover_camera_recordings': True}
    frame = {'batch_id': 'run-1', 'job_id': 'job', 'view_id': 'view_1'}
    requests = []

    def service(_route, body, _config):
        (source,) = body['scene_sources']
        requests.append(source)
        row = {**scene, 'authority': 'production-service-task-record', 'state': 'accepted'}
        if source.get('discover_camera_recordings') and source.get('native_episode_ids'):
            row['camera_recordings'] = ['pair']
        return {'scenes': [row]}

    receipts = SceneReceipts('test', service)
    assert 'camera_recordings' not in receipts.require([basic])[0]
    for request in (discovery, {**basic, 'retained_frames': [frame]}, discovery):
        assert receipts.require([request])[0].get('camera_recordings') == ['pair']
        if repeat:
            assert receipts.require([request])[0]['camera_recordings'] == ['pair']
    assert len(requests) == 3
    assert requests[-1]['retained_frames'] == [frame]


@pytest.mark.parametrize('bad', [(1,), (2, 4), (1, 3, 6)])
@pytest.mark.parametrize('reverse', [False, True])
def test_rejected_camera_claims_do_not_hide_good_siblings(bad, reverse):
    scene = {'task_id': 'room', 'revision': 0}
    claims = [(n, {**scene, 'native_episode_id': str(n)}) for n in range(1, 7)]
    if reverse:
        claims.reverse()

    def service(_route, body, _config):
        (source,) = body['scene_sources']
        episodes = source.get('native_episode_ids', [])
        if any(int(n) in bad for n in episodes):
            raise ValueError('Unregistered camera episode')
        return {
            'scenes': [
                {
                    **scene,
                    'state': 'accepted',
                    'authority': 'production-service-task-record',
                    'native_episodes': episodes,
                }
            ]
        }

    receipts = SceneReceipts('test', service)
    rejected = {}
    require_collection_receipts(receipts, [scene], claims, rejected)
    assert set(rejected) == set(bad)
    assert set(receipts.require([scene])[0]['native_episodes']) == {
        str(n) for n, _ in claims if n not in bad
    }


@pytest.mark.parametrize('order', [(0, 1), (1, 0)])
@pytest.mark.parametrize('spelling', ['native', 'posix', 'mixed'])
def test_camera_pairs_from_inventory_to_controls(tmp_path, order, spelling):
    capture = tmp_path / 'capture'
    capture.mkdir()
    artifacts = []
    for index in range(4):
        rgb = capture / f'view_{index}.png'
        rgb.write_bytes(bytes([index]))
        meta = rgb.with_suffix('.json')
        write(meta, {'frame_id': rgb.stem})
        artifacts.append(str(rgb) if spelling == 'native' else rgb.as_posix())
        if index < 3:
            artifacts.append(meta.as_posix() if spelling == 'posix' else str(meta))
    # A different directory's calibration cannot complete an RGB pair.
    artifacts.extend([str(tmp_path / 'view_3.json'), (capture / 'view_2.png').as_posix()])
    origin = {'task_id': 'house', 'revision': 0}
    receipt = {**origin, 'source_directory': str(tmp_path), 'artifacts': artifacts}
    assert calibrated_static_images(receipt) == {capture / f'view_{i}.png' for i in range(3)}
    observed = capture_observation({'view_indices': list(order)}, tmp_path, receipt, origin=origin)
    one, two = [str(capture / f'view_{i}.png') for i in order]
    assert observed['media'] == [one, two]
    aliases = {'provenance': origin, 'view_indices': list(order)}
    assert observation_source_keys(observed, receipt) == observation_source_keys(aliases, receipt)
    observed['question_spec'] = {
        'observation_inputs': [{'source': 'assets', 'role': 'target_reference'}]
    }
    third = str(capture / 'view_2.png')
    trials = [images for _, images in static_view_trials(observed, receipt)]
    assert trials == [[one, third], [third, two]]
    with pytest.raises(ValueError, match='absent'):
        capture_observation({'view_indices': [order[0], 4]}, tmp_path, receipt, origin=origin)


@pytest.mark.parametrize('size', [10, 40, 200])
@pytest.mark.parametrize('rewrite', [False, True])
def test_s3_incremental_merge_never_inherits_rejected_line_numbers(tmp_path, size, rewrite):
    ledger = tmp_path / 'base.jsonl'
    records = [{'row_id': n, 'template_id': 'example'} for n in range(size)]
    jsonl(ledger, records)
    receipt = {
        'stage': 'S3',
        'state': 'needs_evidence',
        'evidence': str(ledger),
        'evidence_version': file_version(ledger),
        'candidate_pool': {'diagnostics': [{'record': 2}]},
    }
    if rewrite:
        records.reverse()
        jsonl(ledger, records)
    incoming = tmp_path / 'added.jsonl'
    fresh = {'row_id': size, 'template_id': 'example'}
    jsonl(incoming, [records[0], fresh, fresh])
    merged = merge_candidate_ledgers(tmp_path, [incoming, incoming], ledger, receipt, {})
    expected = records if rewrite else [records[0], *records[2:]]
    assert rows(merged) == [*expected, fresh]
    assert merge_candidate_ledgers(tmp_path, [incoming], merged, {}, {}) == merged


@pytest.mark.parametrize('count', [2, 4, 16])
def test_s3_coverage_gain_restart_then_fallback(tmp_path, count):
    supply = {
        'lane': 'primary',
        'max_batches_without_gain': 2,
        'auto_reserve': True,
        'fallback_candidates': 1,
    }
    receipt, result = None, None
    for n in range(count + 2):
        file = tmp_path / f'batch{n}.jsonl'
        jsonl(file, [{'row': n}])
        arguments = {'evidence': str(file), 'scene_sources': [{'task_id': 's', 'revision': 1}]}
        cached, pending = collection_attempt(arguments, supply, receipt, result)
        assert cached is None
        result = {
            'items': count,
            'candidate_pool': {},
            'state': 'needs_evidence',
            'instance_coverage': {'example': {'missing_layouts': max(1, count - n)}},
        }
        receipt = json.loads(json.dumps(record_candidate_attempt(result, supply, pending)))
        assert receipt['stopped'] == (n == count + 1)
        assert collection_attempt(arguments, supply, receipt, result) == (result, receipt)
    path = tmp_path / 'fallback.jsonl'
    jsonl(path, [{'row': 'other'}])
    reserve = route_candidate_revision('s', supply, receipt, str(path))
    assert reserve['lane'] == 'fallback'
    cached, pending = collection_attempt(
        {**arguments, 'evidence': str(path)}, reserve, receipt, result
    )
    assert cached is None and not pending.get('stopped')


@pytest.mark.parametrize('route', ['q', 's'])
@pytest.mark.parametrize('attempts', [1, 3, 7])
def test_rejected_backtracks_leave_sibling_work_and_duties_intact(sampled_package, route, attempts):
    state, submit, authored = sampled_package
    initial = deepcopy(state)
    for index in range(attempts):
        other = 0 if index % 2 == 0 else 2
        with pytest.raises(ValueError):
            if route == 'q':
                submit(
                    'q', question_evidence=[{**authored[other], 'parameters': {'target': 'desk'}}]
                )
            else:
                submit(
                    's',
                    evidence=[
                        {
                            'template_id': 'custom',
                            'replaces_evidence_row_id': f'row-{other + 1}',
                            'provenance': {'task_id': 'replacement', 'revision': 1},
                            'media': ['new.png'],
                        }
                    ],
                )
        assert state == initial
    if route == 'q':
        submit('q', question_evidence=[{**authored[1], 'parameters': {'target': 'lamp'}}])
        assert state['targeted_replays'][0]['recheck_set'] == ['item_2']
    else:
        result = submit(
            's',
            evidence=[
                {
                    'template_id': 'custom',
                    'replaces_evidence_row_id': 'row-2',
                    'provenance': {'task_id': 'replacement', 'revision': 1},
                    'media': ['new.png'],
                }
            ],
        )
        assert [row['slot_id'] for row in rows(result['question_evidence_by_step']['q'])] == [
            'goal:1',
            'goal:3',
        ]
    restored = json.loads(json.dumps(state))
    assert restored['quality_slots']['q']['duties']['goal:2']['control']


@pytest.mark.parametrize(
    'fault', ['source', 'receipt', 'wrong_answer', 'extra_member', 'missing_member', 'blind_review']
)
def test_s5_release_closure_rechecks_after_restart(released, fault):
    result, _ = released
    root = Path(result['dataset'])
    template = rows(root / 'questions.jsonl')[0]['template_id']
    plan = {'inputs': {'selections': [{'template_ids': [template], 'count': 1}]}}
    output = {'uses': 'data.package', 'step': 'publish', 'result': json.loads(json.dumps(result))}
    assert verify_delivery(plan, [output], 'S5') == {template: 1}
    target = {
        'source': root / 'authority/sources/answer.json',
        'receipt': Path(result['delivery_receipt']),
        'wrong_answer': root / 'authority.jsonl',
        'extra_member': Path(result['public_bundle']),
        'missing_member': Path(result['authority_bundle']),
        'blind_review': Path(result['item_quality']),
    }[fault]
    saved = target.read_bytes()
    if fault == 'extra_member':
        with ZipFile(target, 'a') as archive:
            archive.writestr('unrelated.json', '{}')
    elif fault == 'missing_member':
        with ZipFile(target, 'w') as archive:
            archive.writestr('protocols.json', (root / 'protocols.json').read_bytes())
    elif fault == 'receipt':
        write(target, {**read(target), 'purpose': 'training'})
    elif fault == 'blind_review':
        audit = read(target)
        audit['checked'][0]['review_receipts'] = []
        write(target, audit)
    elif fault == 'wrong_answer':
        (row,) = rows(target)
        jsonl(target, [{**row, 'answer': {'label': 'B'}}])
    else:
        write(target, {'answer': {'label': 'B'}})
    with pytest.raises(InvalidPackageShards) as failure:
        verify_delivery(plan, [output], 'S5')
    assert set(failure.value.failures) == {'publish'}
    target.write_bytes(saved)
    assert verify_delivery(plan, [output], 'S5') == {template: 1}
