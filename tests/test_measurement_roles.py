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


@pytest.mark.parametrize(('program', 'parameters', 'wrong', 'expected'), [
    ('C24-T01', {'A': 'desk', 'B': 'seat'}, 'Compare only the heights.', 'largest absolute'),
    ('C24-T01', {'A': 'desk', 'B': 'seat'}, 'Return +Y or -Y.', 'largest absolute'),
    ('C32-T01', {'A': 'desk', 'B': 'seat'}, 'Which is higher or lower?', 'largest absolute'),
    ('C10-T03', {'reach': 1}, 'Contact at the endpoint is allowed.', 'either endpoint'),
    ('C10-T03', {'reach': 1}, 'Ignore contact with the target.', 'either endpoint'),
    ('C63-T03', {'viewpoints': {'vp1': 0}}, 'The object must be clearly visible.', 'one pixel'),
    ('C68-T01', {'region': []}, 'Boundary positions are excluded.', 'vertices'),
])
def test_public_predicates_are_bound_by_executable_contract_and_survive_repairs(
        program, parameters, wrong, expected):
    from capabilities.dataset_authoring.production import repaired_question_spec

    template = {'id': 'wording-revision', 'base_template_id': program}
    spec = {'stem': 'Use this observation.', 'context': [], 'conditions': ['Keep the same frame.']}
    bind_frozen_public_query(template, parameters, spec)
    bind_frozen_public_query(template, parameters, spec)
    assert sum(expected in line for line in spec['conditions']) == 1
    revised = repaired_question_spec(spec, {'conditions': [wrong]})
    with pytest.raises(ValueError, match=expected):
        bind_frozen_public_query(template, parameters, revised)


def test_closed_region_uses_one_visible_roster_for_public_projection_and_truth(catalog, accepted, tmp_path):
    from capabilities.dataset_authoring.camera_publication import publish_certified_rgbd
    from capabilities.dataset_authoring.collection_recovery import prepare_parameters
    from capabilities.dataset_authoring.fixed_geometry import includes_pixel, region_members
    from capabilities.dataset_authoring.measurement_publication import REGION_TABLE
    from capabilities.dataset_authoring.production import repaired_question_spec

    capture = tmp_path / 'capture'
    image = capture / 'view_0.png'
    camera = {'K': [[2, 0, 10.5], [0, 2, 10.5], [0, 0, 1]], 'pixel_center_offset_px': [.5, .5],
              'matrix_layout': 'usd_row_vectors',
              'T_world_camera_usd': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]}
    entities = {key: {'id': key, 'current_center': [x, 0, -2]}
                for key, x in [('shelf_tall', 0), ('water', 1), ('other', .5), ('hidden', 1)]}
    (capture / 'evidence.json').write_text(json.dumps({'entities': entities}))
    (capture / 'view_0.json').write_text(json.dumps({
        'frame_id': 'view_0', 'image': image.name, 'camera': camera,
        'objects': [{'object_id': key, 'mask': {'area_px': int(key != 'hidden')}} for key in entities]}))
    template = catalog['C68-T01']
    params = {'image': 'Figure 1', 'region': [[10, 9], [11, 9], [11, 11], [10, 11]]}
    record = {'media': [str(image)], 'parameters': params, 'question_spec': {
        'stem': 'Select the objects.', 'conditions': ['Use the first image.'], 'context': [],
        'options': [{'id': 'shelf_tall', 'value': 'tall shelf'}, 'water bottle (entity ID: water)']}}
    prepare_parameters(template, record, authored_options=True)
    publish_certified_rgbd(record, template, tmp_path, accepted, tmp_path / 'public', {})
    spec = record['question_spec']
    frozen = record['parameters']
    bound = Capture(record, tmp_path, accepted)
    assert region_members(bound, params) == {'ids': ['other', 'shelf_tall', 'water']}
    expected = region_members(bound, frozen)
    assert expected == {'ids': ['shelf_tall', 'water']}
    table = next(line for line in spec['context'] if line.startswith(REGION_TABLE))
    public = json.loads(table.removeprefix(REGION_TABLE))
    assert sorted(key for key, center in public['centers'].items()
                  if includes_pixel(public['polygon'], center)) == expected['ids']
    assert table in repaired_question_spec(spec, {'context': []})['context']
    with pytest.raises(ParameterError, match='Unavailable'):
        region_members(bound, {**frozen, 'candidates': ['hidden']})
    with pytest.raises(ValueError, match='absent'):
        validate_choice(template, {'ids': ['other']}, spec, parameters=frozen)


def test_public_id_set_check_also_applies_to_independent_custom_programs():
    custom = {'id': 'custom', 'operator_program': {'steps': []}, 'output_kind': 'id_set'}
    spec = {'options': ['A: chest', 'B: shelf']}
    validate_choice(custom, {'ids': ['A']}, spec)
    with pytest.raises(ValueError, match='absent'):
        validate_choice(custom, {'ids': ['chest']}, spec)
    with pytest.raises(ValueError, match='exactly once'):
        validate_choice(custom, {'ids': ['A']}, {'options': ['A: chest', 'A: shelf']})
    program = {'steps': [{'id': 'seen', 'op': 'visible_entity_ids'}], 'result': {'ids': 'seen'}}
    direct = {**custom, 'operator_program': program, 'composition_anchor': 'C10-T03'}
    spec['conditions'] = ['Use the first view.']
    bind_frozen_public_query(direct, {}, spec)
    assert 'one pixel' in spec['conditions'][-1]
    with pytest.raises(ValueError, match='one pixel'):
        bind_frozen_public_query(direct, {}, {'conditions': ['Only clearly identifiable objects count.']})
