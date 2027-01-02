"""S3 proofs and their next actionable S4 obligations."""
from copy import deepcopy
from functools import partial
import json

import pytest

from capabilities.dataset_authoring.assessment_input_contracts import project_references
from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, PublicInputGap, evidence_finding
from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.benchmark.execution.measurement_feasibility import (
    completed_obligations, evidence_id, measurement_feasibility, measurement_requirements, requires_source_change,
)
from pipelines.benchmark.execution.production_stages import _pilot_rows, validate_question_collection
from pipelines.benchmark.execution.recovery_tasks import readiness_tasks, step_tasks
from pipelines.benchmark.execution.source_collection import (
    _bind_observation_row, _preflight_declared_query, _require_certified_public_views,
)
from storage.artifacts import rows
from tests import test_retained_collection as retained
from tests.test_template_proposal_v3 import proposal


def test_every_registered_measurement_has_a_probe_and_unknown_truth_stays_pending():
    templates = all_templates()
    assert len(templates) >= 587
    for template in templates:
        contract = measurement_requirements(template, {})
        assert contract['oracle'], template['id']
        assert contract['minimum_views'] >= 1
        pending = measurement_feasibility({'template_id': template['id']}, contract, replayed=False)
        assert pending['status'] == 'pending'
        assert pending['next'] == 'author_on_source'
        assert 'verify_oracle' in pending['pending']
        assert pending['missing_parameters'] == contract['parameters']
        assert pending['missing_roles'] == contract.get('public_inputs', {}).get('required_roles', [])


def test_source_deficits_require_a_failed_domain_check_and_not_a_single_bad_query():
    assert not requires_source_change({'kind': 'public_view_binding', 'index': 8, 'available': 2})
    assert not requires_source_change({'kind': 'native_entity_geometry', 'entity_id': 'wrong'})
    assert not requires_source_change({'kind': 'shared_visible_landmark', 'target_candidates': 1})
    assert requires_source_change({'kind': 'shared_visible_landmark', 'checked_views': 3})
    assert requires_source_change({'kind': 'native_entity_geometry', 'required': 2, 'available': 1})
    assert requires_source_change({'kind': 'native_scene_geometry'})


def test_pending_obligations_close_only_for_an_exactly_bound_item():
    link = {'template_id': 'custom', 'evidence_row_id': 'bound', 'evidence_id': 'source-a'}
    proof = {'measurement_feasibility': {'rows': [
        {**link, 'status': 'pending', 'pending': ['bind_parameters', 'verify_oracle']},
        {**link, 'status': 'pending', 'pending': ['verify_oracle'], 'evidence_row_id': 'spare'},
    ]}}
    slots = {'g:1': {**link, 'item_id': 'final'},
             'g:2': {**link, 'item_id': 'revised', 'evidence_id': 'source-b'}}
    assert completed_obligations(slots, proof, 'collect') == {
        'g:1': {**link, 'observation_step': 'collect', 'item_id': 'final',
                'actions': ['bind_parameters', 'verify_oracle']}}


def test_custom_baseline_uses_its_program_even_if_anchor_has_no_public_input_policy(tmp_path):
    design = proposal({'task_id': 'C19', 'base_template_id': 'C19-T01'})
    with planned_template_scope([{'design': design, 'candidate_key': 'custom'}], catalog_definitions()) as scope:
        template, = scope.values()
        contract = measurement_requirements(template, {})
        assert contract['minimum_views'] == 2
        assert contract['public_inputs']['required_roles'] == ['rgb']
        record = {'template_id': template['id'], 'media': ['view_0.png', 'view_0.png'],
                  'parameters': {'start': 0, 'end': 1, 'limit': 2}}
        with pytest.raises(EvidenceDependencyError) as failure:
            _require_certified_public_views(record, template, tmp_path)
        assert failure.value.dependency == {'kind': 'public_view_binding', 'required': 2, 'available': 1}
        record['media'][1] = 'view1.png'
        _require_certified_public_views(record, template, tmp_path)
        assert measurement_feasibility(record, contract, replayed=True)['status'] == 'ready'
        with pytest.raises(ValueError, match='declared stock parameters'):
            prepare_parameters(template, {'question_spec': {}, 'parameter_bindings': record['parameters']})


