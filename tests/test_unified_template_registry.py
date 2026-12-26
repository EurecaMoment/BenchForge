from collections import Counter

import pytest

from capabilities.task_catalog.catalog_source import builtin_templates, document
from capabilities.task_catalog.registry import (
    contract_reference,
    resolve_template,
    synthetic_selection,
    template_contracts,
)
from capabilities.task_catalog.spatial import catalog as spatial_catalog
from capabilities.task_catalog.spatial import templates


def test_every_legacy_profile_is_unchanged_and_resolves_to_a_single_contract():
    legacy = templates()
    assert {len(templates(capability)) for capability in {row['primary_capabilities'][0] for row in legacy}} == {120}
    resolved = {row['id']: resolve_template(row['id'], purpose='training') for row in legacy}
    assert len(resolved) == 3240
    assert len({ref['contract_id'] for ref in resolved.values()}) == 320
    alias_counts = Counter()
    for row in legacy:
        reference = resolved[row['id']]
        assert reference['contract_version'] == str(row['version'])
        config = reference['generation_config']
        assert config['scene_family'] == row['scene_family']
        assert config['scene_profile'] == row['scene_profile']
        legacy_key = row['oracle'].removesuffix('.v1')
        if reference['contract_id'] != legacy_key:
            alias_counts[legacy_key, reference['contract_id']] += 1
    assert alias_counts == {
        ('N22.alternate_plan', 'N22.plan'): 10,
        ('N23.alternate_optimum', 'N23.route'): 10,
        ('N25.avoid_blockage', 'N25.replan'): 10,
        ('N25.recover_closed_door', 'N25.replan'): 10,
    }


def test_template_projections_and_purpose_selection_keep_measurement_boundaries():
    assert len(builtin_templates()) == 267
    assert 'synthetic' not in document()
    assert len(template_contracts()) == 587
    assert len(template_contracts(purpose='training')) == 587
    assert {contract['contract_id'] for contract in template_contracts(purpose='evaluation')} == {
        row['id'] for row in builtin_templates()
    }
    assert resolve_template('C01-T01', purpose='evaluation')['adapter'] == 'formal'
    assert contract_reference('N25.navigate') != contract_reference('N25.shortest_navigation')
    assert contract_reference('N22.plan') != contract_reference('N22.recovery_plan')
    assert contract_reference('N11.bbox') != contract_reference('N11.correction')
    with pytest.raises(ValueError, match='no formal evaluation admission'):
        resolve_template('N25.recover_closed_door.ring.v1', purpose='evaluation')
    with pytest.raises(ValueError, match='Unknown template ID'):
        resolve_template('N25.recover_closed_door.unregistered.v1')


def test_synthetic_selection_deduplicates_aliases_and_keeps_explicit_legacy_ids():
    assert len(synthetic_selection()) == 3210
    legacy, canonical = [next(row['id'] for row in templates('N22') if row['query'] == query)
                         for query in ('alternate_plan', 'plan')]
    assert [row['id'] for row in synthetic_selection(template_ids=[legacy])] == [legacy]
    assert [row['id'] for row in synthetic_selection(template_ids=[legacy, canonical])] == [canonical]
    selected = synthetic_selection(template_ids=['N22.alternate_plan.v1'], exclude_template_ids=[legacy])
    assert len(selected) == 9
    assert canonical not in {row['id'] for row in selected}


def test_formal_reference_uses_exact_frozen_definition_and_accepts_admitted_candidates():
    from capabilities.dataset_authoring.question_group_receipts import _identity

    builtin = next(row for row in builtin_templates() if row['id'] == 'C01-T01')
    assert contract_reference('C01-T01') == {'contract_id': 'C01-T01', 'contract_version': _identity(builtin)}
    candidate = {**builtin, 'id': 'C01-X-variant', 'effective_oracle': 'candidate program'}
    assert contract_reference(candidate['id'], template=candidate) == {
        'contract_id': candidate['id'], 'contract_version': _identity(candidate),
    }
    with pytest.raises(ValueError, match='does not match'):
        contract_reference(builtin['id'], template=candidate)


def test_n23_preserves_two_observation_variants_for_one_route_contract():
    from capabilities.dataset_authoring.spatial.conditions import apply_condition
    from capabilities.dataset_authoring.spatial.generation import make_item

    local, integrated = 'N23.route.ring.v1', 'N23.alternate_optimum.ring.v1'
    assert contract_reference(local) == contract_reference(integrated)
    rows = {row['id']: row for row in synthetic_selection(template_ids=['N23.route.v1'])}
    assert len(rows) == 20
    evidence = {key: apply_condition(*make_item(rows[key], 42, 2, 'probe'), 'natural')[0]
                for key in (local, integrated)}
    assert 'visits' in evidence[local]['inputs'] and 'map' not in evidence[local]['inputs']
    assert 'map' in evidence[integrated]['inputs'] and 'visits' not in evidence[integrated]['inputs']
    assert resolve_template(local)['generation_config']['evidence_variant'] == 'local_visits'
    assert resolve_template(integrated)['generation_config']['evidence_variant'] == 'integrated_map'
    prior = synthetic_selection(template_ids=['N23.alternate_optimum.v1'], exclude_template_ids=[integrated])
    assert len(prior) == 9 and all(row['query'] == 'alternate_optimum' for row in prior)


def test_dsh_catalog_projections_report_purpose_and_exact_contract_identity():
    from pipelines.catalog import catalog as pipeline_catalog

    evaluation = pipeline_catalog({'section': 'templates', 'template_ids': ['C01-T01']})
    assert evaluation['purpose'] == 'evaluation'
    assert len(evaluation['items']) == 1
    item, = evaluation['items']
    assert item['contract_version'] == contract_reference(item['id'])['contract_version']

    training = spatial_catalog({'section': 'templates', 'capability': 'N23',
                                'query': 'N23.alternate_optimum.ring.v1'})
    assert training['purpose'] == 'training'
    item, = training['templates']
    assert item['id'] == 'N23.alternate_optimum.ring.v1'
    assert item['contract_id'] == 'N23.route'
    assert item['generation_config']['evidence_variant'] == 'integrated_map'
    assert spatial_catalog({'section': 'templates', 'limit': 2})['total'] == 3210
