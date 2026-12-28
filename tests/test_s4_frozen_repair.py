"""Exercise the frozen repair boundary with durable runner receipts."""
import json
from pathlib import Path

import pytest

from capabilities.dataset_authoring.production import COLLECTION_VALIDATION, repaired_question_spec
from pipelines.benchmark.design.production_steps import complete_production_steps
from pipelines.benchmark.execution import runner
from pipelines.benchmark.execution.recovery_tasks import correction_samples, step_tasks
from storage.file_versions import file_version


def test_repair_options_and_diagnostics_preserve_public_contract():
    spec = {'options': ['a: left', 'b: right']}
    assert repaired_question_spec(spec, {'options': [{'id': 'b', 'value': 'right'},
                                                       {'id': 'a', 'value': 'left'}]})['options'] == spec['options'][::-1]
    with pytest.raises(ValueError) as error:
        repaired_question_spec(spec, {'options': ['a: left']})
    rejection = {'item_id': 'A', 'reason': 'question_evidence_rejected', 'detail': str(error.value)}
    task, = step_tasks({'id': 'questions', 'uses': 'templates.produce'},
                       {'state': 'needs_input', 'accepted_collection': 'frozen',
                        'recovery': {'binding': 'item_repairs'}, 'rejections': [rejection]})
    assert task['completion']['binding'] == 'item_repairs'
    assert 'every frozen option' in task['corrections'][0]['fix']
    assert 'private' not in str(correction_samples([{**rejection, 'detail': 'private verifier answer'}]))


def test_ledger_revision_preserves_frozen_request_until_validation(tmp_path, monkeypatch):
    selections = [{'template_ids': [tid], 'count': 1} for tid in ('C01-T01', 'C01-T02')]
    steps = complete_production_steps([
        {'id': 'questions', 'uses': 'templates.produce', 'arguments': {'selections': '$inputs.selections'}},
        {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}},
    ], selections)
    source = tmp_path / 'accepted.jsonl'
    source.write_text('{}')
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'steps': steps, 'assessment': {'execution': ['S1', 'S2', 'S3', 'S4', 'S5']},
                                'inputs': {'selections': selections, 'evidence': str(source), 'scene_sources': []}}))
    run = tmp_path / 'run'
    original = tmp_path / 'original.jsonl'
    row = {'template_id': 'C01-T01', 'row_id': 'one', 'provenance': {'task_id': 'scene', 'revision': 1}}
    original.write_text(json.dumps(row))
    patch = {'questions_1': {'A': {'stem': 'Which view?'}}}

    def execute(step, arguments, directory, env, client):
        name = step['id']
        if name == 'accepted_scenes':
            return {'scene_sources': []}
        if name.startswith('collection_'):
            return {'state': 'completed', 'evidence': str(source), 'collection_revision': 'frozen',
                    'evidence_version': file_version(source)}
        if name != 'questions_1':
            return {'state': 'completed', 'count': 1, 'dataset': str(tmp_path / name)}
        path = Path(arguments['question_evidence'])
        if path != original:
            assert '_s4_item_repairs' not in env
        ref = str((directory / 'question-collection.json').relative_to(run))
        env['_collection_documents'].save(ref, {
            'state': 'completed', 'submitted_evidence': str(path), 'validation_contract': COLLECTION_VALIDATION,
            'items': 1, 'source_versions': {}, 'evidence': str(path), 'evidence_version': file_version(path)})
        if path == original:
            return {'state': 'needs_input', 'stage': 'S4', 'question_collection': ref,
                    'rejections': [{'item_id': 'A', 'reason': 'question_evidence_rejected'}]}
        return {'state': 'completed', 'dataset': str(directory / 'dataset'), 'question_collection': ref}

    monkeypatch.setattr(runner, 'load_policy', lambda *_: {'execution_mode': 'production'})
    monkeypatch.setattr(runner, 'execute_step', execute)
    monkeypatch.setattr(runner, 'verify_delivery', lambda *a, **kw: None)

    def advance(**bindings):
        return runner.run({'plan': str(plan), 'run': str(run), '_workspace': str(tmp_path),
                           'bindings': bindings}, tmp_path)

    initial = advance(question_evidence_by_step={'questions_1': str(original)})
    advance(item_repairs=patch)
    request = run / 'steps/questions_1/request.json'
    saved = request.read_bytes()
    replacement = tmp_path / 'revised.jsonl'
    replacement.write_text('')
    with pytest.raises(ValueError, match='complete 1-row'):
        advance(question_evidence_by_step={'questions_1': str(replacement)})
    replacement.write_text(json.dumps({**row, 'row_id': 'unapproved'}))
    rejected = advance(question_evidence_by_step={'questions_1': str(replacement)})
    assert 'ordered observations' in rejected['steps']['questions_1']['error']
    assert rejected['bindings']['item_repairs'] == patch
    assert request.read_bytes() == saved
    replacement.write_text(json.dumps(row))
    approved = advance(question_evidence_by_step={'questions_1': str(replacement)})
    assert approved['state'] == 'completed'
    assert not approved['bindings']['item_repairs']
    assert approved['steps']['questions_2'] == initial['steps']['questions_2']
    assert json.loads(request.read_bytes())['question_evidence'] == str(replacement)


def test_versioned_frozen_recovery_and_interrupted_commit(tmp_path):
    from pipelines.benchmark.execution.s4_revisions import frozen_repair_bindings, verify_revision

    docs = runner.RunDocuments(tmp_path)
    ledger = tmp_path / 'ledger.jsonl'
    ledger.write_text('{}')
    name = 'steps/q/request.json'
    original = {'question_evidence': 'original.jsonl', 'seed': 42, 'split': 'dev'}
    docs.save(name, original)
    docs.save('receipt.json', {'state': 'completed', 'submitted_evidence': 'original.jsonl',
                               'validation_contract': COLLECTION_VALIDATION,
                               'evidence': str(ledger), 'evidence_version': file_version(ledger)})
    state = {'steps': {'q': {'state': 'failed', 'result': {'question_collection': 'receipt.json'}}}}
    stale = {'question_evidence_by_step': {'q': 'fragment.jsonl'}, 'item_repairs': {'q': {'A': {}}}}
    restored = frozen_repair_bindings(state, stale, docs)
    assert restored['question_evidence_by_step']['q'] == original['question_evidence']
    assert stale['question_evidence_by_step']['q'] == 'fragment.jsonl'
    candidate = {'original': original, 'path': str(ledger), 'version': file_version(ledger)}
    state['pending_question_revisions'] = {'q': candidate}
    docs.save(name, {**original, 'question_evidence': 'staged.jsonl'})
    frozen_repair_bindings(state, stale, docs)
    assert docs.load(name) == original
    ledger.write_text('{"other":1}')
    with pytest.raises(ValueError, match='changed during validation'):
        verify_revision(candidate, {'state': 'completed', 'question_collection': 'receipt.json'}, docs)
    with pytest.raises(ValueError, match='versioned question collection'):
        frozen_repair_bindings(state, stale, docs)