def test_stock_parameter_map_is_normalized_once_and_only_the_real_oracle_can_certify_it(tmp_path):
    template = next(item for item in all_templates() if item['id'] == 'C10-T03')
    params = {'scene': {'obstacles_m': []}, 'base': [0, 0, 0], 'target': [1, 0, 0], 'reach': 1.2}
    draft = {'provenance': {}, 'parameter_bindings': params, 'question_spec': {}}
    for duplicate in ({}, {'parameter_bindings': deepcopy(params)}):
        row = {**draft, 'question_spec': duplicate}
        changes = prepare_parameters(template, row, authored_options=True)
        assert 'parameter_bindings' in changes and 'parameter_bindings' not in row
        assert row['parameters'] == row['question_spec']['parameter_bindings'] == params
        assert prepare_parameters(template, row, authored_options=True) == []
    for field in ('question_spec', 'parameters'):
        conflict = dict(params, reach=2)
        row = {**draft, field: {'parameter_bindings': conflict} if field == 'question_spec' else conflict}
        with pytest.raises(ValueError, match='Conflicting'):
            prepare_parameters(template, row, authored_options=True)
    with pytest.raises(ValueError, match='declared stock parameters'):
        prepare_parameters(template, {**draft, 'parameter_bindings': dict(params, private=1)})

    evidence = tmp_path / 'capture' / 'evidence.json'
    evidence.parent.mkdir()
    evidence.write_text('{}')
    receipt = {'source_directory': str(tmp_path), 'artifacts': [str(evidence)]}
    for scene, valid in [('room', False), (params['scene'], True)]:
        parameters = dict(params, scene=scene)
        row = {**draft, 'question_spec': {}, 'parameter_bindings': parameters}
        if valid:
            prepare_parameters(template, row, authored_options=True)
        else:
            with pytest.raises(ValueError, match='parameters.scene.*obstacles_m'):
                prepare_parameters(template, row, authored_options=True)
            # The physical observation remains reusable when the author
            # submits a malformed query with a tentative S3 ledger entry.
            row = {'provenance': {}, 'parameters': parameters}
        admission = {}
        _preflight_declared_query(row, template, tmp_path, receipt, admission=admission)
        assert admission.get('oracle_replayed', False) is valid
        if not valid:
            assert 'scene.obstacles_m' in admission['query_revision']['next']


def test_invalid_source_identity_reaches_per_row_validation():
    candidates = [(i, {'template_id': 't', 'provenance': source})
                  for i, source in enumerate(['file', {'task_id': ['a']}, {'revision': {}}])]
    assert list(_pilot_rows(candidates, [], {})) == candidates


def test_structural_pilot_failure_is_scoped_to_the_parameter_shape_and_source_protocol():
    row = {'template_id': 'C10-T03', 'parameters': {'scene': 'room'}, 'provenance': {}}
    candidates = [row] * 4 + [
        {**row, 'parameters': {'scene': {'obstacles_m': []}}},
        {**row, 'provenance': {'native_episode_id': 'episode'}},
        {**row, 'provenance': {'retained_frames': [{'job_id': 'capture'}]}},
    ]
    issues, pilots, executed = [], {}, []
    for index, candidate in _pilot_rows(enumerate(candidates, 1), issues, pilots):
        executed.append(index)
        if index <= 3:
            issues.append({'check': 'template_parameters', 'field': 'parameters.scene', 'issue': 'Missing boxes'})
    assert executed == [1, 2, 3, 5, 6, 7]
    assert pilots['C10-T03']['authored'] == {
        'tested': 6, 'passed': 3, 'deferred': 1, 'route_count': 4, 'blocked_routes': 1,
    }
    assert issues[-1]['pilot_record'] == 1 and issues[-1]['field'] == 'parameters.scene'


def test_dependency_failure_cannot_shut_down_later_trials_on_the_same_route():
    candidates = enumerate([{'template_id': 'custom'}] * 4, 1)
    issues, pilots, executed = [], {}, []
    for index, row in _pilot_rows(candidates, issues, pilots):
        executed.append(index)
        if index <= 3:
            finding = {'check': 'derived_annotation', 'issue': 'missing source'}
            if index == 1:
                finding['dependency'] = {'kind': 'native_scene_geometry'}
            issues.append(finding)
    assert executed == [1, 2, 3, 4]


def test_s4_validates_a_new_value_after_identical_failures_in_the_same_layout():
    template = next(item for item in all_templates() if item['id'] == 'C10-T03')
    params = {'scene': {'obstacles_m': []}, 'base': [0, 0, 0], 'target': [1, 0, 0]}
    rows = [{'template_id': template['id'], 'parameters': dict(params, reach=value)}
            for value in (0, 0, 0, 0, 1)]
    issues, pilots, executed = [], {}, []
    for index, row in _pilot_rows(enumerate(rows, 1), issues, pilots):
        executed.append(index)
        if not row['parameters']['reach']:
            issues.append({'check': 'template_parameters', 'field': 'parameters.reach', 'issue': 'invalid reach'})
    assert executed == [1, 2, 3, 5]
    pilot = pilots[template['id']]['authored']
    assert pilot['passed'] == 1 and not pilot.get('blocked')


