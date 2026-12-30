"""S3 proofs and their next actionable S4 obligations."""
from copy import deepcopy
import json

import pytest

from capabilities.dataset_authoring.assessment_input_contracts import project_references
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, PublicInputGap, evidence_finding
from capabilities.task_catalog.benchmark import all_templates, catalog_definitions
from capabilities.task_catalog.template_admission import planned_template_scope
from pipelines.benchmark.execution.measurement_feasibility import (
    evidence_id, measurement_feasibility, measurement_requirements,
)
from pipelines.benchmark.execution.recovery_tasks import readiness_tasks, step_tasks
from pipelines.benchmark.execution.source_collection import _bind_observation_row, _require_certified_public_views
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
        assert 'verify_oracle' in pending['pending']
        assert pending['missing_parameters'] == contract['parameters']
        assert pending['missing_roles'] == contract.get('public_inputs', {}).get('required_roles', [])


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
