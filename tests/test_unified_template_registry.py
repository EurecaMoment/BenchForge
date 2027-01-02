import pytest

from capabilities.task_catalog.catalog_source import catalog_definitions, document
from capabilities.task_catalog.registry import (
    contract_reference,
    profile_templates,
    resolve_template,
    generation_profiles,
    template_contracts,
)
from capabilities.task_catalog.spatial import catalog as spatial_catalog
from capabilities.task_catalog.spatial import templates


def test_profile_configurations_are_unique_and_resolve_to_their_measurements():
    profiles = profile_templates()
    assert len(profiles) == len({row['id'] for row in profiles}) == 3210
    assert {row['world_program'] for row in profiles} == {
        row['id'] for row in catalog_definitions() if 'world_program' in row
    }
    for row in profiles:
        reference = resolve_template(row['id'])
        assert reference['contract_version'] == str(row['version'])
        assert reference['contract_id'] == row['world_program']
        config = reference['generation_config']
        assert config['scene_family'] == row['scene_family']
        assert config['scene_profile'] == row['scene_profile']
        assert config.get('evidence_variant') == row.get('evidence_variant')


def test_template_registry_discovery_is_independent_of_purpose():
    assert len(catalog_definitions()) == len(templates()) == 587
    assert 'synthetic' not in document()
    assert len(template_contracts()) == 587
    assert all('adapter' not in contract and 'adapter' not in contract['scoring_contract']
               for contract in template_contracts())
    for row in catalog_definitions():
        assert not {'status', 'generator_implementation', 'oracle_implementation'} & row.keys()
        assert 'status' not in row['protocol']
    assert contract_reference('N25.navigate') != contract_reference('N25.shortest_navigation')
    assert contract_reference('N22.plan') != contract_reference('N22.recovery_plan')
    assert contract_reference('N11.bbox') != contract_reference('N11.correction')
    with pytest.raises(ValueError, match='Unknown template ID'):
        resolve_template('N25.replan.unregistered.v1')


def test_generation_profiles_select_specific_instances_and_exclude_exact_ids():
    exact = 'N22.plan.reliable.v1'
    assert [row['id'] for row in generation_profiles(template_ids=[exact])] == [exact]
    selected = generation_profiles(template_ids=['N22.plan'], exclude_template_ids=[exact])
    assert len(selected) == 9
    assert exact not in {row['id'] for row in selected}


def test_contract_reference_uses_exact_frozen_definition_and_accepts_admitted_candidates():
    from capabilities.dataset_authoring.question_group_receipts import _identity

    builtin = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
    assert contract_reference('C01-T01') == {'contract_id': 'C01-T01', 'contract_version': _identity(builtin)}
    candidate = {**builtin, 'id': 'C01-T-variant', 'effective_oracle': 'candidate program'}
    assert contract_reference(candidate['id'], template=candidate) == {
        'contract_id': candidate['id'], 'contract_version': _identity(candidate),
    }
    with pytest.raises(ValueError, match='does not match'):
        contract_reference(builtin['id'], template=candidate)


def test_n23_preserves_two_observation_variants_for_one_route_contract():
    from capabilities.dataset_authoring.spatial.conditions import apply_condition
    from capabilities.dataset_authoring.spatial.generation import make_item

    local, integrated = 'N23.route.ring.v1', 'N23.route.integrated_map.ring.v1'
    assert contract_reference(local) == contract_reference(integrated)
    rows = {row['id']: row for row in generation_profiles(template_ids=['N23.route'])}
    assert len(rows) == 20
    evidence = {key: apply_condition(*make_item(rows[key], 42, 2, 'probe'), 'natural')[0]
                for key in (local, integrated)}
    assert 'visits' in evidence[local]['inputs'] and 'map' not in evidence[local]['inputs']
    assert 'map' in evidence[integrated]['inputs'] and 'visits' not in evidence[integrated]['inputs']
    assert resolve_template(local)['generation_config']['evidence_variant'] == 'local_visits'
    assert resolve_template(integrated)['generation_config']['evidence_variant'] == 'integrated_map'
    remaining = generation_profiles(template_ids=['N23.route'], exclude_template_ids=[integrated])
    assert len(remaining) == 19 and all(row['query'] == 'route' for row in remaining)


def test_catalog_projections_expose_the_same_executable_templates_and_versions():
    from pipelines.catalog import catalog as pipeline_catalog
    from capabilities.task_catalog.execution_support import supports
    from capabilities.task_catalog.measurement_claims import driver_kind

    inventory = pipeline_catalog({'section': 'template_inventory', 'executable_only': True, 'limit': 1000})
    expected = {row['id'] for row in inventory['items']}
    assert len(expected) == inventory['canonical_contracts'] == inventory['workbench_executable_contracts'] == 587
    assert {row['binding_status'] for row in inventory['items']} == {'bindings_ready'}
    assert expected == {row['id'] for row in spatial_catalog({'section': 'templates', 'limit': 1000})['templates']}
    assert expected == {row['id'] for row in pipeline_catalog(
        {'section': 'templates', 'executable_only': True, 'limit': 1000})['items']}
    for row in catalog_definitions():
        if 'world_program' not in row:
            continue
        assert row['id'] == row['world_program']
        assert row['output_schema'] == {'answer': 'json'}
        assert row['output_kind'] == 'world_result'
        assert [entry['name'] for entry in row['parameters']] == ['profile_id', 'seed', 'difficulty']
        assert supports(row['id'])['native_derivation']['oracle'] == 'world.v1'
        assert driver_kind(row) == ('feedback_steps' if row['input_mode'] == 'interactive' else 'one_shot')
        assert contract_reference(row['id'], template=row) == contract_reference(row['id'])

    item, = spatial_catalog({'section': 'templates', 'capability': 'N23',
                             'query': 'N23.route.integrated_map.ring.v1'})['templates']
    assert item['id'] == item['contract_id'] == 'N23.route'
    assert item['requested_identity'] == 'N23.route.integrated_map.ring.v1'
    assert item['generation_config']['evidence_variant'] == 'integrated_map'
    assert item['contract_version'] == contract_reference(item['id'])['contract_version']
    item, = pipeline_catalog({'section': 'templates', 'item_id': 'N23.route',
                              'include_generation_profiles': True})['items']
    assert len(item['generation_configurations']) == 20
