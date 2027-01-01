"""Control admission and release checks over frozen baselines and partial retries."""
from copy import deepcopy
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from capabilities.evaluation.benchmark import delivery_quality as quality
from capabilities.task_catalog.benchmark import all_templates
from storage.artifacts import read, write


@pytest.fixture
def sample(tmp_path, monkeypatch):
    """Use a tiny scene oracle while exercising production sampling, replay checks and journals."""
    tid = 'C28-T01'
    template = next(row for row in all_templates() if row['id'] == tid)
    presentation = {'stem': 'Which view shows more of the object?', 'context': [], 'conditions': [],
                    'options': ['A', 'B', 'same']}
    question = {'item_id': 'base', 'template_id': tid, 'question_presentation': presentation,
                'output_schema': template['output_schema'], 'output_kind': template['output_kind'],
                'scene_group_id': 'room', 'media': [], 'assets': []}

    def record(target='rug', task='room'):
        return {'item_id': target, 'template_id': tid, 'question_spec': deepcopy(presentation),
                'parameters': {'object': target, 'viewA': 0, 'viewB': 1, 'epsilon': .05},
                'provenance': {'task_id': task, 'revision': 1, 'path': 'truth.json'}}

    original = record()
    gold = {'item_id': 'base', 'template_id': tid, 'parameters': original['parameters'],
            'answer': {'label': 'A'}, 'source_provenance': original['provenance'],
            'quality_input': {'record': original, 'base': str(tmp_path)}}

    def receipt(row):
        origin = row['provenance']
        return {'task_id': origin['task_id'], 'scene_group_id': origin['task_id'], 'revision': 1}

    def replay(template, row, base, receipts, policy, public_projection=None, **kwargs):
        if public_projection:
            row = quality.apply_public_control(row, template, public_projection)
        if row['parameters']['object'] == 'invalid':
            raise ValueError('The fixed replay disagrees with the submitted answer')
        label = 'B' if row['parameters']['object'] == 'chair' else 'A'
        return {**row, 'receipt': receipt(row), 'source_provenance': row['provenance'], 'oracle': {'label': label},
                'quality_dependencies': set(), 'media': [], 'assets': [], 'provided_information': [],
                'reference_frame': 'world'}

    receipts = SimpleNamespace(for_record=receipt, require=lambda origins: None)
    monkeypatch.setattr(quality, 'replay', replay)
    monkeypatch.setattr(quality, 'validate_spec', lambda spec, *args: spec)
    monkeypatch.setattr(quality, 'review_score', lambda gold, answer, *args: {'success': gold['answer'] == answer})
    monkeypatch.setattr(quality, 'requires_wording_review', lambda *args: False)
    monkeypatch.setattr(quality, 'verify_public_binding', lambda *args, **kw: set())
    monkeypatch.setattr(quality, 'validate_choice', lambda *args, **kw: None)
    monkeypatch.setattr(quality, 'project_assessment_packet', lambda question, *args: (question, None, None))
    monkeypatch.setattr('capabilities.scene_library.source_policy.load_policy', lambda *args: {})
    monkeypatch.setattr(quality, 'review_receipt', lambda *args: None)
    write(tmp_path / 'protocols.json', {'templates': [template]})
    answers, templates = {'base': gold}, {tid: template}
    early = quality.preflight_counterfactuals([question], answers, templates, receipts, {}, None)
    write(tmp_path / 'question_controls.json', early)

    def audit(pair):
        args = {'_workspace': tmp_path, '_quality_controls': {'base': pair}}
        path, _ = quality.audit_delivery(tmp_path, tmp_path, [question], answers, receipts, args, None)
        return read(path)

    return SimpleNamespace(root=tmp_path, tid=tid, question=question, gold=gold, record=record,
                           answers=answers, templates=templates, early=early, receipts=receipts, audit=audit)


def test_failed_replacements_keep_original_projection_during_blind_review(sample):
    assert sample.early['issues'][0]['required'] == ['changed']
    original = sample.early['proofs']['base']['invariant']
    report = sample.audit({'changed': sample.record('chair', 'another-room'), 'invariant': sample.record()})
    review, controls = report['issues']
    assert review['check'] == 'independent_review'
    assert controls['required'] == ['changed']
    assert controls['verified_roles'] == ['invariant']
    assert 'lineage' in controls['issue'] and 'repeats the original' in controls['issue']
    assert report['control_proofs']['base'] == {'invariant': original}


