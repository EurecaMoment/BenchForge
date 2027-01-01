"""S4 binds certified inputs before publishing and revises only the requested slots."""
import pytest

from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.design.measurement_slots import bind_items, candidate_slots, scope_measurements, shard_slots
from pipelines.benchmark.execution.runner import step_evidence_bindings
from pipelines.benchmark.execution.s4_revisions import stage_partial_rows
from pipelines.benchmark.execution.source_collection import observation_identity, require_collected_question_sources
from storage.artifacts import jsonl, rows
from storage.file_versions import file_version
from tests.test_s4_row_revisions import revision


def source_receipt(root, templates):
    ledger = root / 'frozen.jsonl'
    frozen, proof, authored = [], [], []
    for index, template in enumerate(templates, 1):
        origin = {'task_id': f'scene-{index}', 'revision': 3}
        links = {'evidence_row_id': f'row-{index}', 'evidence_id': f'proof-{index}'}
        frozen.append({'template_id': template['id'], 'row_id': links['evidence_row_id'],
                       'provenance': origin, 'media': [str(root / f'view_{n}.png') for n in (4, 5)],
                       '_observation_admission': {'evidence_id': links['evidence_id']}})
        proof.append({'template_id': template['id'], **links})
        authored.append({'template_id': template['id'], 'task_id': template['task_id'],
                         'provenance': {**origin, **links}, 'question_spec': {}})
    jsonl(ledger, frozen)
    return {'evidence': str(ledger), 'evidence_version': file_version(ledger),
            'collected_observations': [observation_identity(row, root) for row in frozen],
            'measurement_feasibility': {'rows': proof}}, authored


def test_nested_selectors_inherit_authority_for_every_registered_template(tmp_path):
    templates = all_templates()
    assert len(templates) >= 587
    collection, proposal = source_receipt(tmp_path, templates)
    path = tmp_path / 'questions.jsonl'
    jsonl(path, reversed(proposal))
    accepted = require_collected_question_sources(path, collection)
    assert len(accepted) == len(templates)
    for (_, row), expected in zip(accepted, reversed(proposal)):
        assert row['catalog_task_id'] == expected['task_id']
        assert row['provenance']['task_id'] == expected['provenance']['task_id']
        assert row['evidence_id'] == expected['provenance']['evidence_id']
        assert row['evidence_row_id'] == expected['provenance']['evidence_row_id']
        assert 'task_id' not in row and 'evidence_id' not in row['provenance']


def test_nested_selectors_reject_inconsistent_row_proof_or_revision_per_record(tmp_path):
    templates = [row for row in all_templates() if row['task_id'] == 'C72']
    collection, authored = source_receipt(tmp_path, (templates * 4)[:10])
    path = tmp_path / 'questions.jsonl'
    conflicts = []
    for proposal in authored:
        for field, value in [('evidence_id', 'wrong'), ('evidence_row_id', 'wrong'), ('revision', 4)]:
            conflicts.append({**proposal, 'provenance': {**proposal['provenance'], field: value}})
    jsonl(path, [*authored, *conflicts])
    excluded = []
    assert len(require_collected_question_sources(path, collection, excluded=excluded)) == 10
    assert len(excluded) == 30
    assert [row['record'] for row in excluded] == list(range(11, 41))
    for change in ({'task_id': 'C01'}, {'catalog_task_id': 'C01'}, {'scene_revision': True},
                   {'evidence_row_id': 'row-2'}, {'candidate_ref': 'proof-2'}, {'evidence_id': 'proof-2'}):
        jsonl(path, [{**authored[0], **change}])
        with pytest.raises(ValueError, match='conflicts'):
            require_collected_question_sources(path, collection)


def test_candidate_ref_and_camera_index_resolve_only_one_verified_source(tmp_path):
    template = all_templates()[0]
    collection, _ = source_receipt(tmp_path, [template, template])
    path = tmp_path / 'questions.jsonl'
    proposal = {'question_spec': {'observation_inputs': [
        {'source': 'media', 'camera_index': camera, 'representation': 'image', 'label': f'View {n}'}
        for n, camera in enumerate((4, 5))]}}
    jsonl(path, [proposal])
    with pytest.raises(ValueError, match='exactly one'):
        require_collected_question_sources(path, collection)
    proposal['candidate_ref'] = 'proof-2'
    jsonl(path, [proposal])
    record = require_collected_question_sources(path, collection)[0][1]
    assert record['provenance']['task_id'] == 'scene-2'
    assert [ref['index'] for ref in record['question_spec']['observation_inputs']] == [0, 1]
    proposal['question_spec']['observation_inputs'][1]['index'] = 0
    jsonl(path, [proposal])
    with pytest.raises(ValueError, match='conflicts'):
        require_collected_question_sources(path, collection)


