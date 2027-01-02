"""Frozen item and world program records share a dispatcher and keep their rules."""
import json

import pytest

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.spatial.generation import make_item
from capabilities.evaluation.spatial.evaluation import grade_saved_answer
from capabilities.task_catalog.benchmark import catalog_definitions
from capabilities.task_catalog.registry import contract_reference, resolve_template, profile_templates


def test_program_and_frozen_item_scoring_agree_on_each_profile_and_four_seeds():
    from capabilities.dataset_authoring.world_replay import world_answer

    templates = {row['id']: row for row in catalog_definitions()}
    reviewed = 0
    for profile in profile_templates():
        binding = contract_reference(profile['id'])
        canonical = binding['contract_id']
        if canonical not in ('N22.plan', 'N23.route', 'N25.replan'):
            continue
        template = templates[canonical]
        for seed in (24, 33001, 42018, 105120):
            question, gold = make_item(profile, seed, 2, 'source')
            question.update(binding)
            gold.update(binding, template_id=profile['id'])
            parameters = {'profile_id': profile['id'], 'seed': seed, 'difficulty': 2}
            reference = world_answer(template, parameters)
            frozen = {**binding, 'template_id': canonical, 'oracle_version': 'world.v1',
                      'parameters': parameters, 'answer': reference}
            wrong = [{'action': 'move', 'destination': 'outside'}]
            for value, expected in ((reference['answer'], True), (wrong, False)):
                prediction = value if gold['scorer'] == 'environment' else json.dumps(value)
                saved = grade_saved_answer(question, gold, prediction)
                formal = score(frozen, {'answer': value}, template)
                assert saved['success'] == formal['success'] == expected, (profile['id'], seed)
            reviewed += 1
    assert reviewed == 160


def test_normal_navigation_and_shortest_navigation_are_distinct_contracts():
    def edge(start, goal, cost):
        return {'a': start, 'b': goal, 'cost': cost, 'width': 1, 'open': True}

    graph = {'nodes': ['S', 'A', 'T'], 'directed': False, 'body_width': 1, 'budget': 10,
             'edges': [edge('S', 'T', 1), edge('S', 'A', 2), edge('A', 'T', 2)],
             'start': 'S', 'goal': 'T'}
    route = [{'action': 'move', 'destination': destination} for destination in ('A', 'T')]
    for operation, valid in [('navigate', True), ('shortest_navigation', False)]:
        identity = f'N25.{operation}.chain.v1'
        question = {'template_id': identity, **contract_reference(identity)}
        authority = {**question, 'scorer': 'environment', 'scene': {'graph': graph}}
        assert resolve_template(identity)['contract_id'] == f'N25.{operation}'
        assert score(authority, route, protocol='spatial', question=question)['success'] is valid


def test_audited_training_package_retains_units_and_frozen_scoring_contract():
    template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
    question = {'template_id': template['id'], **contract_reference(template['id'], template=template)}
    authority = {**question, 'answer': {'value': 1, 'unit': 'm'}, 'scoring_template': template,
                 'tolerance': {'absolute': .125, 'relative': 0}}
    assert grade_saved_answer(question, authority, '{"value":1.125,"unit":"m"}')['success']
    assert grade_saved_answer(question, authority, '{"value":1.125,"unit":"cm"}')['error'] == 'invalid_answer'
    assert grade_saved_answer(question, authority, '{"value":1.126,"unit":"m"}')['error'] == 'task_mismatch'
    assert grade_saved_answer(question, authority, '{')['error'] == 'invalid_json'
    with pytest.raises(ValueError, match='frozen registered contract version'):
        grade_saved_answer({**question, 'contract_version': '0'},
                           {**authority, 'contract_version': '0'}, authority['answer'])


def test_program_scoring_refuses_stale_and_mismatched_contract_refs():
    template_id = 'N01.distance.grid.v1'
    reference = contract_reference(template_id)
    public = {'template_id': template_id, **reference}
    gold = {**public, 'scorer': 'numeric', 'answer': 1}
    assert grade_saved_answer(public, gold, '1')['success']
    with pytest.raises(ValueError, match='frozen registered contract version'):
        grade_saved_answer(public, {**gold, 'contract_version': 'unrecognized'}, 1)
    with pytest.raises(ValueError, match='matching template identity'):
        grade_saved_answer({**public, 'template_id': 'N01.distance.ring.v1'}, gold, 1)