def test_good_replacement_and_failed_peer_recheck_the_actual_pair(sample):
    report = sample.audit({'changed': sample.record('chair'), 'invariant': sample.record('invalid')})
    assert report['issues_by_check'] == {'independent_review': 1}
    proofs = report['control_proofs']['base']
    assert proofs['invariant'] == sample.early['proofs']['base']['invariant']
    assert proofs['changed']['baseline_revision'] == proofs['invariant']['baseline_revision']
    assert proofs['changed']['intervention_revision'] != proofs['invariant']['intervention_revision']
    assert 'fixed replay' in str(report['control_feedback'])


def test_pending_disagreement_does_not_discard_control_progress(sample, monkeypatch):
    monkeypatch.setattr(quality, 'review_receipt', lambda *args: {
        'public': {'item': {}}, 'reviewer': 'blind',
        'result': {'status': 'answerable', 'answer': {'label': 'B'}, 'findings': []}})
    report = sample.audit({'changed': sample.record('invalid'), 'invariant': sample.record()})
    assert report['issues_by_check'] == {'blind_answer_disagreement': 1, 'template_controls': 1}
    assert report['issues'][1]['required'] == ['changed']
    assert report['issues'][1]['verified_roles'] == ['invariant']


def test_role_snapshot_survives_incomplete_journal_and_rejects_stale_baseline(sample, monkeypatch):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    (sample.root / 'question_controls.json').unlink()
    before = sample.audit({'invariant': sample.record('desk')})
    assert before['issues'][1]['required'] == ['changed']
    with (sample.root / '.item-quality-resume.jsonl').open('ab') as journal:
        journal.write(b'{"partial"')
    after = sample.audit({'changed': sample.record('chair'), 'invariant': sample.record('invalid')})
    assert after['issues_by_check'] == {'independent_review': 1}
    assert after['control_proofs']['base']['invariant'] == before['control_proofs']['base']['invariant']
    sample.question['question_presentation']['stem'] = 'Which view shows more of the rug?'
    repaired = sample.audit({'changed': sample.record('chair')})
    assert repaired['issues'][1]['required'] == ['invariant']
    assert repaired['issues'][1]['verified_roles'] == ['changed']
    assert repaired['control_proofs']['base']['changed']['baseline_revision'] != sample.early['baselines']['base']


def test_stale_frozen_baseline_cannot_supply_a_role(sample, monkeypatch):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    sample.gold['quality_input']['record']['parameters']['epsilon'] = .2
    report = sample.audit({'changed': sample.record('chair')})
    assert report['issues'][1]['required'] == ['invariant']
    assert set(report['control_proofs']['base']) == {'changed'}


def test_individually_valid_but_dependent_controls_leave_pair_open(sample, monkeypatch):
    # Two individually verified effects with the same measurement identity cannot
    # silently fall back to the preflight pair.
    independent = quality.control_identity
    monkeypatch.setattr(quality, 'control_identity', lambda row:
                        independent(row) if row['parameters']['object'] == 'rug' else ('same-binding',))
    report = sample.audit({'changed': sample.record('chair'), 'invariant': sample.record('desk')})
    controls = report['issues'][1]
    assert controls['pair_conflict'] is True
    assert controls['required'] == ['changed', 'invariant']
    assert 'verified_roles' not in controls
    assert set(report['control_proofs']['base']) == {'changed', 'invariant'}


def test_controls_cannot_shift_the_draw_to_an_easier_question(sample):
    questions = [{**sample.question, 'item_id': f'q{i}'} for i in range(8)]
    answers = {row['item_id']: {**sample.gold, 'item_id': row['item_id']} for row in questions}
    work = quality.quality_work(questions, answers, sample.templates)
    easy = next(item for item, checks in work.items() if not checks['control'])
    alternatives = {easy: {'changed': sample.record('chair'), 'invariant': sample.record('desk')}}
    assert quality.quality_work(questions[::-1], answers, sample.templates, variants=alternatives) == work
    assert quality.quality_work(questions, answers, sample.templates, review_variants=alternatives) == work


def test_stale_sibling_invalidates_only_its_dependent_role(sample, monkeypatch):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    old = sample.early
    old['pairs']['base'] = {**old['partials'].pop('base'), 'changed': sample.record('chair')}
    old['source_items']['base']['changed'] = 'missing_sibling'
    write(sample.root / 'question_controls.json', old)
    report = sample.audit({'changed': sample.record('invalid')})
    assert report['issues'][1]['verified_roles'] == ['invariant']
    assert report['issues'][1]['required'] == ['changed']


