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
    original = {'question_evidence': 'original.jsonl', 'seed': 42}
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


def test_s4_submission_and_both_receipts_use_confined_bounded_input(tmp_path, monkeypatch):
    from capabilities.dataset_authoring import ledger_input
    from database.access import AccessScope
    from pipelines.benchmark.execution.s4_revisions import stage_revisions, verify_revision
    from service_access.access_scope import TrustedAccess, access_context

    root = tmp_path / 'workspace'
    root.mkdir()
    access = TrustedAccess(AccessScope('host', 'owner', 'workspace', 'owner', 1, 1), str(root))
    docs = runner.RunDocuments(root)
    original = root / 'original.jsonl'
    revised = root / 'revision.jsonl'
    line = json.dumps({'template_id': 'T', 'provenance': {'task_id': 'scene', 'revision': 1}})
    for path in (original, revised):
        path.write_text(line + '\r\n', encoding='utf-8-sig')
    request = {'question_evidence': str(original)}
    docs.save('steps/q/request.json', request)
    state = {'steps': {'q': {'state': 'failed', 'result': {'question_collection': 'before.json'}}}}
    saved = {'question_evidence_by_step': {'q': str(original)}, 'item_repairs': {'q': {'A': {}}}}

    def receipt(name, path, submitted):
        docs.save(name, {'state': 'completed', 'items': 1, 'validation_contract': COLLECTION_VALIDATION,
                         'evidence': str(path), 'submitted_evidence': str(submitted),
                         'evidence_version': file_version(path), 'source_versions': {}})

    def stage(path):
        stage_revisions(state, saved, {'question_evidence_by_step': {'q': str(path)}}, docs)

    receipt('before.json', original, original)
    receipt('after.json', revised, revised)
    outside = tmp_path / 'outside.jsonl'
    outside.write_text(line)
    link = root / 'link.jsonl'
    link.symlink_to(original)
    result = {'state': 'completed', 'question_collection': 'after.json'}
    with access_context(access):
        for path in (outside, link):
            with pytest.raises(PermissionError):
                stage(path)
        assert 'pending_question_revisions' not in state
        stage(revised)
        candidate = state['pending_question_revisions']['q']
        verify_revision(candidate, result, docs)
        with pytest.raises(PermissionError):
            verify_revision({**candidate, 'path': str(link), 'version': file_version(link)}, result, docs)
        for name, path, submitted in [('before.json', outside, original), ('after.json', link, revised)]:
            receipt(name, path, submitted)
            with pytest.raises(PermissionError):
                verify_revision(candidate, result, docs)
            receipt(name, submitted, submitted)
        monkeypatch.setattr(ledger_input, 'LEDGER_LIMIT', 16)
        with pytest.raises(ValueError, match='supported size'):
            stage(revised)
        with pytest.raises(ValueError, match='supported size'):
            verify_revision(candidate, result, docs)
        monkeypatch.setattr(ledger_input, 'LEDGER_LIMIT', 1024)
        monkeypatch.setattr(ledger_input, 'LEDGER_LINES', 1)
        revised.write_text(line + '\n\n')
        with pytest.raises(ValueError, match='at most'):
            stage(revised)


def test_s4_preparation_rechecks_the_staged_version_before_parsing(tmp_path):
    from pipelines.benchmark.execution.source_collection import require_collected_question_sources
    from capabilities.dataset_authoring.ledger_input import ledger_text

    path = tmp_path / 'revision.jsonl'
    path.write_text('{}')
    frozen = file_version(path)
    path.write_text('not valid JSON')
    with pytest.raises(ValueError, match='version changed'):
        require_collected_question_sources(path, {'collected_observations': []}, expected_version=frozen)
    with pytest.raises(ValueError, match='changed while being read'):
        with ledger_text(path) as (stream, _):
            path.write_text('changed')
            assert stream.read() == 'not valid JSON'


def test_wording_only_ledger_routes_by_frozen_question_id_and_keeps_source_edits_on_full_replay(tmp_path):
    from pipelines.benchmark.execution.s4_revisions import presentation_delta

    original = tmp_path / 'questions.jsonl'
    replacement = tmp_path / 'revised.jsonl'
    rows = [{'question_id': key, 'question_spec': {'context': ['old']}, 'evidence_row_id': key}
            for key in ('left', 'right')]
    original.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    version = {'bindings': {'question_evidence_by_step': str(original)},
               'sources': [[str(original), ['file', *file_version(original)]]]}
    state = {'ready_queue': {'items': {'q': {'input_version': version}}}}
    authority = [{'item_id': str(i), 'quality_input': {'record': row}} for i, row in enumerate(reversed(rows))]
    (tmp_path / 'authority.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in authority))
    issues = [{'item_id': '1', 'check': 'review_finding'}]
    changed = {**rows[0], 'question_spec': {'context': ['new']}}

    def route(first, second):
        replacement.write_text(json.dumps(first) + '\n' + json.dumps(second) + '\n')
        return presentation_delta(state, 'q', str(tmp_path), str(replacement), issues)

    assert route(changed, rows[1]) == {'1': {'context': ['new']}}
    assert route({**changed, 'parameters': {'value': 8}}, rows[1]) is None
    assert route(changed, {**rows[1], 'evidence_row_id': 'other'}) is None
    assert route(changed, {**rows[1], 'question_spec': {'context': ['outside']}}) is None
    assert route(rows[1], changed) is None
    assert route(rows[0], rows[1]) is None
    state['bindings'] = {'item_repairs': {'q': {'1': {'stem': 'prior'}}}}
    assert route(changed, rows[1]) is None


def test_repair_resolves_public_dataset_assets_without_shadowing_ledger(tmp_path):
    from pipelines.benchmark.execution.production_stages import resolve_question_attachment

    base = tmp_path / 'tasks' / 'work'
    base.mkdir(parents=True)
    name = 'operations/run/pipeline_run/steps/questions/replay-1/dataset/assets/marker.png'
    published = tmp_path / name
    published.parent.mkdir(parents=True)
    published.touch()
    assert resolve_question_attachment(name, base, tmp_path) == str(published)
    private = 'operations/run/pipeline_run/steps/questions/replay-1/dataset/authority.jsonl'
    (tmp_path / private).touch()
    assert resolve_question_attachment(private, base, tmp_path) == private
    asset = 'tasks/calibration/view.json'
    (tmp_path / asset).parent.mkdir()
    (tmp_path / asset).touch()
    assert resolve_question_attachment(asset, base, tmp_path) == str(tmp_path / asset)
    outside = 'tasks/../config.json'
    (tmp_path / 'config.json').touch()
    assert resolve_question_attachment(outside, base, tmp_path) == outside
    (base / name).parent.mkdir(parents=True)
    (base / name).touch()
    assert resolve_question_attachment(name, base, tmp_path) == name