def _audited_fixture(root, *, purpose, group, answer=1):
    from capabilities.dataset_authoring.answer_contracts import scorer_for
    from capabilities.dataset_authoring.dataset_bank import publish_bank
    from capabilities.dataset_authoring.production import training_rows
    from storage.artifacts import jsonl, write

    dataset = root / 'dataset'
    template = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
    template = {**template, 'observation_requirements': {'fixture': 'frozen source'}}
    from PIL import Image

    dataset.mkdir(parents=True, exist_ok=True)
    for name in ('observation.png', 'marker.png'):
        Image.new('RGB', (8, 8), 'gray').save(dataset / name)
    Image.new('I;16', (8, 8), 1000).save(dataset / 'depth_mm.png')
    write(dataset / 'calibration.json', {
        'camera_to_world_4x4': [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]],
        'image_size': [8, 8], 'K': [[8, 0, 4], [0, 8, 4], [0, 0, 1]]})
    q = {'item_id': f'item-{group}', 'task_id': template['task_id'], 'template_id': template['id'],
         'scene_group_id': group, 'media': ['observation.png', 'marker.png', 'depth_mm.png'],
         'assets': ['calibration.json'],
         'question_presentation': {'observation_inputs': [
             {'source': 'media', 'index': i, 'representation': 'image', 'label': label}
             for i, label in enumerate(('Scene', 'Marker', 'Depth'))
         ] + [{'source': 'assets', 'index': 0, 'representation': 'public_json', 'label': 'Calibration'}]},
         'question': 'Give the distance in metres.', 'catalog_capability_links': template['catalog_capability_links']}
    record = {**{name: template[name] for name in ('protocol_id', 'output_kind', 'output_schema')},
              'item_id': q['item_id'], 'template_id': template['id'], 'answer': {'value': answer, 'unit': 'm'},
              'scorer_id': scorer_for(template['output_kind']), 'tolerance': {'absolute': .01, 'relative': 0}}
    jsonl(dataset / 'questions.jsonl', [q])
    jsonl(dataset / 'authority.jsonl', [record])
    jsonl(dataset / 'sft.jsonl', training_rows([q], {q['item_id']: record['answer']}, purpose=purpose))
    write(dataset / 'protocols.json', {'templates': [template]})
    bank = publish_bank(root, dataset, [q], layout='dataset', templates={template['id']: template}, audited=True, purpose=purpose)
    return bank, q, record


def test_program_item_eligibility_follows_the_frozen_receipt_and_partition(tmp_path):
    from capabilities.dataset_authoring.dataset_bank import open_bank, publish_bank, select_items
    from storage.artifacts import jsonl

    template_id = 'N23.route.ring.v1'
    template = next(row for row in profile_templates() if row['id'] == template_id)
    public, truth = make_item(template, 42000, 1, 'source')
    public.update(id='q', partition='curriculum_dev', **contract_reference(template_id))
    truth.update(id='q', template_id=template_id, **contract_reference(template_id))
    folder = tmp_path / 'dataset' / public['partition']
    jsonl(folder / 'questions.jsonl', [public])
    jsonl(folder / 'authority.jsonl', [truth])
    for status, grants, expected in [
        ('draft', {}, []),
        ('replay', {'replayed': True}, ['replay_evaluation']),
        ('audit', {'audited': True}, ['evaluation']),
    ]:
        receipt = publish_bank(tmp_path / status, folder.parent, [public], layout='partitioned', **grants)
        bank, _ = open_bank(receipt)
        assert bank['items'][0]['purposes'] == expected
        assert bool(select_items(bank, purpose='evaluation', template_ids=['N23.route'])) == (status == 'audit')
        assert not select_items(bank, purpose='training')
        if status == 'replay':
            assert select_items(bank, purpose='replay_evaluation') == bank['items']
            bank['items'][0]['purposes'].append('evaluation')
            assert not select_items(bank, purpose='evaluation')
    bank['items'][0]['condition'] = 'assisted'
    assert not select_items(bank, purpose='evaluation')
    bank['items'][0].update(condition='natural', partition='train')
    assert not select_items(bank, purpose='evaluation')


