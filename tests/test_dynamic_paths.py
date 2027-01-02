"""Event-driven production checks. All mutable runner data lives in pytest tmp_path."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
import subprocess
from unittest.mock import patch

import pytest

from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.benchmark.design.measurement_slots import assign_slots, bind_items, shard_slots
from pipelines.benchmark.execution.decision_policy import track_repair_progress
from pipelines.benchmark.execution.decision_state import transition
from pipelines.benchmark.execution.delivery_contract import batch_quality, early_blind_review_items
from pipelines.benchmark.execution.measurement_feasibility import (
    completed_obligations,
    measurement_feasibility,
    measurement_requirements,
)
from pipelines.benchmark.execution.ready_queue import claim_step, refresh_ready_queue, settle_step
from pipelines.benchmark.execution.recovery_handles import resolve_recovery
from pipelines.benchmark.execution.recovery_tasks import control_feedback, readiness_tasks
from pipelines.benchmark.execution.runner import execute_step
from pipelines.benchmark.execution.source_collection import require_collected_question_sources
from server.cli import _operation_receipt
from storage.artifacts import jsonl, write
from tests.test_counterfactual_proofs import sample
from tests.test_pipeline_wait_convergence import execute, step
from tests.test_recovery_handles import control_recovery, production
from tests.test_slot_evidence_revisions import source_receipt
from tests.test_template_proposal_v3 import proposal


def drive_dsh(requests):
    result = subprocess.run(
        ['node', str(Path(__file__).resolve().with_name('production_dialog.mjs'))],
        input=json.dumps(requests),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding='utf-8',
        timeout=60,
    )
    if result.returncode:
        pytest.fail(result.stderr[-1600:])
    return json.loads(result.stdout)


@pytest.fixture(scope='module')
def turns():
    return drive_dsh(
        [
            dict(mode='timeline', length=328, period=2),
            dict(mode='timeline', length=32, period=3),
            dict(mode='timeline', length=4, period=2, stop=True),
            dict(mode='timeline', length=3, period=2, progress=True),
        ]
    )


@pytest.mark.parametrize('index', [0, 1], ids=['alternating', 'variable-period'])
def test_live_turn_detects_unproductive_cycle(turns, index):
    trace = turns[index]
    assert not trace.get('progress') and not trace.get('completed')
    assert trace['detectedAt'] is not None, 'No feedback before the end of the scripted tool loop'


def test_turn_boundary_can_wake_the_same_plan(turns):
    assert any('benchforge_pipeline_plan' in text for text in turns[2]['notices'])


def test_normal_planning_can_advance(turns):
    assert turns[3]['plan'] == '/workspace/plan.json'
    assert turns[3]['progress'] > 0
    assert turns[3]['detectedAt'] is None


@pytest.mark.parametrize('count', [1, 2, 10, 39, 40, 41, 100, 199, 200])
def test_quota_migration_and_shard_permutations(count):
    rng = random.Random(7000 + count)
    names = ['C01-T01', 'C01-T02', 'C01-T03']
    old = Counter(rng.choices(names, k=count))
    previous = None
    for _ in range(9):
        entries = [
            {'objective_id': 'spatial', 'template_id': tid, 'target': n}
            for tid, n in old.items()
            if n
        ]
        rng.shuffle(entries)
        contract = {'bindings': entries}
        allocated = assign_slots(contract, previous)
        assert Counter(allocated.values()) == +old
        if previous:
            assert set(previous) == set(allocated)
            minimum_changes = sum((Counter(previous.values()) - old).values())
            assert sum(previous[s] != allocated[s] for s in previous) == minimum_changes
        selections = [{'template_ids': [tid], 'count': n} for tid, n in old.items() if n]
        plan = dict(
            measurement_slots=allocated,
            requirement_contract=contract,
            inputs={'selections': selections},
        )
        batches = {}
        for i, tid in enumerate(allocated.values()):
            batches.setdefault(f'part_{i // 10}', Counter())[tid] += 1
        original = shard_slots(plan, batches)
        assert original == shard_slots(plan, dict(reversed(list(batches.items()))))
        flat = [s for group in original.values() for slots in group.values() for s in slots]
        assert set(flat) == set(allocated) and len(flat) == count
        previous = allocated
        source = rng.choice(list(old.elements()))
        old[source] -= 1
        old[rng.choice([n for n in names if n != source])] += 1


@pytest.mark.parametrize('restart', [0, 1, 3])
def test_scene_revisions_survive_restart(tmp_path, restart):
    file = tmp_path / 'plan.json'
    file.write_text('{}')
    scene = {'task_id': 'studio', 'revision': 0}
    delta = {'task_id': 'office', 'revision': 1}
    plan = {
        'steps': [
            {
                'id': 'scene',
                'uses': 'scene.acceptance',
                'arguments': {'scene_sources': '$inputs.scene_sources'},
            }
        ],
        'inputs': {'scene_sources': []},
        'requirement_contract': {},
    }
    state = {
        'bindings': {},
        'steps': {'scene': {'state': 'completed', 'result': {'scene_sources': [scene]}}},
    }

    def refresh(**kw):
        return refresh_ready_queue(plan, state, file, workspace=tmp_path, **kw)['items']['scene']

    assert refresh()['state'] == 'completed'
    state['bindings']['scene_sources'] = [delta, scene, delta]
    assert len(refresh()['scene_additions']) == 1
    for index in range(restart + 1):
        claim_step(state, 'scene', f'owner-{index}')
        with pytest.raises(ValueError):
            claim_step(state, 'scene', 'sibling')
        if index < restart:
            state = json.loads(json.dumps(state))
            assert refresh(recover_running=True)['state'] == 'ready'
    state['steps']['scene']['result']['rejected_scene_sources'] = [delta]
    settle_step(state, 'scene', 'completed')
    assert refresh()['state'] == 'completed'
    state['bindings']['scene_sources'] = [scene, dict(delta, revision=2)]
    assert refresh()['state'] == 'ready'


@pytest.mark.parametrize('stage', ['S1', 'S2', 'S3', 'S4', 'S5'])
@pytest.mark.parametrize('polls', [1, 5])
def test_retry_from_disk_at_each_boundary(execute, tmp_path, stage, polls):
    start, worker = execute
    names = ['S1', 'S2', 'S3', 'S4', 'S5']
    target = names.index(stage)
    worker.side_effect = (
        [{'state': 'completed'}] * target
        + [TimeoutError('test interruption')]
        + [{'state': 'completed'}] * (len(names) - target)
    )
    # Model an actual dependency chain. Unconnected steps may advance during backoff.
    steps = [step(n, n) for n in names]
    for prior, current in zip(names, steps[1:]):
        current['arguments'] = {'prior': f'${prior}.state'}
    path = tmp_path / 'run/state.json'
    if stage in ('S1', 'S2'):
        # The runner checkpoints and propagates early-stage exceptions.
        with pytest.raises(TimeoutError, match='test interruption'):
            start(steps)
        assert json.loads(path.read_text())['steps'][stage]['state'] == 'failed'
    else:
        result = start(steps)
        assert result['state'] == 'waiting' and result['decision']['due_at']
    for _ in range(polls):
        start([])
        assert worker.call_count == target + 1
    saved = json.loads(path.read_text())
    saved['ready_queue']['items'][stage]['retry_at'] = '2000-01-01T00:00:00+00:00'
    path.write_text(json.dumps(saved))
    assert start([])['state'] == 'completed'
    assert [call.args[0]['id'] for call in worker.call_args_list] == names[: target + 1] + names[
        target:
    ]


@pytest.mark.parametrize('unrelated', [0, 1, 8, 32])
def test_ledger_survives_unrelated_revisions_only(tmp_path, unrelated):
    plan, state = production(tmp_path)
    work = state['decision']['recovery_work']['tasks'][0]
    request = dict(task_id=work['task_id'], state_rev=state['state_rev'], value=['supply.jsonl'])
    for i in range(unrelated):
        state = json.loads(json.dumps(state))
        state['ready_queue'] = {'items': {'other': {'state': 'completed', 'attempt': i + 1}}}
        transition(plan, state)
    assert resolve_recovery(plan, state, request)['evidence_by_step'] == {
        'collect': ['supply.jsonl']
    }
    state['ready_queue'] = {'items': {'collect': {'state': 'waiting', 'attempt': 2}}}
    transition(plan, state)
    with pytest.raises(ValueError, match='Stale recovery'):
        resolve_recovery(plan, state, request)


def test_all_templates_pending_bind_revise_and_close(tmp_path):
    design = proposal({'task_id': 'C19', 'base_template_id': 'C19-T01'})
    baseline = {row['id'] for row in all_templates()}
    with planned_template_scope(
        [{'design': design, 'candidate_key': 'new'}], catalog_definitions()
    ) as custom:
        catalog = all_templates()
        ids = {t['id'] for t in catalog}
        assert ids - baseline == {row['id'] for row in custom.values()}
        assert len(ids) == len(catalog) >= 588
        collection, proposal_rows = source_receipt(tmp_path, catalog)
        random.Random(711).shuffle(proposal_rows)
        path = tmp_path / 'author.jsonl'
        jsonl(path, proposal_rows)
        rows = [row for _, row in require_collected_question_sources(path, collection)]
        assert {r['template_id'] for r in rows} == ids
        by_template = {row['template_id']: row for row in rows}
        for template in catalog:
            tid = template['id']
            contract = measurement_requirements(template, {})
            row = by_template[tid]
            pending = measurement_feasibility(row, contract, replayed=False)
            assert pending['status'] == 'pending' and 'verify_oracle' in pending['pending'], tid
            revised = measurement_feasibility(
                row, contract, replayed=True, query_revision='changed'
            )
            assert 'revise_query' in revised['pending'], tid
            link = {name: row[name] for name in ('template_id', 'evidence_row_id', 'evidence_id')}
            observed = {'measurement_feasibility': {'rows': [dict(link, **pending)]}}
            item = {'item_id': 'base', 'template_id': tid, 'quality_input': {'record': dict(link)}}
            allocation = {tid: ['goal:1']}
            bound = bind_items(allocation, [item], observed)
            closed = completed_obligations(bound, observed, 'collect')
            assert set(closed) == {'goal:1'} and closed['goal:1']['item_id'] == 'base', tid
            item['quality_input']['record']['evidence_id'] += '-updated'
            with pytest.raises(ValueError, match='observation'):
                bind_items(allocation, [item], observed)
            revised_proof = deepcopy(observed)
            revised_proof['measurement_feasibility']['rows'][0]['evidence_id'] += '-updated'
            assert not completed_obligations(bound, revised_proof, 'collect'), tid


@pytest.mark.parametrize('size', [10, 40, 41, 100, 200])
@pytest.mark.parametrize('fraction', [0.1, 0.4, 1.0])
def test_streamed_blind_obligations_survive_rebatch(tmp_path, size, fraction):
    tid = 'C01-T01'
    template = next(t for t in all_templates() if t['id'] == tid)
    products = []
    for start in range(0, size, 9):
        folder = tmp_path / str(start)
        folder.mkdir()
        questions, authority = [], []
        for i in range(start, min(start + 9, size)):
            uid = f'item_{i:08d}'
            questions.append(
                dict(
                    item_id=uid,
                    template_id=tid,
                    question_presentation=dict(
                        stem='Measure the distance.', context=[], conditions=[]
                    ),
                )
            )
            authority.append(dict(item_id=uid, template_id=tid, parameters={}, answer={'value': i}))
        jsonl(folder / 'questions.jsonl', questions)
        jsonl(folder / 'authority.jsonl', authority)
        write(folder / 'protocols.json', {'templates': [template]})
        products.append(dict(dataset=str(folder), per_template={tid: len(questions)}))
    initial = early_blind_review_items(
        products[:1], {tid}, review_fraction=fraction, streaming={tid}
    )
    frozen = {job['item_id'] for jobs in initial.values() for job in jobs}
    assert frozen
    for order in (products, list(reversed(products))):
        work, _ = batch_quality(order, review_fraction=fraction, streaming={tid})
        assert all(work[item]['review'] for item in frozen)
        if fraction == 1:
            assert sum(bool(w['review']) for w in work.values()) == size


def test_composite_feedback_retains_correct_cause(sample):
    before = sample.early['proofs']['base']['invariant']
    report = sample.audit(
        {'changed': sample.record('chair', 'another-room'), 'invariant': sample.record()}
    )
    assert report['control_proofs']['base'] == {'invariant': before}
    issue = next(r for r in report['issues'] if r['check'] == 'template_controls')
    assert 'lineage' in issue['issue'] and issue['required'] == ['changed']
    package = {'id': 'publish', 'uses': 'data.package', 'arguments': {'dataset': '$draft.dataset'}}
    receipt = sample.root / 'item_quality.json'
    write(receipt, report)
    response = {'state': 'needs_input', 'item_quality': str(receipt)}
    with patch('pipelines.benchmark.execution.runner.package', return_value=response):
        projected = execute_step(
            package,
            {'dataset': str(sample.root)},
            sample.root,
            {'_workspace': str(sample.root), 'inputs': {}},
            None,
        )
    feedback = next(
        row for row in projected['quality_findings'] if row['check'] == 'template_controls'
    )
    assert feedback['required'] == ['changed'] and feedback['verified_roles'] == ['invariant']
    assert 'lineage' in feedback['issue'], feedback['issue']


@pytest.mark.parametrize('order', [0, 1])
@pytest.mark.parametrize(
    'distractor',
    [
        'repeats the original. Use distinct evidence or parameter bindings.',
        'control does not have the expected effect on the answer',
    ],
)
def test_adding_unrelated_role_keeps_diagnosis(order, distractor):
    issue = dict(
        check='template_controls',
        template_id='example',
        item_id='x',
        required=['changed'],
        verified_roles=['invariant'],
        issue='changed: Counterfactual controls must preserve the baseline layout or scene lineage.',
    )
    expected = control_feedback(issue)
    fragments = [issue['issue'], 'invariant: ' + distractor]
    if order:
        fragments.reverse()
    actual = control_feedback(dict(issue, issue=' '.join(fragments)))
    assert actual['issue'] == expected['issue']


def test_live_repair_after_failed_peer_and_torn_journal(sample):
    original = sample.early['proofs']['base']['invariant']
    rejected = sample.audit(
        {'changed': sample.record('chair', 'other-room'), 'invariant': sample.record()}
    )
    assert rejected['control_proofs']['base']['invariant'] == original
    with (sample.root / '.item-quality-resume.jsonl').open('ab') as f:
        f.write(b'{"partial"')
    fixed = sample.audit({'changed': sample.record('chair'), 'invariant': sample.record('invalid')})
    assert fixed['issues_by_check'] == {'independent_review': 1}
    assert fixed['control_proofs']['base']['invariant'] == original
    sample.question['question_presentation']['stem'] = 'Which picture shows the rug more clearly?'
    fresh = sample.audit({'changed': sample.record('chair')})
    assert (
        fresh['control_proofs']['base']['changed']['baseline_revision']
        != original['baseline_revision']
    )


@pytest.mark.parametrize('with_slot', [False, True])
def test_disjoint_items_do_not_exhaust_each_other(with_slot):
    state = {'contract_rev': 1}
    package = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
    for index in range(3):
        row = {
            'item_id': f'item-{index}',
            'template_id': 'example',
            'check': 'blind_answer_disagreement',
        }
        if with_slot:
            row['slot_id'] = f'goal:{index}'
        result = {'state': 'needs_input', 'quality_findings': [row]}
        track_repair_progress(state, package, result)
        state = json.loads(json.dumps(state))
        assert not result.get('repair_stalled'), result.get('repair_stalled')


def bound_failure(root):
    plan, state = control_recovery(root, root)
    plan['steps'][1]['arguments']['evidence'] = '$collect.evidence'
    state.update(
        state='needs_input',
        run=str(root / 'run'),
        plan=str(root / 'plan.json'),
        stage='S5',
        artifact_dir=str(root / 'operations'),
    )
    finding = state['steps']['publish']['result']['quality_findings'][0]
    finding.update(
        template_id='C15-T01',
        required=['changed'],
        verified_roles=['invariant'],
        issue='changed: Counterfactual controls must preserve the baseline layout or scene lineage.',
    )
    return plan, state


def rejected(plan, state, item='B', slot=None):
    # Each submit is a fresh quality receipt. The durable attempt ledger survives.
    result = {
        'state': 'needs_input',
        'quality_findings': [
            dict(state['steps']['publish']['result']['quality_findings'][0], item_id=item)
        ],
    }
    if slot:
        result['quality_findings'][0]['slot_id'] = slot
    state['steps']['publish']['result'] = result
    track_repair_progress(state, plan['steps'][-1], result)
    return transition(plan, state)['decision']


@pytest.fixture(scope='module')
def handoff(tmp_path_factory):
    plan, state = bound_failure(tmp_path_factory.mktemp('handoff'))
    for _ in range(3):
        rejected(plan, state)
    visible = json.loads(_operation_receipt(state, model_receipt=True))
    (task,) = visible['decision']['recovery_work']['tasks']
    assert task['scope']['write_set'] == {'C15-T01': ['goal:2']}
    assert task['scope']['required_controls'] == {'B': ['changed']}
    assert task['scope']['verified_controls'] == {'B': ['invariant']}
    return visible, drive_dsh([dict(mode='focus', view=visible)])[0]


@pytest.mark.parametrize('part', ['first', 'checkpoint', 'newFocus'])
def test_handoff_retains_action_and_slot(handoff, part):
    visible, prompts = handoff
    (task,) = visible['decision']['recovery_work']['tasks']
    text = prompts[part]
    assert task['task_id'] in text and 'collect' in text and 'draft' in text
    assert 'goal:2' in text and '"B"' in text, 'Missing slot in model-visible recovery focus'


@pytest.mark.parametrize('part', ['first', 'checkpoint', 'newFocus'])
def test_handoff_preserves_remaining_role(handoff, part):
    _, prompts = handoff
    text = prompts[part]
    assert 'changed' in text and 'invariant' in text
    assert ('"B":["changed"]' in text and '"B":["invariant"]' in text) or (
        'B=changed' in text and 'invariant' in text
    ), 'The current focus does not distinguish outstanding from verified'


def test_fresh_receipt_reflects_new_revision(handoff):
    visible, prompts = handoff
    rev = visible['decision']['state_rev']
    assert f'"state_rev":{rev}' in prompts['first']
    assert f'"state_rev":{rev + 1}' in prompts['newFocus']


def test_handoff_can_name_correct_target_in_full_instruction(handoff):
    _, prompts = handoff
    assert 'goal:2' in prompts['instruction'] and 'B=changed' in prompts['instruction']


def test_route_warning_reaches_model_after_stall(handoff):
    visible, prompts = handoff
    stalled = visible['steps']['publish']['result'].get('repair_stalled')
    assert stalled and stalled['without_gain'] == 2 and stalled['reroute_available']
    assert 'without_gain' in prompts['first'] or 'without gain' in prompts['instruction'].lower()


def test_queued_notices_current_revision_wins_in_both_orders(handoff):
    visible, _ = handoff
    sequences = [['expired', 'current'], ['current', 'expired'], ['current'] * 12, ['expired'] * 3]
    results = drive_dsh([dict(mode='notices', view=visible, order=seq) for seq in sequences])
    assert results[:3] == [['current']] * 3
    assert len(results[3]) == 1 and 'expired' not in results[3][0]


def test_dsh_correction_keeps_equivalent_authorized_routes(handoff):
    visible, _ = handoff
    proposals = [
        {'replay_deficient_step': {'step': 'collect', 'evidence': 'next.jsonl'}},
        {'replay_deficient_step': {'step': 'draft', 'question_evidence': 'next.jsonl'}},
        {'replay_deficient_steps': [{'step': 'draft', 'question_evidence': 'next.jsonl'}]},
        {'replay_deficient_step': {'step': 'collect', 'question_evidence': 'next.jsonl'}},
        {'replay_deficient_step': {'step': 'draft', 'evidence': 'next.jsonl'}},
        {'question_quality_controls': {'B': {'changed': {'item_id': 'B'}}}},
    ]
    (result,) = drive_dsh([dict(mode='inputs', view=visible, proposals=proposals)])
    assert result[:3] == [None] * 3
    assert all(result[3:]), result


@pytest.mark.parametrize('with_slot', [False, True])
def test_failed_route_leaves_other_frozen_slot_available(tmp_path, with_slot):
    plan, state = bound_failure(tmp_path)
    for item in ['B', 'B', 'B', 'A']:
        slot = {'A': 'goal:1', 'B': 'goal:2'}[item] if with_slot else None
        view = rejected(plan, state, item, slot)
    assert view.get('recovery_work'), 'Changing from B to A lost every recovery action'
    (task,) = view['recovery_work']['tasks']
    assert task['scope']['measurement_slots'] == {'C15-T01': ['goal:1']}


@pytest.mark.parametrize('reverse', [False, True])
def test_handoff_uses_verified_pairs_after_reordering(tmp_path, reverse):
    from capabilities.dataset_authoring.item_bindings import record_binding
    from pipelines.benchmark.execution.recovery_reference import bound_slots

    plan, state = bound_failure(tmp_path)
    slots = bound_slots(state, 'draft')
    slots['goal:1']['item_id'], slots['goal:2']['item_id'] = 'B', 'A'
    scope = {'run': 'pipeline:' + (tmp_path / 'run').as_posix(), 'step': 'draft', 'slots': slots}
    state['steps']['draft']['result']['production_binding'] = record_binding(tmp_path, scope, {})
    result = state['steps']['publish']['result']
    (example,) = result['quality_findings']
    result['quality_findings'] = [
        dict(example, item_id=item) for item in ('AB' if reverse else 'BA')
    ]
    transition(plan, state)
    visible = json.loads(_operation_receipt(state, model_receipt=True))
    (prompts,) = drive_dsh([dict(mode='focus', view=visible)])
    for key in ('first', 'checkpoint', 'newFocus'):
        text = prompts[key]
        focus, _ = json.JSONDecoder().raw_decode(text[text.index('{') :])
        (task,) = focus['outstanding']
        assert task['item_slots'] == {'A': 'goal:2', 'B': 'goal:1'}
        assert task['required_controls'] == {'A': ['changed'], 'B': ['changed']}
    assert 'item to slot' in prompts['instruction']


def test_stale_binding_cannot_reuse_prior_handle(tmp_path):
    plan, state = bound_failure(tmp_path)
    view = rejected(plan, state)
    (task,) = view['recovery_work']['tasks']
    (tmp_path / 'truth').write_text('evidence revised')
    (new_task,) = transition(plan, state)['decision']['recovery_work']['tasks']
    assert new_task['task_id'] != task['task_id']
    assert not new_task['scope'].get('measurement_slots')
    assert not new_task['scope'].get('item_slots')
    with pytest.raises(ValueError):
        resolve_recovery(
            plan,
            state,
            {
                'task_id': task['task_id'],
                'state_rev': view['state_rev'],
                'value': {'B': {'changed': {'item_id': 'A'}}},
            },
        )


@pytest.mark.parametrize('size', [1, 8, 9, 40, 200])
def test_incomplete_control_batch_reopened_exactly_for_remaining_roles(size, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    items = [f'item_{i}' for i in range(size)]
    package = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
    product = {
        'item_ids': items,
        'counterfactual_preflight': {
            'issues': [
                {
                    'check': 'template_controls',
                    'item_id': item,
                    'required': ['changed', 'invariant'],
                }
                for item in items
            ]
        },
    }
    state = {
        'steps': {'q': {'state': 'completed', 'result': product}},
        'bindings': {'question_quality_controls': 'controls.json'},
    }
    for missing in ('invariant', 'changed', None):
        controls, expected = {}, {}
        for i, item in enumerate(items):
            pair = {'changed': {'item_id': 'alternate'}, 'invariant': {'item_id': 'peer'}}
            if i % 3 == 0 and missing:
                del pair[missing]
                expected[item] = [missing]
            controls[item] = pair
        (tmp_path / 'controls.json').write_text(json.dumps(controls))
        tasks = readiness_tasks({'steps': [package]}, json.loads(json.dumps(state)))
        if not expected:
            assert not tasks
        else:
            (task,) = tasks
            assert task['scope']['required_controls'] == expected
        assert not state.get('release')


@pytest.mark.parametrize('width', [1, 2, 8, 9, 16, 40, 200])
def test_compaction_keeps_handles_or_reports_remaining_work(tmp_path, width):
    plan, state = bound_failure(tmp_path)
    view = rejected(plan, state)
    work = view['recovery_work']
    (task,) = work['tasks']
    work['tasks'] = [
        dict(
            task,
            id=f'package_{i}/supply_counterfactuals',
            task_id=f'work-{i:020d}',
            step=f'package_{i}',
        )
        for i in range(width)
    ]
    view['recovery_tasks'] = deepcopy(work['tasks'])
    visible = json.loads(_operation_receipt(state, model_receipt=True))
    (focus,) = drive_dsh([dict(mode='focus', view=visible)])
    for field in ('first', 'checkpoint', 'newFocus'):
        text = focus[field]
        structured, _ = json.JSONDecoder().raw_decode(text[text.index('{') :])
        assert structured['task_count'] == width
        handles = [t['task_id'] for t in structured['outstanding']]
        assert handles == [t['task_id'] for t in work['tasks'][:8]]
        if width > 8 and not structured.get('remaining_scope'):
            assert structured['remaining_task_ids'] == [t['task_id'] for t in work['tasks'][8:]]
