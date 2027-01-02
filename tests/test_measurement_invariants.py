"""The declared parameters, native replay and published problem measure the same quantity."""
from copy import deepcopy

import pytest

from capabilities.dataset_authoring.collection_recovery import bind_frozen_public_query, prepare_parameters
from capabilities.dataset_authoring.evidence_dependency import ParameterError, PublicInputGap, evidence_finding
from capabilities.dataset_authoring.fixed_constraints import rotate_polygon
from capabilities.dataset_authoring.measurement_roles import validate_parameters
from capabilities.dataset_authoring.quality import validate_choice
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.stock_early_geometry import reach_public_context, straight_reach
from capabilities.dataset_authoring.visibility_publication import validate_visibility_claims
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.measurement_roles import measurement_roles
from pipelines.benchmark.execution.measurement_feasibility import measurement_requirements
from tests.test_fixed_template_programs import public_cases
from tests.test_stock_support_removal import SINGLE


@pytest.fixture(scope='module')
def catalog():
    return {entry['id']: entry for entry in all_templates()}


@pytest.mark.parametrize(('field', 'bad', 'path'), [
    ('scene', 'a room', 'scene'),
    ('scene', {'obstacles_m': [[[1, 2, 3], [4, True, 6]]]}, 'scene.obstacles_m[0][1][1]'),
    ('target', 'the lamp', 'target'),
    ('base', [1, 2, float('inf')], 'base[2]'),
    ('reach', False, 'reach'),
])
def test_reach_draft_render_and_solver_share_shape_diagnostics(field, bad, path, catalog):
    parameters = {**public_cases()['C10-T03'][0], field: bad}
    for call in (straight_reach, reach_public_context, lambda values: validate_parameters(catalog['C10-T03'], values)):
        with pytest.raises(ParameterError) as error:
            call(parameters)
        finding = evidence_finding(error.value)
        assert finding['field'] == 'parameters.' + path
        assert finding['expected'] and finding['actual_type'] and finding['local_revision']


@pytest.mark.parametrize(('field', 'bad'), [
    ('shape', {'object': 'chair', 'description': 'a curved edge'}),
    ('shape', [[1, 2], [3, 4], [5, 6, 7]]),
    ('center', [0, False]),
    ('options', {'A': {'polygon': 'a desk'}}),
    ('angle', '90 degrees'),
])
def test_rotation_rejects_invalid_operands_before_unpacking(field, bad, catalog):
    parameters = {**public_cases()['C39-T01'][0], field: bad}
    for call in (rotate_polygon, lambda values: validate_parameters(catalog['C39-T01'], values)):
        with pytest.raises(ParameterError, match='parameters.' + field):
            call(parameters)


def test_registered_comparison_owns_joint_view_identity_and_answer_contract(catalog):
    for identifier in ('C28-T01', 'C28-T02'):
        contract = measurement_requirements(catalog[identifier], {})
        roles = contract['measurement_roles']
        assert contract['minimum_views'] == 2
        assert roles['shared_view_target'] == 'object'
        assert roles['solid_box_roles'] == ['object'] and roles['solid_boxes'] == 1
        assert set(roles['types']) == set(contract['parameters'])
        assert roles['answer_contract']['output_schema'] == catalog[identifier]['output_schema']
    assert measurement_roles(catalog['C20-T03'])['minimum_views'] == 3
    template = {'id': 'custom', 'composition_anchor': 'C20-T03',
                'operator_program': {'steps': [{'id': 'length', 'op': 'view_camera_baseline_m',
                                               'args': [{'role': 'before'}, {'role': 'after'}]}]},
                'parameters': [{'name': name, 'type': 'integer'} for name in ('first', 'last')],
                'evidence_roles': {'before': {'kind': 'view', 'parameter': 'first'},
                                   'after': {'kind': 'view', 'parameter': 'last'}}}
    assert measurement_roles(template)['minimum_views'] == 2
    validate_parameters(template, {'first': 1, 'last': 0})
    with pytest.raises(ParameterError, match='parameters.last'):
        validate_parameters(template, {'first': 1, 'last': 1})