def test_role_replay_cache_needs_the_same_source_files_and_intervention(sample, monkeypatch):
    dependency = sample.root / 'accepted-frame'
    dependency.write_bytes(b'frame')
    replay = quality.replay
    calls = []

    def tracked(*args, **kwargs):
        result = replay(*args, **kwargs)
        calls.append(result['parameters']['object'])
        result['quality_dependencies'].add(dependency)
        return result

    monkeypatch.setattr(quality, 'replay', tracked)
    cache, proofs = {}, {}
    check = partial(quality.check_control_trial, sample.gold, sample.templates[sample.tid],
                    receipts=sample.receipts, policy={}, config=None, control_cache=cache,
                    baseline_revision=sample.early['baselines']['base'], proofs=proofs)
    one = {'invariant': sample.record('desk')}
    with pytest.raises(quality.QualityWorkRequired) as pending:
        check(one, {'invariant': sample.root}, {})
    assert pending.value.verified_roles == ['invariant']
    pair = {**one, 'changed': sample.record('chair')}
    bases = dict.fromkeys(pair, sample.root)
    assert check(pair, bases, {}) == {dependency}
    assert calls == ['desk', 'chair']
    old = proofs['invariant']['revision']
    dependency.write_bytes(b'changed frame')
    assert check(pair, bases, {}) == {dependency}
    assert calls == ['desk', 'chair', 'chair', 'desk']
    assert proofs['invariant']['revision'] != old
    with pytest.raises(quality.QualityWorkRequired, match='lineage'):
        check({**pair, 'changed': sample.record('chair', 'other')}, bases, {})
    assert calls[-1] == 'chair'


def test_s4_partial_is_invalidated_by_policy_and_program_changes(sample, monkeypatch):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    for policy, template in [({'allowed': ['another']}, sample.templates[sample.tid]),
                             ({}, {**sample.templates[sample.tid], 'protocol_version': 'revised'})]:
        progress = {}
        validate = partial(quality.check_control_trial, receipts=sample.receipts, policy=policy, config=None)
        pair, _ = quality.control_inputs(sample.root, [sample.question], sample.answers, {sample.tid: template},
                                         {'base': {'changed': sample.record('chair')}}, {}, policy=policy,
                                         projections={}, validate_trial=validate, verified_roles=progress)
        assert not pair
        assert progress == {'base': ['changed']}


def test_unfrozen_packet_cannot_start_or_seal_a_blind_review(sample, monkeypatch):
    monkeypatch.setattr(quality, 'current_access', lambda: SimpleNamespace(template_key='fixture'))
    monkeypatch.setattr(quality, 'workspace_path', Path)
    write(sample.root / 'quality_report.json', {'execution_mode': 'production', 'state': 'needs_evidence',
                                                 'counterfactual_preflight': {'frozen': False}})
    for seal in (False, True):
        with pytest.raises(ValueError, match='frozen S4 public packet'):
            quality.item_review({'dataset': sample.root, 'item_id': 'base'}, seal=seal)


def test_current_pair_and_blind_receipt_are_required_at_release(sample, monkeypatch):
    reviewer = 'independent'
    receipt_file = sample.root / 'sealed.json'
    receipt_file.write_text('sealed')
    monkeypatch.setattr(quality, 'current_access', lambda: SimpleNamespace(root_path=sample.root, template_key='test'))
    monkeypatch.setattr(quality, 'review_key', lambda *args: Path(receipt_file.name))
    monkeypatch.setattr(quality, 'review_receipt', lambda *args: {
        'public': {'item': {}}, 'reviewer': reviewer,
        'result': {'status': 'answerable', 'answer': {'label': 'A'}, 'findings': []}})
    report = sample.audit({'changed': sample.record('chair')})
    assert report['state'] == 'passed', report['issues']
    verify = partial(quality.verify_delivery_proofs, questions=[sample.question], answers=sample.answers,
                     templates=sample.templates, batch_work={})
    verify(report)
    missing = deepcopy(report)
    missing['checked'][0]['review_receipts'] = []
    with pytest.raises(ValueError, match='independent review'):
        verify(missing)
    missing = deepcopy(report)
    missing['sample']['base']['review'] = False
    with pytest.raises(ValueError, match='frozen batch'):
        verify(missing)
    sample.gold['answer'] = {'label': 'B'}
    with pytest.raises(ValueError, match='current baseline'):
        verify(report)
