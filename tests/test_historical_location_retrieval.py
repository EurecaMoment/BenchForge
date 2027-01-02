import json

import pytest

from capabilities.dataset_authoring.assessment_input_contracts import SCHEMA, validate_reference_payload
from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.fixed_constraints import history_location
from capabilities.dataset_authoring.production import bind_record
from capabilities.dataset_authoring.question_controls import apply_public_control, projected_controls
from capabilities.task_catalog.catalog_source import catalog_definitions


def test_lookup_uses_timestamp_and_object_and_never_guesses_a_duplicate():
    history = [{'time': 1, 'cup': 'desk'}, {'time': 2, 'book': 'tray'}, {'time': 2, 'cup': 'shelf'}]
    parameters = {'object': 'cup', 'time': 2, 'history': history}
    assert history_location(parameters) == {'location': 'shelf'}
    with pytest.raises(ValueError, match='Multiple historical observations'):
        history_location({**parameters, 'history': [*history, {'time': 2, 'cup': 'table'}]})
    with pytest.raises(ValueError, match='No historical observation'):
        history_location({**parameters, 'time': '2'})
    with pytest.raises(ValueError, match='finite time'):
        history_location({**parameters, 'time': True})


def test_time_query_replaces_wrong_choice_contract_and_checks_public_card(tmp_path):
    template = next(t for t in catalog_definitions() if t['id'] == 'C72-T01')
    card = {'schema': SCHEMA, 'role': 'identity_card', 'object_id': 'cup',
            'positions': [{'time': 0, 'location': 'desk'}, {'time': 3, 'location': 'tray'}]}
    params = {'object': 'cup', 'time': 3, 'history': [{'time': 0, 'cup': 'desk'}, {'time': 3, 'cup': 'tray'}]}
    ref = {'source': 'assets', 'index': 0, 'role': 'identity_card', 'label': 'Location history',
           'representation': 'public_json'}
    with pytest.raises(ValueError):
        validate_reference_payload(ref, card, template_id='C73-T01')
    with pytest.raises(ValueError):
        validate_reference_payload(ref, {**card, 'answer': 'tray'}, template_id='C72-T01')
    source = tmp_path / 'source.json'
    source.write_text('{}')
    asset = tmp_path / 'identity_card_1.json'
    asset.write_text(json.dumps(card))
    spec = {'stem': 'Which ordered sequence describes the location history?', 'context': [],
            'conditions': ['Choose one option ID.'], 'options': ['A: desk -> tray', 'B: tray -> desk'],
            'response': 'Submit one option ID.', 'parameter_bindings': params,
            'observation_inputs': [{'source': 'media', 'index': 0, 'role': 'rgb',
                                    'label': 'Scene', 'representation': 'image'}, ref]}
    row = {'template_id': template['id'], 'parameters': params, 'question_spec': spec,
           'assets': [str(asset)], 'media': ['view_0.png'], 'provided_information': ['history'],
           'reference_frame': 'room', 'history_access_mode': 'full_history_context',
           'derive_answer': True, 'oracle_version': 'c72-t01/v1',
           'provenance': {'path': str(source), 'kind': 'simulation'}}
    prepare_parameters(template, row, authored_options=True)
    assert 'time 3' in spec['stem'] and 'cup' in spec['stem']
    assert not spec['options'] and '"location"' in spec['response']
    answer = history_location(params)
    bind_record(template, row, tmp_path, derived_answer=answer)
    gold = {'quality_input': {'record': row}, 'parameters': params, 'answer': answer,
            'template_id': template['id'], 'output_kind': 'location', 'scorer_id': 'exact_location'}
    trials = list(projected_controls(gold, template))
    assert {role for role, _, _ in trials} == {'changed', 'invariant'}
    for projection in trials:
        control = apply_public_control(row, template, projection)
        new_answer = history_location(control['parameters'])
        assert (new_answer == answer) == (projection[0] == 'invariant')
        assert control['question_spec'] != spec
        bind_record(template, control, tmp_path, derived_answer=new_answer)
    asset.write_text(json.dumps({**card, 'object_id': 'other'}))
    with pytest.raises(ValueError, match='agree on target'):
        bind_record(template, row, tmp_path, derived_answer=answer)