def _comparison():
    return {'stem': 'Which view shows more of the referenced target?',
            'media_labels': ['View A', 'View B'], 'conditions': ['Use the same target in both images.'],
            'context': [], 'response': 'Return A, B, or same.', 'options': ['A', 'B', 'same']}


@pytest.mark.parametrize(('declared', 'answer'), [
    ('The visible ratios are 0.0418 and 0.8099.', 'B'),
    ('Image 1: 0.0389. Image 2: 1.0000.', 'same'),
    ('The projected area is 13559432 pixels.', 'B'),
    ('Visibility is 4.18% versus 80.99%.', 'B'),
    ('Treat the same label as within 0.5.', 'same'),
    ('Use the full image area for comparison.', 'same'),
    ('A is image 2 and B is image 1.', 'same'),
])
def test_private_measurements_rejected_even_when_answer_agrees(declared, answer, catalog):
    template = catalog['C28-T01']
    params = {'object': 'table', 'viewA': 0, 'viewB': 1, 'epsilon': .05}
    spec = _comparison()
    bind_frozen_public_query(template, params, spec)
    validate_choice(template, {'label': answer}, spec, parameters=params)
    spec['context'] = [declared]
    with pytest.raises(ValueError, match=r'question_spec.context\[0\]'):
        bind_frozen_public_query(template, params, spec)
    with pytest.raises(ValueError):
        validate_choice(template, {'label': answer}, spec, parameters=params)


def test_public_order_threshold_and_selected_inputs_are_verified_on_repairs(catalog):
    params = {'object': 'table', 'viewA': 0, 'viewB': 1, 'epsilon': .05}
    template = catalog['C28-T01']
    spec = _comparison()
    spec['context'] = ['Compare image 1 and image 2 with tolerance 0.05.']
    spec['observation_inputs'] = [{'source': 'media', 'index': index, 'role': 'rgb'} for index in (1, 0)]
    bind_frozen_public_query(template, params, spec)
    assert 'A is image 2 and B is image 1' in spec['conditions'][-1]
    validate_visibility_claims(params, spec, final=True)
    with pytest.raises(ValueError):
        validate_visibility_claims(params, spec, provided=['A = 0.179; B = 0.521'])
    spec['observation_inputs'].reverse()
    with pytest.raises(ValueError, match='image order'):
        validate_visibility_claims(params, spec, final=True)
    spec['observation_inputs'].pop()
    with pytest.raises(PublicInputGap):
        validate_visibility_claims(params, spec)


def test_proposal_uses_worker_version_only_when_missing(monkeypatch, catalog):
    from capabilities.dataset_authoring import physx_episodes

    versions = iter(['installed'])
    monkeypatch.setattr(physx_episodes, 'runtime_version', lambda: next(versions))
    for explicit in (False, True):
        parameters = deepcopy(SINGLE)
        if not explicit:
            del parameters['physics']['version']
        row = {'parameters': parameters, 'question_spec': {}}
        prepare_parameters(catalog['C47-T02'], row, authored_options=True)
        expected = SINGLE['physics']['version'] if explicit else 'installed'
        assert row['parameters']['physics']['version'] == expected
        assert ('version' in parameters['physics']) is explicit


def test_literal_graph_notation_and_real_placeholders_are_distinct():
    spec = {**_comparison(), 'parameter_bindings': {}, 'context': ['Nodes use c{{col}}_{{row}}.']}
    assert validate_spec(spec, {}, 2)['context'] == ['Nodes use c{col}_{row}.']
    spec['context'] = ['Look up {start}.']
    with pytest.raises(ValueError, match=r'\{start\} in question_spec.context\[0\]'):
        validate_spec(spec, {}, 2)


def test_reach_repair_cannot_publish_stale_world_coordinates(catalog):
    params, answer = public_cases()['C10-T03']
    template = catalog['C10-T03']
    spec = {'conditions': ['Use the supplied geometry.'], 'context': []}
    bind_frozen_public_query(template, params, spec)
    validate_choice(template, answer, spec, parameters=params)
    with pytest.raises(ValueError, match='conflicts'):
        bind_frozen_public_query(template, {**params, 'target': [1, 1, 1]}, spec)
