"""Role and answer binding across collection, authoring and frozen replay."""

from copy import deepcopy
import json

import pytest

from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError, ParameterError
from capabilities.dataset_authoring.fixed_native import Capture, world_direction
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.source_binding import derive_source_answer, prepare_certified_answer
from capabilities.task_catalog.benchmark import all_templates
from pipelines.benchmark.execution.measurement_feasibility import measurement_requirements
from pipelines.benchmark.execution.source_collection import _preflight_declared_query


@pytest.fixture(scope='module')
def catalog():
    return {entry['id']: entry for entry in all_templates()}


@pytest.fixture
def accepted(tmp_path):
    capture = tmp_path / 'capture'
    capture.mkdir()
    entities = {key: {'id': key, 'current_center': [x, 0, 0]}
                for key, x in [('chair', 5), ('lamp', 3), ('table', 7), ('post', 9)]}
    (capture / 'evidence.json').write_text(json.dumps({'entities': entities}))
    (capture / 'view_0.png').touch()
    camera = {'matrix_layout': 'usd_row_vectors', 'T_world_camera_usd': [
        [1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 1]]}
    (capture / 'view_0.json').write_text(json.dumps({
        'frame_id': 'view_0', 'image': 'view_0.png', 'camera': camera}))
    return {'source_directory': str(tmp_path.resolve()), 'artifacts': [str(f.resolve()) for f in capture.iterdir()]}


def test_calibrated_anchor_does_not_consume_a_ranked_candidate(catalog, accepted, tmp_path):
    template = catalog['C04-T02']
    params = {'objects': ['chair', 'table', 'lamp'], 'anchor': {'camera_view': 0}}
    marker_labels = {'chair': 'J', 'table': 'L', 'lamp': 'K'}
    spec = {'stem': 'Rank the objects from the camera.', 'marker_labels': marker_labels,
            'options': ['J: chair', 'K: lamp', 'L: table']}
    record = {'media': ['capture/view_0.png'], 'parameters': params, 'provenance': {}, 'question_spec': spec}
    assert prepare_certified_answer(record, template, tmp_path, accepted)
    answer, files = derive_source_answer(template, record, tmp_path, accepted)
    assert answer == {'sequence': ['K', 'J', 'L']}
    assert {f.name for f in files} == {'evidence.json', 'view_0.json', 'view_0.png'}
    validate_choice(template, answer, spec, parameters=params)
    with pytest.raises(ValueError, match='exactly once'):
        validate_choice(template, {'sequence': ['J', 'L']}, spec, parameters=params)
    with pytest.raises(ParameterError, match='camera_view'):
        bind_frozen_public_query(template, {**params, 'anchor': 'post'}, spec)
    with pytest.raises(ParameterError, match='camera_view'):
        bind_frozen_public_query(template, {**params, 'anchor': '[1,0,0]'}, spec)


def test_swapping_directed_roles_reverses_truth_and_public_relation(catalog, accepted, tmp_path):
    template = catalog['C24-T01']
    capture = Capture({}, tmp_path, accepted)
    params = {'frame': 'world XYZ', 'A': 'lamp', 'B': 'chair'}
    opposite = {**params, 'A': 'chair', 'B': 'lamp'}
    spec = {'stem': 'Which way is the chair relative to the lamp?'}
    assert world_direction(capture, params) == {'label': '-X'}
    assert world_direction(capture, opposite) == {'label': '+X'}
    bind_frozen_public_query(template, opposite, spec)
    with pytest.raises(ValueError, match='reverses'):
        bind_frozen_public_query(template, params, spec)
    with pytest.raises(ValueError, match='reverses'):
        bind_frozen_public_query(template, params, {'stem': 'Point from K to J.',
                                                   'marker_labels': {'lamp': 'K', 'chair': 'J'}})


@pytest.mark.parametrize(('program', 'fields', 'key'), [
    ('C47-T02', {'object': 'ordinary table'}, 'object'),
    ('C54-T01', {'target': 'table'}, 'target'),
    ('C25-T03', {'position': {'center_m': [1, 2, 3]}}, 'position'),
])
def test_partial_queries_validate_supplied_roles_without_requiring_a_future_question(
        program, fields, key, catalog, tmp_path):
    record = {'parameters': fields, 'provenance': {}}
    original = deepcopy(record)
    with pytest.raises(ParameterError, match='parameters.' + key):
        _preflight_declared_query(record, catalog[program], tmp_path, {})
    assert record == original


def test_solid_box_program_checks_physical_domain_before_authoring(catalog, accepted, tmp_path):
    for tid in ('C69-T01', 'C69-T02', 'C69-T03', 'C63-T01', 'C63-T02'):
        with pytest.raises(EvidenceDependencyError, match='solid box'):
            _preflight_declared_query({'provenance': {}}, catalog[tid], tmp_path, accepted)


def test_all_templates_publish_roles_and_draft_modes_without_assuming_parent_semantics(catalog):
    assert len(catalog) >= 587
    for template in catalog.values():
        policy = measurement_requirements(template, {})
        assert policy['measurement_roles']['inputs'] == policy['parameters']
        assert 'authored' in policy['authoring_modes']
    custom = {'id': 'custom', 'composition_anchor': 'C04-T02', 'operator_program': {'steps': []},
              'parameters': [{'name': 'target', 'type': 'number'}]}
    with pytest.raises(ParameterError, match='parameters.target'):
        bind_frozen_public_query(custom, {'target': 'lamp'}, {})
    bind_frozen_public_query(custom, {'target': 4}, {})