def test_s4_preflight_records_alias_normalization_with_the_verified_observation():
    fixture = retained.RetainedCollectionTests()
    fixture.setUp()
    try:
        question = deepcopy(fixture.record)
        question['parameter_bindings'] = question.pop('parameters')
        question['question_spec'].pop('parameter_bindings')
        fixture.environment['_collected_question_source_rows'] = [(1, question)]
        receipt = fixture.collect([question], validate=partial(validate_question_collection, preflight=True))
        assert receipt['state'] == 'completed'
        assert receipt['validation_pilots'][question['template_id']]['authored']['passed'] == 1
        change, = receipt['parameter_repairs']
        assert {'parameter_bindings', 'question_spec.parameter_bindings'} <= set(change['fields'])
        assert 'parameters' not in question
    finally:
        fixture.doCleanups()


def test_certified_observation_hands_pending_parameters_to_s4_without_demanding_a_question():
    fixture = retained.RetainedCollectionTests()
    fixture.setUp()
    try:
        observation = deepcopy(fixture.record)
        for field in ('question_spec', 'parameters', 'provided_information', 'oracle_version',
                      'reference_frame', 'answer_selector', 'admission_selector'):
            observation.pop(field, None)
        observation['provenance'].pop('path')
        collection = fixture.collect([observation])
        assert collection['state'] == 'completed', collection.get('issues')
        summary = collection['measurement_feasibility']
        assert (summary['ready'], summary['pending'], summary['rejected']) == (0, 1, 0)
        row, = summary['rows']
        frozen, = rows(collection['evidence'])
        assert row['evidence_id'] == frozen['_observation_admission']['evidence_id']
        assert row['evidence_row_id'] == frozen['row_id']
        bound = _bind_observation_row({}, frozen, fixture.root)
        assert bound['evidence_id'] == row['evidence_id']
        assert bound['evidence_row_id'] == row['evidence_row_id']
        with pytest.raises(ValueError, match='evidence_id conflicts'):
            _bind_observation_row({'evidence_id': 'obsolete'}, frozen, fixture.root)
        plan = {'steps': [{'id': 'collect', 'uses': 'collection.validate'},
                          {'id': 'write', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}]}
        state = {'steps': {'collect': {'state': 'completed', 'result': collection},
                           'write': {'result': {'state': 'needs_input', 'authoring_required': True,
                                               'shortfall': {row['template_id']: 1}}}}}
        task, = readiness_tasks(plan, state)
        assert task['completion']['binding'] == 'question_evidence_by_step'
        assert task['completion']['measurement_work']['examples'] == [row]
        assert 'bind_parameters' in task['completion']['measurement_work']['actions']
        supplied = fixture.collect([{**observation, 'parameter_bindings': fixture.record['parameters']}])
        probe, = supplied['measurement_feasibility']['rows']
        assert not probe['missing_parameters']
        assert 'bind_parameters' not in probe['pending']
        assert 'parameters' not in rows(supplied['evidence'])[0]
        fixture.copy.write_bytes(b'invalid pixels')
        rejected = fixture.collect([observation])['measurement_feasibility']
        assert rejected['rejected'] == 1
        assert not rejected['rows']
    finally:
        fixture.doCleanups()


def test_public_attachment_repair_does_not_require_another_capture():
    packet = {'template_id': 'C27-T03', 'media': ['view_0.png', 'view_1.png']}
    references = [{'source': 'media', 'index': index, 'representation': 'image', 'label': f'View {index}'}
                  for index in range(2)]
    with pytest.raises(PublicInputGap) as gap:
        project_references(packet, references)
    finding = {'check': 'public_observation', 'template_id': packet['template_id'],
               'evidence_row_id': 'target', 'issue': str(gap.value), **evidence_finding(gap.value)}
    assert finding['missing_roles'] == ['marker_image']
    task, = step_tasks({'uses': 'templates.produce', 'id': 'write'},
                       {'state': 'needs_input', 'accepted_collection': 'frozen', 'issues': [finding]})
    assert task['operation'] == 'repair_questions'
    assert task['scope']['evidence_rows'] == ['target']
    assert task['completion']['measurement_work']['examples'][0]['missing_roles'] == ['marker_image']
    assert 'source_replacement' not in task


def test_evidence_identity_is_invariant_to_the_storage_root_and_template_but_tracks_views(tmp_path):
    def identity(root, template, view, revision=0):
        source = tmp_path / root
        key = json.dumps([template, 'scene', revision, [str(source / 'capture' / view)], None, ['marker.png']])
        receipt = {'source_directory': str(source), 'task_id': 'scene', 'revision': revision}
        return evidence_id(key, receipt, {'media': [str(source / 'capture' / view)]})

    original = identity('old', 'first', 'view_0.png')
    assert original == identity('new', 'second', 'view_0.png')
    assert original != identity('old', 'first', 'view_1.png')
    assert original != identity('old', 'first', 'view_0.png', 1)