def test_audited_receipt_requires_current_schema_layout_and_evidence(tmp_path):
    from capabilities.dataset_authoring.dataset_bank import open_bank, select_items
    from storage.artifacts import read, write

    path, public, _ = _audited_fixture(tmp_path / 'release', purpose='evaluation', group='sample')
    bank, _ = open_bank(path)
    assert bank['layout'] == 'dataset'
    assert 'source' not in bank
    selected = select_items(bank, purpose='evaluation', template_ids=[public['template_id']])
    assert [row['id'] for row in selected] == [public['item_id']]
    assert not select_items(bank, purpose='training')
    original = read(path)
    for field, message in (
            ('schema', 'publication'), ('layout', 'layout'), ('acceptance', 'acceptance'),
            ('evidence_files', 'evidence closure')):
        write(path, {key: value for key, value in original.items() if key != field})
        with pytest.raises(ValueError, match=message):
            open_bank(path)


def test_audited_evaluation_reads_frozen_bank_and_respects_held_out_purpose(tmp_path):
    from capabilities.evaluation.benchmark.protocol_scores import evaluate
    from storage.artifacts import jsonl

    bank, q, gold = _audited_fixture(tmp_path / 'test', purpose='evaluation', group='test')
    predictions = tmp_path / 'predictions.jsonl'
    jsonl(predictions, [{'item_id': q['item_id'], 'answer': gold['answer']}])
    out = tmp_path / 'scores'
    measured = evaluate({'dataset': bank, 'predictions': predictions}, out)
    report = json.loads(open(measured['report'], encoding='utf8').read())
    assert report['per_template'][q['template_id']]['success_rate'] == 1
    bank, _, _ = _audited_fixture(tmp_path / 'training', purpose='training', group='train')
    with pytest.raises(ValueError, match='Authority dataset must contain at least one item'):
        evaluate({'dataset': bank, 'predictions': predictions}, out)


def test_audited_training_consumes_s5_bank_and_dev_receipts_without_reusing_scenes(tmp_path):
    from pipelines.spatial_learning.training import run

    class Solver:
        def __init__(self):
            self.trained = []

        def predict(self, question):
            assert question['partition'] in ('curriculum_dev', 'selection_dev')
            return '{"value":1,"unit":"m"}'

        def update(self, batch):
            self.trained.extend(row['id'] for row in batch)
            return {'loss': 0.}

        def save(self, path):
            path.mkdir(parents=True, exist_ok=True)

    bank, train_item, _ = _audited_fixture(tmp_path / 'train', purpose='training', group='train')
    curriculum, _, _ = _audited_fixture(tmp_path / 'curriculum', purpose='evaluation', group='curriculum')
    selection, _, _ = _audited_fixture(tmp_path / 'selection', purpose='evaluation', group='selection')
    solver = Solver()
    settings = {'dataset': bank, 'curriculum_dataset': curriculum, 'selection_dataset': selection,
                'model': 'fixture', 'windows': 1, 'steps_per_window': 1}
    measured = run({key: str(value) if hasattr(value, 'as_posix') else value
                    for key, value in settings.items()}, tmp_path / 'run', solver)
    assert measured['steps'] == 1
    assert solver.trained == [train_item['item_id']]
    assert measured['sealed_test_used'] is False
    with pytest.raises(ValueError, match='disjoint evidence sources'):
        run({**settings, 'selection_dataset': curriculum}, tmp_path / 'conflict', Solver())


def test_local_training_uses_declared_image_and_calibration_only(tmp_path):
    from pipelines.spatial_learning.training import _public_observations
    from storage.artifacts import write

    (tmp_path / 'images').mkdir()
    (tmp_path / 'images' / 'visible.png').touch()
    write(tmp_path / 'calibration.json', {'focal_length_mm': 24})
    question = {'media': ['images/unused.png', 'images/visible.png'],
                'assets': ['calibration.json'],
                'question_presentation': {'observation_inputs': [
                    {'source': 'assets', 'index': 0, 'label': 'Calibration', 'representation': 'public_json'},
                    {'source': 'media', 'index': 1, 'label': 'Front', 'representation': 'image'},
                ]}}
    inputs, images = _public_observations(question, tmp_path)
    assert inputs['observations'][0]['data'] == {'focal_length_mm': 24}
    assert inputs['observations'][1]['attachments'][0]['image'] == 1
    assert images == [str(tmp_path / 'images' / 'visible.png')]