def test_custom_program_uses_its_registered_task_and_pinned_media(tmp_path):
    from capabilities.task_catalog.benchmark import catalog_definitions
    from capabilities.task_catalog.template_admission import planned_template_scope
    from tests.test_template_proposal_v3 import proposal

    design = proposal({'task_id': 'C19', 'base_template_id': 'C19-T01'})
    with planned_template_scope([{'design': design, 'candidate_key': 'trial'}], catalog_definitions()) as scope:
        template, = scope.values()
        receipt, authored = source_receipt(tmp_path, [template])
        path = tmp_path / 'questions.jsonl'
        jsonl(path, authored)
        media = tmp_path / 'view_4.png'
        media.write_bytes(b'original')
        receipt['source_versions'] = {str(media): file_version(media)}
        verified = require_collected_question_sources(path, receipt)[0][1]
        assert verified['catalog_task_id'] == 'C19'
        assert verified['template_id'] == template['id']
        media.write_bytes(b'replaced media')
        with pytest.raises(ValueError, match='certified S3 file changed'):
            require_collected_question_sources(path, receipt)


def allocation(size):
    assignment = {'route': [f'goal:{i + 1}' for i in range(size)]}
    plan = {'assessment': True, 'inputs': {'selections': [{'template_ids': ['route'], 'count': size}]},
            'measurement_slots': dict.fromkeys(assignment['route'], 'route'),
            'requirement_contract': {'bindings': [{'objective_id': 'goal', 'template_id': 'route', 'target': size}]},
            'steps': [{'id': 'questions', 'uses': 'templates.produce',
                       'arguments': {'selections': '$inputs.selections', 'evidence': '$collect.evidence'}},
                      {'id': 'publish', 'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}}]}
    return plan, assignment


@pytest.mark.parametrize('count,missing', [(4, [3]), (4, [4]), (25, list(range(3, 22)))])
def test_exact_repair_scope_uses_pinned_admissions_and_expands_groups(count, missing):
    plan, assignment = allocation(count)
    links = {slot: {'record': i, 'template_id': 'route', 'evidence_row_id': f'e{i}', 'admitted': i not in missing,
                    **({'group_id': 'pair'} if i in (1, missing[0]) else {})}
             for i, slot in enumerate(assignment['route'], 1)}
    state = {'steps': {'questions': {'state': 'needs_input', 'result': {'slot_reservations': links}}}}
    task = {'step': 'questions', 'target_step': 'questions', 'operation': 'repair_questions',
            'scope': {'rows': missing, 'missing': {'route': len(missing)}}}
    scope_measurements(plan, state, [task], lambda *_: {})
    assert task['scope']['allocation'] == assignment
    assert task['scope']['write_set'] == {'route': [f'goal:{i}' for i in missing]}
    assert task['scope']['recheck_set'] == {'route': ['goal:1', *task['scope']['write_set']['route']]}


def test_frozen_slot_identity_survives_reordering_and_disallows_repeated_claims():
    plan, assignment = allocation(2)
    batches = {'first': {'route': 1}, 'second': {'route': 1}}
    assert shard_slots(plan, batches) == shard_slots(plan, dict(reversed(batches.items())))
    links = [{'template_id': 'route', 'evidence_row_id': f'row-{i}', 'evidence_id': f'proof-{i}'} for i in (2, 1)]
    proof = {'rows': links}
    choices = list(enumerate(links, 1))
    selected, errors = candidate_slots(assignment, choices, proof)
    assert selected == {1: 'goal:2', 2: 'goal:1'} and not errors
    assert candidate_slots(assignment, choices[::-1], proof)[0] == selected
    authority = [{'template_id': 'route', 'item_id': f'q{i}', 'quality_input': {'record': {
        **link, '_collection_admission': {'slot_id': selected[i]}}}} for i, link in choices]
    bound = bind_items(assignment, authority, {'measurement_feasibility': proof})
    assert bound['goal:1']['item_id'] == 'q2'
    authority[0]['quality_input']['record']['_collection_admission']['slot_id'] = 'goal:1'
    with pytest.raises(ValueError, match='Conflicting'):
        bind_items(assignment, authority, {'measurement_feasibility': proof})


def test_history_without_reservations_uses_exact_certified_choices_or_requests_identity():
    plan, assignment = allocation(4)
    links = [{'template_id': 'route', 'evidence_row_id': f'row-{i}', 'evidence_id': f'proof-{i}'}
             for i in (4, 1, 3, 2)]
    state = {'steps': {'collect': {'state': 'completed', 'result': {'measurement_feasibility': {'rows': links}}}}}
    for number in (3, 4):
        task = {'step': 'questions', 'target_step': 'questions', 'operation': 'repair_questions',
                'scope': {'evidence_rows': [f'row-{number}'], 'missing': {'route': 1}}}
        scope_measurements(plan, state, [task], lambda *_: {})
        assert task['scope']['allocation'] == assignment
        assert task['scope']['write_set'] == {'route': [f'goal:{number}']}
    links.append({'template_id': 'route', 'evidence_row_id': 'spare', 'evidence_id': 'spare-proof'})
    ambiguous = {'step': 'questions', 'target_step': 'questions', 'operation': 'repair_questions',
                 'scope': {'evidence_rows': ['row-3'], 'missing': {'route': 1}}}
    scope_measurements(plan, state, [ambiguous], lambda *_: {})
    assert 'write_set' not in ambiguous['scope']


def test_unfinished_local_submission_preserves_admitted_rows_and_rejects_extra_writes(tmp_path):
    plan, _ = allocation(4)
    original = [{'template_id': 'route', 'evidence_row_id': f'e{i}', 'question_spec': {'stem': f'Question {i}'}}
                for i in (4, 2, 1)]
    source = tmp_path / 'partial.jsonl'
    jsonl(source, original)
    links = {f'goal:{i}': {'template_id': 'route', 'record': number, 'evidence_row_id': f'e{i}', 'admitted': True}
             for number, i in enumerate((4, 2, 1), 1)}
    result = {'state': 'needs_input', 'accepted_collection': 'verified', 'shortfall': {'route': 1},
              'slot_reservations': links, 'items': 3, 'submitted_evidence': str(source),
              'evidence': str(source), 'evidence_version': file_version(source)}
    state = {'steps': {'questions': {'state': 'needs_input', 'result': result}}}
    path = tmp_path / 'patch.jsonl'

    def merge(patch):
        jsonl(path, [patch])
        update = {'question_evidence_by_step': {'questions': str(path)}}
        merged = step_evidence_bindings(plan, state, update, {}, tmp_path, None)
        return rows(merged['question_evidence_by_step']['questions'])

    added = {'slot_id': 'goal:3', 'template_id': 'route', 'evidence_row_id': 'e3'}
    full = merge(added)
    assert [row['slot_id'] for row in full] == ['goal:1', 'goal:2', 'goal:3', 'goal:4']
    assert [row['evidence_row_id'] for row in full] == ['e1', 'e2', 'e3', 'e4']
    assert rows(source) == original
    with pytest.raises(ValueError, match='outside'):
        merge({**added, 'slot_id': 'goal:2'})
    jsonl(source, [*original, added])
    with pytest.raises(ValueError, match='dependency changed'):
        merge(added)


def test_runner_derives_difficulty_and_records_slot_only_after_real_admission():
    from tests.test_collection_stage_separation import CollectionStageSeparationTests

    fixture = CollectionStageSeparationTests()
    fixture.setUp()
    try:
        service = fixture.fixture
        tid = service.record['template_id']
        source = service.workspace / 'proposal.jsonl'
        service.environment['_measurement_slots'] = {'questions': {tid: ['objective:5']}}
        service.environment['inputs']['seed'] = 23
        collection = service.collect([fixture.observation()])
        proposal = {**service.record, 'slot_id': 'objective:5', '_measurement_proof': {'forged': True},
                    'question_spec': {**service.record['question_spec'], 'difficulty': {}}}
        jsonl(source, [proposal])
        result, produce, _ = fixture.execute_questions(collection, source)
        assert result['state'] == 'completed', result.get('issues')
        verified = produce.call_args.args[0]['_validated_collection']
        assert verified['slot_reservations']['objective:5']['admitted'] is True
        frozen, = rows(verified['evidence'])
        assert frozen['question_spec']['difficulty'] == {'seed': 23, 'slot': 0}
        assert frozen['_collection_admission']['slot_id'] == 'objective:5'
        assert frozen.get('_measurement_proof') != {'forged': True}
        proposal['question_spec']['difficulty'] = {'seed': 33}
        jsonl(source, [proposal])
        rejected, produce, _ = fixture.execute_questions(collection, source)
        assert rejected['state'] == 'needs_input'
        assert not rejected['slot_reservations']['objective:5']['admitted']
        produce.assert_not_called()
    finally:
        fixture.doCleanups()


def test_handle_binds_writes_to_one_of_two_pending_operations(tmp_path):
    plan, assigned = allocation(2)
    source = tmp_path / 'pending.jsonl'
    path = tmp_path / 'edit.jsonl'
    jsonl(source, [{'evidence_row_id': 'a'}, {'evidence_row_id': 'b'}])
    links = {slot: {'template_id': 'route', 'record': n, 'admitted': False, 'evidence_row_id': row}
             for n, (slot, row) in enumerate(zip(assigned['route'], ('a', 'b')), 1)}
    result = {'state': 'needs_input', 'accepted_collection': 'verified', 'shortfall': {'route': 2},
              'slot_reservations': links, 'items': 0, 'submitted_evidence': str(source),
              'evidence': str(source), 'evidence_version': file_version(source)}
    tasks = [{'target_step': 'questions', 'task_id': handle, 'operation': operation,
              'scope': {'write_set': {'route': [slot]}, 'allocation': assigned}}
             for slot, handle, operation in [('goal:1', 'first', 'repair_questions'),
                                             ('goal:2', 'second', 'resolve_question_evidence')]]
    state = {'steps': {'questions': {'state': 'needs_input', 'result': result}},
             'decision': {'recovery_work': {'tasks': tasks}}}
    jsonl(path, [{'evidence_row_id': 'b'}])
    with pytest.raises(ValueError, match='outside'):
        stage_partial_rows(plan, state, 'questions', None, tmp_path, path, recovery={'task_id': 'first'})
    revised = stage_partial_rows(plan, state, 'questions', None, tmp_path, path, recovery={'task_id': 'second'})
    assert rows(revised) == [{'template_id': 'route', 'slot_id': 'goal:2', 'evidence_row_id': 'b'}]


def test_frozen_repair_rechecks_group_but_can_only_modify_the_detected_item(revision):
    original, state, docs, submit = revision
    scope = {'items': ['3'], 'allocation': {'custom': ['goal:1', 'goal:2'], 'other': ['goal:3', 'goal:4']},
             'write_set': {'custom': ['goal:1']}, 'recheck_set': {'custom': ['goal:1', 'goal:2']}}
    task = {'target_step': 'q', 'operation': 'revise_question_evidence', 'scope': scope}
    state['decision'] = {'recovery_work': {'tasks': [task]}}
    with pytest.raises(ValueError, match='write set'):
        submit([{**original[1], 'parameters': {'value': 42}}])
    assert state['steps']['q']['state'] == 'completed'
    assert not docs.load('replays/1/q.json')
    submit([{**original[0], 'parameters': {'value': 42}}], 'valid.jsonl')
    history, = state['targeted_replays']
    assert history['write_set'] == ['3']
    assert history['recheck_set'] == ['2', '3']
    assert history['retained_items'] == ['0', '1']


def test_source_replacement_targets_frozen_names_and_restages_other_authored_questions(tmp_path):
    from pipelines.benchmark.execution.s4_revisions import unaffected_questions
    from pipelines.benchmark.execution.targeted_replay import _replace_scoped_sources

    template = all_templates()[0]
    receipt, authored = source_receipt(tmp_path, [template] * 3)
    frozen = rows(receipt['evidence'])
    edit = tmp_path / 'edited.jsonl'
    target = {'template_id': template['id'], 'provenance': {'task_id': 'new', 'revision': 0},
              'media': ['new.png']}
    scope = {'evidence_rows': ['row-2']}
    jsonl(edit, [{**target, 'replaces_evidence_row_id': 'row-1'}])
    with pytest.raises(ValueError, match='outside'):
        _replace_scoped_sources(tmp_path, edit, receipt, scope)
    jsonl(edit, [{**target, 'replaces_evidence_row_id': 'row-2'}])
    revised, changed = _replace_scoped_sources(tmp_path, edit, receipt, scope)
    updated = rows(revised)
    assert [row['provenance']['task_id'] for row in updated] == ['scene-1', 'new', 'scene-3']
    assert [row['row_id'] for row in updated] == ['row-1', 'row-2', 'row-3']
    assert not any('_observation_admission' in row for row in updated)
    assert rows(receipt['evidence']) == frozen
    source = tmp_path / 'authored.jsonl'
    jsonl(source, authored)
    links = {f'goal:{n}': {'record': n, 'admitted': True, 'evidence_row_id': f'row-{n}', 'evidence_id': f'proof-{n}'}
             for n in (1, 2, 3)}
    result = {'evidence': str(source), 'submitted_evidence': str(source), 'evidence_version': file_version(source),
              'slot_reservations': links}
    state = {'steps': {'q': {'result': result}}}
    staged = unaffected_questions(state, 'q', None, tmp_path, changed)
    assert [row['slot_id'] for row in rows(staged)] == ['goal:1', 'goal:3']
    assert rows(source) == authored
