"""Exercise the role decision that follows rejected controls and the final release gate."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from capabilities.dataset_authoring import production
from capabilities.dataset_authoring.source_binding import fill_certified_derivation_source
from capabilities.evaluation.benchmark import delivery_quality as quality
from pipelines.benchmark.execution.delivery_contract import verify_package
from pipelines.benchmark.execution.recovery_tasks import control_feedback, readiness_tasks
from storage.artifacts import jsonl, read, write
from tests.test_counterfactual_proofs import sample


@pytest.mark.parametrize('recipe', ['plain text', ['steps'], False])
def test_bad_derivations_are_role_local_and_repairable_in_sequence(sample, monkeypatch, recipe):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    (sample.root / 'question_controls.json').unlink()
    broken = {'changed': sample.record('chair'), 'invariant': sample.record('desk')}
    for record in broken.values():
        record['provenance']['derivation'] = recipe
        with pytest.raises(ValueError, match='provenance.derivation must be an object'):
            fill_certified_derivation_source(record, sample.templates[sample.tid], {}, sample.root)
    report = sample.audit(broken)
    issue = next(row for row in report['issues'] if row['check'] == 'template_controls')
    assert issue['role_diagnostics'] == {
        role: {'code': 'derivation', 'field': 'provenance.derivation'} for role in broken}
    assert control_feedback(issue)['role_diagnostics'] == issue['role_diagnostics']
    report = sample.audit({'invariant': sample.record('desk')})
    issue = next(row for row in report['issues'] if row['check'] == 'template_controls')
    assert issue['required'] == ['changed']
    proof = report['control_proofs']['base']['invariant']
    final = sample.audit({'changed': sample.record('chair')})
    assert final['issues_by_check'] == {'independent_review': 1}
    assert final['control_proofs']['base']['invariant'] == proof


@pytest.mark.parametrize('malformed', [{}, {'code': ['private']}, {'code': 'private'},
                                      {'code': 'public_parameter', 'field': 'private'}])
def test_opaque_diagnostic_cannot_expose_raw_validation_details(malformed):
    result = control_feedback({'check': 'template_controls', 'required': ['invariant'],
                               'issue': 'private', 'role_diagnostics': {'invariant': malformed}})
    assert result['role_diagnostics'] == {'invariant': {'code': 'source_validation'}}
    assert 'private' not in str(result)


@pytest.mark.parametrize('role', ['changed', 'invariant'])
@pytest.mark.parametrize('failure', ['scene_lineage', 'wrong_effect', 'oracle_mismatch', 'source_item'])
def test_diagnosis_follows_the_failed_role_through_partial_resubmission(sample, monkeypatch, role, failure):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    (sample.root / 'question_controls.json').unlink()
    good = {'changed': sample.record('chair'), 'invariant': sample.record('desk')}
    peer = 'invariant' if role == 'changed' else 'changed'
    invalid = {
        'scene_lineage': sample.record('chair', 'other-room'),
        'wrong_effect': good[peer],
        'oracle_mismatch': sample.record('invalid'),
        'source_item': {'item_id': 'missing'},
    }
    first = sample.audit({role: invalid[failure], peer: good[peer]})
    issue = next(row for row in first['issues'] if row['check'] == 'template_controls')
    assert issue['required'] == [role]
    assert issue['verified_roles'] == [peer]
    assert issue['role_diagnostics'] == {role: {'code': failure}}
    proof = first['control_proofs']['base'][peer]

    # A new proposal may be rejected even though an earlier proof remains valid.
    updated = sample.audit({role: invalid[failure], peer: sample.record('invalid')})
    current = next(row for row in updated['issues'] if row['check'] == 'template_controls')
    assert updated['control_proofs']['base'] == {peer: proof}
    assert control_feedback(current) == control_feedback(issue)
    repaired = sample.audit({role: good[role]})
    assert repaired['issues_by_check'] == {'independent_review': 1}
    assert repaired['control_proofs']['base'][peer] == proof


def test_preflight_projection_shrinks_when_peer_is_submitted(sample, monkeypatch):
    monkeypatch.setattr(quality, 'question_controls', lambda *args, **kwargs: {})
    (sample.root / 'question_controls.json').unlink()
    report = sample.audit({'changed': sample.record('chair', 'other'), 'invariant': sample.record('invalid')})
    issue = next(row for row in report['issues'] if row['check'] == 'template_controls')
    assert issue['role_diagnostics'] == {'changed': {'code': 'scene_lineage'}, 'invariant': {'code': 'oracle_mismatch'}}
    # Change only the narrative to prove the decision comes from the role ledger.
    issue['issue'] = 'Private stale diagnosis: invariant: expected effect'
    source = {'item_ids': ['base'], 'counterfactual_preflight': {'issues': [issue]}}
    state = {'steps': {'draft': {'state': 'completed', 'result': source}}}
    plan = {'steps': [{'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$draft.dataset'}}]}
    for proposal, roles in [({}, ['changed', 'invariant']), ({'invariant': sample.record('desk')}, ['changed']),
                            ({'changed': sample.record('chair')}, ['invariant'])]:
        state['bindings'] = {'question_quality_controls': {'base': proposal}}
        task, = readiness_tasks(plan, state)
        assert task['scope']['required_controls'] == {'base': roles}
        reason = task['corrections'][0]['reason']
        assert 'Private' not in reason and 'expected effect' not in reason
        assert ('lineage' in reason) == ('changed' in roles)
        assert ('solver' in reason) == ('invariant' in roles)


@pytest.fixture
def released(sample, monkeypatch):
    """Use a controlled scene and reviewer with the real auditor and publisher."""
    root = sample.root
    review = root / 'review.json'
    write(review, {'reviewer': 'independent'})
    monkeypatch.setattr(quality, 'current_access', lambda: SimpleNamespace(root_path=root, template_key='test'))
    monkeypatch.setattr(quality, 'review_key', lambda *args: review.name)
    monkeypatch.setattr(quality, 'review_receipt', lambda *args: {
        'public': {'item': {}}, 'reviewer': 'independent',
        'result': {'status': 'answerable', 'answer': {'label': 'A'}, 'findings': []}})
    monkeypatch.setattr(production, 'SceneReceipts', lambda _: sample.receipts)
    source = 'authority/sources/answer.json'
    (root / source).parent.mkdir(parents=True)
    write(root / source, {'answer': sample.gold['answer']})
    sample.gold.update(source=source, output_schema=sample.question['output_schema'],
                       output_kind=sample.question['output_kind'])
    jsonl(root / 'questions.jsonl', [sample.question])
    jsonl(root / 'authority.jsonl', [sample.gold])
    write(root / 'quality_report.json', {
        'execution_mode': 'production', 'source_scenes': [{'task_id': 'room', 'revision': 1}],
        'requested': 1, 'accepted': 1, 'shortfall': 0, 'requested_per_template': {sample.tid: 1},
        'purpose': 'evaluation'})
    directory = root / 'export'
    directory.mkdir()

    def publish(record):
        args = {'dataset': root, '_workspace': root, '_quality_controls': {'base': {'changed': record}}}
        return production.package(args, directory, audit=quality.audit_delivery)

    pending = publish(sample.record('chair', 'other-room'))
    assert pending['state'] == 'needs_input'
    assert not list(directory.glob('delivery-*'))
    result = publish(sample.record('chair'))

    def verify():
        return verify_package(root, result, [sample.question], [sample.gold], batch_work={})

    assert verify() == 1
    return result, verify


@pytest.mark.parametrize('part', ['public_bundle', 'authority_bundle', 'delivery_receipt', 'item_quality'])
def test_release_rejects_post_audit_drift_and_recovers_the_original_package(released, part):
    result, verify = released
    path = Path(result[part])
    original = path.read_bytes()
    if part.endswith('_bundle'):
        path.write_bytes(original[:len(original) // 2])
    elif part == 'delivery_receipt':
        write(path, {**read(path), 'accepted': 2})
    else:
        report = read(path)
        report['control_proofs']['base'].pop('changed')
        write(path, report)
    with pytest.raises(ValueError):
        verify()
    path.write_bytes(original)
    assert verify() == 1