def test_managed_sft_steps_inherit_source_group_and_training_question():
    from pipelines.spatial_learning.training import _check_training_sources

    row = {'id': 'N25.replan.grid.v1.17.natural', 'scene_group': 'training-group',
           'template_id': 'N25.replan.grid.v1', 'condition': 'natural', 'capabilities': ['N25'],
           'input_mode': 'interactive'}
    item = {**row, 'partition': 'train'}
    step = {**row, 'id': row['id'] + '.step2'}
    _check_training_sources([row, step], [item])
    for submitted in ({**step, 'scene_group': 'heldout'},
                      {**step, 'template_id': 'other'}, {**step, 'id': 'unknown.step1'}):
        with pytest.raises(ValueError, match='same source group'):
            _check_training_sources([submitted], [item])
    with pytest.raises(ValueError, match='same source group'):
        _check_training_sources([step], [{**item, 'partition': 'sealed_test'}])


def test_curriculum_catalog_uses_one_generation_profile_per_contract():
    from pipelines.spatial_learning.curriculum import allocate

    catalog = allocate({}, 16)
    entries = catalog['sampling']['eligible_ids']
    assert len(entries) == 3210
    assert set(entries) == {row['id'] for row in profile_templates()}
    for profile in ('N23.route.ring.v1', 'N23.route.integrated_map.ring.v1'):
        chosen = allocate({}, 1, eligible_ids=[profile])
        assert chosen['allocation'][0]['template_id'] == profile


def test_scoped_training_fails_before_launch_for_external_data(tmp_path, monkeypatch):
    from database.access import AccessScope
    from pipelines.spatial_learning import training
    from service_access.access_scope import TrustedAccess, access_context
    from storage.artifacts import write

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    config = workspace / 'training.json'
    write(config, {'dataset': str(other)})
    scope = AccessScope('owner', 'host', 'workspace', 'session', 1, 1)
    access = TrustedAccess(scope, str(workspace), 'test-key')
    calls = []
    monkeypatch.setattr(training, '_start_training_process', lambda *args, **kwargs: calls.append(args))
    with access_context(access), pytest.raises(PermissionError, match='outside this conversation'):
        training.train({'config': config, 'action': 'start'}, workspace)
    assert not calls


def test_detached_worker_rebinds_the_verified_parent_scope(tmp_path, monkeypatch):
    from argparse import Namespace
    from database.access import AccessScope
    from pipelines.spatial_learning import training
    from service_access.access_scope import TrustedAccess, current_access, decode_ticket, sign_ticket

    scope = AccessScope('owner', 'host', 'workspace', 'session', 1, 1)
    access = TrustedAccess(scope, str(tmp_path), 'test-token')
    ticket = sign_ticket(access, 'test-token')
    monkeypatch.setenv('BENCHFORGE_SERVICE_CONFIG', str(tmp_path / 'service.json'))
    monkeypatch.setenv('BENCHFORGE_TRAINING_ACCESS_TICKET', ticket)
    monkeypatch.setenv('BENCHFORGE_DATABASE_URL', 'postgresql+psycopg://localhost/test')
    monkeypatch.setattr('database.engine.engine_for', lambda url: object())
    monkeypatch.setattr('service_access.scene_service.load_service_client_config',
                        lambda *args, **kwargs: {'operator_token': 'test-token'})
    monkeypatch.setattr('service_access.access_scope.resolve_ticket',
                        lambda engine, value, secret: decode_ticket(value, secret))
    monkeypatch.setattr(training, 'train', lambda *args: current_access())
    args = Namespace(managed_workspace=str(tmp_path), run=str(tmp_path), config='training.json')
    assert training._worker(args).scope == scope
    assert current_access() is None
    with pytest.raises(PermissionError, match='access ticket'):
        training._worker(args)


def test_systemd_receives_training_secrets_by_private_file(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from pipelines.spatial_learning import training

    monkeypatch.setenv('BENCHFORGE_MANAGED_SUBPROCESS', '1')
    paths = []

    def start(argv, **kwargs):
        path = Path(next(arg.split('=', 2)[-1] for arg in argv
                         if arg.startswith('--property=EnvironmentFile=')))
        assert 'secret-probe' not in ' '.join(argv)
        assert path.stat().st_mode & 0o777 == 0o600
        assert 'BENCHFORGE_TRAINING_ACCESS_TICKET="secret-probe"\n' in path.read_text(encoding='utf8')
        paths.append(path)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(training.subprocess, 'run', start)
    monkeypatch.setattr(training.subprocess, 'check_output', lambda *args, **kwargs: '123')
    result = training._start_training_process(['python', '-m', 'training'], cwd=tmp_path,
                                              log=tmp_path / 'training.log',
                                              env={'BENCHFORGE_TRAINING_ACCESS_TICKET': 'secret-probe'})
    assert result['pid'] == 123
    assert not paths[0].exists()
