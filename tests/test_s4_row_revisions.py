"""Incremental S4 revision uses reviewed identities and an immutable source receipt."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from capabilities.dataset_authoring.production import COLLECTION_VALIDATION
from pipelines.benchmark.execution.documents import RunDocuments
from pipelines.benchmark.execution.s4_revisions import retained_counts
from pipelines.benchmark.execution.targeted_replay import prepare_replay
from storage.artifacts import rows
from storage.file_versions import file_version


def write_rows(path, records):
    path.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
    return str(path)


@pytest.fixture
def revision(tmp_path):
    docs = RunDocuments(tmp_path)
    plan = {'assessment': {'execution': ['S3', 'S4', 'S5']}, 'steps': [
        {'id': 'q', 'uses': 'templates.produce', 'arguments': {'evidence': '$collection.evidence'}},
        {'id': 'package', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}]}
    original = [{'template_id': tid, 'evidence_row_id': source, 'question_spec': {'stem': 'Old'}}
                for tid, source in [('custom', 'a'), ('custom', 'b'), ('other', 'a'), ('other', 'b')]]
    original[0]['question_group'] = {'id': 'pair', 'member_id': 'first'}
    original[1]['question_group'] = {'id': 'pair', 'member_id': 'second'}
    path = write_rows(tmp_path / 'original.jsonl', original)
    frozen = write_rows(tmp_path / 'frozen.jsonl', original)
    write_rows(tmp_path / 'authority.jsonl', [
        {'item_id': str(i), 'template_id': record['template_id'], 'quality_input': {'record': record}}
        for i, record in enumerate(reversed(original))])
    docs.save('audit.json', {'issues': [{'item_id': '3', 'check': 'blind_answer_disagreement'}]})
    docs.save('collection.json', {'validation_contract': COLLECTION_VALIDATION, 'state': 'completed',
                                  'evidence': frozen, 'evidence_version': file_version(frozen),
                                  'submitted_evidence': path, 'items': 4})
    version = {'bindings': {'question_evidence_by_step': path}, 'sources': [[path, ['file', *file_version(path)]]]}
    state = {'ready_queue': {'items': {'q': {'input_version': version}}},
             'steps': {'q': {'state': 'completed', 'result': {'dataset': str(tmp_path),
                         'requested': 4, 'accepted': 4, 'question_collection': 'collection.json'}},
                       'package': {'state': 'needs_input', 'result': {'item_quality': str(tmp_path / 'audit.json')}}}}

    def submit(records, name='candidate.jsonl'):
        request = {'step': 'q', 'question_evidence': write_rows(tmp_path / name, records)}
        return prepare_replay(plan, state, request, tmp_path, docs, allow_item_delta=True)

    return original, state, docs, submit


def test_unnamed_questions_use_template_and_evidence_instead_of_position(revision):
    original, state, _, submit = revision
    before = deepcopy(state)
    change = {**original[0], 'question_spec': {'stem': 'New'}}
    assert submit([change]) == {'item_repairs': {'q': {'3': {'stem': 'New'}}}}
    assert state == before
    with pytest.raises(ValueError, match='full 4-row'):
        submit([change, change], 'duplicated.jsonl')
    assert state == before


def test_partial_replay_preserves_unrelated_items_and_invalidates_group(revision, tmp_path):
    original, state, docs, submit = revision
    change = {**original[0], 'parameters': {'value': 42}}
    state['bindings'] = submit([change])
    revised = Path(state['bindings']['question_evidence_by_step']['q'])
    assert rows(revised) == [change, *original[1:]]
    assert docs.load('replays/1/q.json')['step_receipt']['state'] == 'completed'
    assert not state['steps']
    state['steps']['q'] = {'state': 'failed', 'error': 'replacement rejected'}
    assert state['targeted_replays'][0]['affected_items'] == ['2', '3']
    assert retained_counts(state, 'q', docs) == {'other': 2}
    (tmp_path / 'frozen.jsonl').write_text('{}')
    assert not retained_counts(state, 'q', docs)


def test_replay_tracks_all_edits_and_rejects_changed_input_versions(revision):
    original, state, docs, submit = revision
    replacement = deepcopy(original)
    replacement[-1]['parameters'] = {'value': 1}
    state['bindings'] = submit(replacement)
    assert retained_counts(state, 'q', docs) == {'other': 1}
    Path(state['bindings']['question_evidence_by_step']['q']).write_text('{}')
    assert not retained_counts(state, 'q', docs)


def test_patch_may_use_separate_workspace_and_frozen_item_id(revision, tmp_path):
    original, state, docs, submit = revision
    other = tmp_path / 'repair'
    other.mkdir()
    (other / 'public.json').write_text('{}')
    edit = {'item_id': '0', 'question_assets': [{'path': 'public.json'}], 'parameters': {'point': 1}}
    state['bindings'] = submit([edit], 'repair/one.jsonl')
    merged = rows(state['bindings']['question_evidence_by_step']['q'])
    assert merged[:3] == original[:3]
    assert merged[3]['evidence_row_id'] == 'b'
    assert merged[3]['question_assets'][0]['path'] == str(other / 'public.json')
    assert retained_counts(state, 'q', docs) == {'other': 1}


def test_reordered_full_draft_resets_only_changed_and_flagged_groups(revision):
    original, state, docs, submit = revision
    state['bindings'] = submit(list(reversed(original)))
    assert rows(state['bindings']['question_evidence_by_step']['q']) == original
    assert retained_counts(state, 'q', docs) == {'other': 2}


def test_rejected_replay_can_receive_further_patches_against_its_pinned_rows(revision, tmp_path):
    from pipelines.benchmark.execution.runner import step_evidence_bindings

    original, state, docs, submit = revision
    first = {**original[0], 'parameters': {'value': 1}}
    state['bindings'] = submit([first])
    state['steps']['q'] = {'state': 'needs_input'}
    second = {**original[1], 'parameters': {'value': 2}}
    path = write_rows(tmp_path / 'second.jsonl', [second])
    submitted = {'question_evidence_by_step': {'q': path}}
    plan = {'assessment': True, 'steps': [{'id': 'q', 'uses': 'templates.produce'}]}
    state['bindings'] = step_evidence_bindings(plan, state, submitted, state['bindings'], tmp_path, docs)
    revised = Path(state['bindings']['question_evidence_by_step']['q'])
    assert rows(revised) == [first, second, *original[2:]]
    assert retained_counts(state, 'q', docs) == {'other': 2}


def test_ambiguous_frozen_identity_never_selects_an_item_by_position(revision, tmp_path):
    original, state, _, submit = revision
    path = tmp_path / 'authority.jsonl'
    authority = rows(path)
    write_rows(path, [*authority, {**authority[-1], 'item_id': 'extra'}])
    before = deepcopy(state)
    with pytest.raises(ValueError, match='full 4-row'):
        submit([{**original[0], 'question_spec': {'stem': 'Other'}}])
    assert state == before


def test_native_row_reuse_expires_on_event_attachment_or_trajectory_change(tmp_path):
    from capabilities.dataset_authoring.replay_cache import CollectionReplay
    from pipelines.benchmark.execution.production_stages import _replay_inputs

    template = {'protocol': {'interaction_required': True}}
    trajectory, event, attachment = (tmp_path / name for name in ('trajectory', 'event', 'attachment'))
    for path in (trajectory, event, attachment):
        path.write_bytes(b'1')
    episode = {'path': str(trajectory), 'event': {'evidence': {'path': str(event)}}}
    row = {'provenance': {'path': str(trajectory), 'native_episode_id': 'registered'},
           'assets': [str(attachment)]}

    def versions(current):
        return _replay_inputs(template, row, tmp_path, {}, set(), require_episode=True,
                              require_locomotion=False, derive_answer=True, episode=current)

    replay = CollectionReplay(tmp_path, {})
    assert versions(None) is None
    expected = {'identity': ['bound', 'public']}
    for path in (event, attachment, trajectory):
        before = versions(episode)
        replay.remember('key', before, before, expected)
        assert replay.get('key', versions(episode)) == expected
        path.write_bytes(b'changed')
        assert replay.get('key', versions(episode)) is None


def test_replay_admits_unchanged_row_once_but_rechecks_a_flagged_row():
    from tests.test_retained_collection import RetainedCollectionTests

    fixture = RetainedCollectionTests()
    fixture.setUp()
    try:
        fixture.environment['inputs']['selections'][0]['count'] = 2
        row = {**fixture.record, 'question_id': 'question'}
        first = fixture.collect([row])
        fixture.environment['_s4_reusable_rows'] = {('question', 'question')}
        second = fixture.collect([row])
        fixture.environment['_s4_reusable_rows'] = set()
        third = fixture.collect([row])
        assert first['row_replay'] == {'executed': 1}
        assert second['row_replay'] == {'reused': 1}
        assert third['row_replay'] == {'invalidated': 1, 'executed': 1}
        assert first['shortfall'] == second['shortfall'] == third['shortfall']
    finally:
        fixture.doCleanups()
