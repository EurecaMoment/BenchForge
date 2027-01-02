"""Check author declarations across S4, blind review, assessment and publication."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from capabilities.dataset_authoring import production
from capabilities.dataset_authoring.evidence_dependency import evidence_finding
from capabilities.dataset_authoring.question_writing import PublicMetadataError, public_caption, public_information
from capabilities.evaluation.benchmark import delivery_quality, model_observations
from capabilities.task_catalog.benchmark import all_templates
from storage.artifacts import jsonl, read, write
from tests.test_control_diagnostics import released, sample


def test_every_registered_policy_keeps_visible_information_without_private_fields():
    for template in all_templates():
        declaration = template['protocol']['provided_information_policy']
        visible = public_information(declaration)
        assert 'verifier_private' not in visible
        assert visible['model_visible'] == declaration['model_visible']
        assert visible.get('conditional_public') == declaration.get('conditional_public')


def test_author_policy_exposes_only_model_declarations_and_preserves_private_source(tmp_path):
    write(tmp_path / 'result.json', {'answer': {'choice_id': 'B'}})
    template = {'id': 'future-template', 'protocol': {'history_access_required': False}}
    visible = {'model_visible': ['Figure 1'], 'options': [{'choice_id': 'A'}, {'choice_id': 'B'}]}
    policy = {**visible, 'verifier_private': {'answer': 'B'}}
    row = {'parameters': {}, 'provided_information': policy, 'reference_frame': 'world',
           'answer_selector': '/answer', 'oracle_version': 'oracle',
           'provenance': {'path': 'result.json', 'kind': 'program'}}
    bound = production.bind_record(template, row, tmp_path)
    assert bound['oracle'] == {'choice_id': 'B'}
    assert bound['provided_information'] == visible
    assert row['provided_information'] == policy
    assert policy['verifier_private']['answer'] == 'B'


@pytest.mark.parametrize('key', ['hidden_information', 'correctChoiceID', 'answer-key', 'ground truth',
                                 'correct_option_index', 'correctChoiceIndex', 'objects_gt', 'pointWorld'])
def test_hidden_metadata_rejected_before_review_evaluation_and_asset_delivery(tmp_path, key):
    secret = {'metadata': [{'context': {key: ['R3']}}]}
    packet = {'template_id': 'future-template', 'item_id': 'x', 'provided_information': secret,
              'question_presentation': {'stem': 'Which route?', 'options': ['R1', 'R2', 'R3'],
                                        'context': [], 'conditions': []},
              'media': [], 'assets': []}
    for operation in (
        lambda: production.project_assessment_packet(packet, packet['template_id'], Path),
        lambda: delivery_quality.review_item(tmp_path, packet, None),
        lambda: model_observations.build(packet, tmp_path, {}, None, None),
    ):
        with pytest.raises(PublicMetadataError) as caught:
            operation()
        assert evidence_finding(caught.value)['field'] == 'provided_information'
        assert 'R3' not in str(caught.value)
    file = tmp_path / 'public.json'
    write(file, secret)
    with pytest.raises(PublicMetadataError):
        production.validate_public_assets([file])


@pytest.mark.parametrize('text', ['Correct choice: B', 'Answer: B.', 'Correct option is R3', 'Answer: 15.2'])
def test_explicit_answer_is_private_even_inside_a_caption(text):
    with pytest.raises(PublicMetadataError):
        public_information({'notes': [text]})
    with pytest.raises(ValueError, match='direct answer disclosure'):
        public_caption('Figure 1. ' + text)


@pytest.mark.parametrize('text', ['Answer: <choice>', 'Select the correct option: A, B or C.',
                                  'Answer: yes/no', 'Choose the correct option.'])
def test_public_response_instructions_remain_valid(text):
    assert public_information([text]) == [text]
    assert public_caption(text) == text


def test_ablation_proof_reconciles_visible_facts_and_sealed_receipts(sample, monkeypatch):
    quality = delivery_quality
    # Isolate the text-only sample from the registered two-camera acquisition protocol.
    monkeypatch.setattr('capabilities.dataset_authoring.assessment_input_contracts.contract_for_template',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr('capabilities.dataset_authoring.assessment_input_contracts.contract_required',
                        lambda template_id: False)
    sample.gold['difficulty'] = {'target_steps': [8]}
    sample.question['question_presentation'].update(context=['First fact.', 'Second fact.'],
                                                    response='Select one option.')
    access = SimpleNamespace(root_path=sample.root, template_key='test',
                             scope=SimpleNamespace(workspace_id='fixture', session_id='test'))
    monkeypatch.setattr(quality, 'current_access', lambda: access)
    packets = {}
    for omission in (None, 0, 1):
        key = quality.review_key(sample.root, sample.question, omission)
        proof = {'reviewer': f'blind-{omission}', 'public': {'item': {'item_id': 'base'}, 'omitted': omission},
                 'result': {'status': 'answerable', 'answer': {'label': 'A'}, 'findings': []}}
        payload = json.dumps(proof)
        write(sample.root / key, {'payload': payload, 'signature': quality._sign(access, payload.encode())})
        packets[omission] = proof
    monkeypatch.setattr(quality, 'review_receipt', lambda root, question, omitted, authority: packets[omitted])
    monkeypatch.setattr(quality, 'read_bytes', lambda root, key, **kwargs: (root / key).read_bytes())
    report = sample.audit({'changed': sample.record('chair')})
    assert report['state'] == 'passed', report['issues']
    assert report['sample']['base']['ablation']

    def verify(receipt):
        quality.verify_delivery_proofs(receipt, [sample.question], sample.answers, sample.templates,
                                       dataset_root=sample.root)

    verify(report)
    missing = deepcopy(report)
    row = missing['checked'][0]
    row.update(omission_count=0, omission_reviews=[], review_receipts=row['review_receipts'][:1])
    with pytest.raises(ValueError, match='independent review'):
        verify(missing)
    reordered = deepcopy(report)
    row = reordered['checked'][0]
    row['review_receipts'][1:] = reversed(row['review_receipts'][1:])
    row['omission_reviews'].reverse()
    with pytest.raises(ValueError, match='does not match its omission'):
        verify(reordered)
    file = sample.root / quality.review_key(sample.root, sample.question, 0)
    write(file, {**read(file), 'signature': 'invalid'})
    with pytest.raises(ValueError, match='Invalid independent item review receipt'):
        verify(report)


def test_without_batch_a_dropped_local_review_is_rejected(released, sample):
    product, _ = released
    quality = read(product['item_quality'])
    quality['sample'][sample.question['item_id']]['review'] = False
    with pytest.raises(ValueError, match='required independent review'):
        delivery_quality.verify_delivery_proofs(quality, [sample.question], sample.answers, sample.templates)


def test_publication_rechecks_metadata_after_approval(released, sample):
    packet = deepcopy(sample.question)
    packet['reference_frame'] = {'units': 'm', 'nested': {'hidden_information': ['A']}}
    jsonl(sample.root / 'questions.jsonl', [packet])
    response = production.package({'dataset': sample.root, '_workspace': sample.root},
                                  sample.root / 'export', audit=delivery_quality.audit_delivery)
    assert response['state'] == 'needs_input'
    issue, = read(response['item_quality'])['issues']
    assert (issue['item_id'], issue['field'], issue['recovery']) == (
        packet['item_id'], 'reference_frame', 'revise_question_evidence')


def test_public_archive_checks_actual_question_bytes_before_publication(tmp_path):
    source = tmp_path / 'questions.jsonl'
    target = tmp_path / 'public.zip'
    questions = [{'item_id': 'q', 'provided_information': {'model_visible': ['Figure 1']}}]
    jsonl(source, questions)
    production.archive_bundle(target, [source], tmp_path)
    production.verify_public_archive(target, questions, source)
    with ZipFile(target, 'w') as archive:
        archive.writestr('questions.jsonl', b'{"item_id":"q","provided_information":{"answer":"B"}}\n')
    with pytest.raises(ValueError, match='differs from the reviewed questions'):
        production.verify_public_archive(target, questions, source)
