import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

from PIL import Image
import pytest

from capabilities.dataset_authoring import retained_interaction as interaction
from capabilities.task_catalog.execution_support import fixed_program
from storage.files import write_json


def test_retained_authority_receipts_and_public_observation(tmp_path, monkeypatch):
    scene = {'task_id': 'sf_fixture.scene1', 'revision': 1}
    declaration = {
        'schema': interaction.SCHEMA, 'controller_version': interaction.CONTROLLER, 'source': scene,
        'object_id': 'cabinet', 'joint_id': 'drawer', 'joint_path': '/World/Scene/Slide',
        'articulation_path': '/World/Scene/Base', 'camera_path': '/World/Scene/Camera',
        'unit': 'm', 'limits': [0, .34], 'budget': 2, 'physics_steps': 3,
        'goal': {'position_interval': [.22, .33], 'max_abs_velocity': .01, 'hold_ticks': 4},
    }
    from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration
    from capabilities.task_catalog.benchmark import all_templates

    template = next(row for row in all_templates() if row['id'] == 'C82-T01')
    gold = {'item_id': 'drawer-fixture', 'template_id': template['id'], 'protocol_id': template['protocol_id'],
            'oracle_version': fixed_program(template['id']), 'retained_interaction': declaration,
            'answer': {'action': '{"action":"wait"}'}, 'output_kind': template['output_kind'],
            'output_schema': template['output_schema'], 'scorer_id': validate_contract_declaration(template)['scorer']}
    config = {'artifacts': str(tmp_path / 'artifacts')}
    monkeypatch.setattr(interaction, 'current_access',
                        lambda: SimpleNamespace(root_path=tmp_path / 'workspace',
                                                scope=SimpleNamespace(workspace_id='w', session_id='s')))
    from capabilities.isaac_sim.grpc import transport

    class Client:
        endpoint = 'fixture'

        def __init__(self, _config):
            pass

        def call(self, _operation):
            return {'capabilities': [{'name': 'extension.physics.act', 'availability': 'AVAILABLE'}]}

        def close(self):
            pass

    monkeypatch.setattr(transport, 'A100Client', Client)
    monkeypatch.setattr(transport, 'document', lambda response: response)

    class Tasks:
        def __init__(self, root):
            self.root = root
            self.positions = {}

        def extension(self, key, operation, args):
            session = {'session_id': args['session_id']}
            if operation == 'scene.close':
                return SimpleNamespace(job_id=key), {**session, 'closed': True}
            if operation == 'physics.act':
                index = args['step_index']
                target = args['action'].get('target')
                position = target if target is not None else self.positions.get(index - 1, 0)
                self.positions[index] = position
                return SimpleNamespace(job_id=key), {
                    **session, 'step_index': index, 'state_version': index + 1,
                    'physics_tick': index * declaration['physics_steps'], 'dt': 1 / 240,
                    'controller_version': interaction.CONTROLLER, 'native_action_job_id': key,
                    'joint': {'unit': 'm', 'limits': [0, .34], 'position': position, 'velocity': 0},
                    'joint_samples': [[position, 0]] * args['physics_steps'],
                    'contacts': {'private': []}, 'bodies': [{'private': True}],
                }
            version = args['expected_state_version']
            return SimpleNamespace(job_id=key), {
                **session, 'state_version': version, 'physics_tick': (version - 1) * declaration['physics_steps'],
                'frames': [{'image': 'artifact://rgb'}],
            }

        def download(self, key, job):
            png = self.root / (key + '.png')
            Image.new('RGB', (256, 256)).save(png)
            return [{'artifact_id': 'rgb', 'source_path': str(png)}]

    def mock_import(episode, client, tasks, resources):
        write_json(episode.root / 'session.json', {'session_id': 'fixed', 'import_job_id': 'import'})
        return 'fixed'

    monkeypatch.setattr(interaction.RetainedEpisode, '_import', mock_import)
    tasks = {}
    monkeypatch.setattr(interaction.RetainedEpisode, '_tasks',
                        lambda episode, client: tasks.setdefault(episode.root, Tasks(episode.root)))
    episode = interaction.RetainedEpisode(gold, template, config, 'positive')
    assert episode.initial()['observation']['physics_tick'] == 0
    target = {'action': 'joint_target', 'object_id': 'cabinet', 'joint_id': 'drawer', 'target': .28}
    first = episode.step(target, step_index=1, expected_state_version=1)
    assert first['state'] == 'awaiting_action'
    assert set(first['observation']) == {'joint', 'image_png_base64', 'physics_tick', 'state_version'}
    assert 'goal' not in first['action_contract']
    assert episode.step(target, step_index=1, expected_state_version=1) == first
    with pytest.raises(ValueError, match='already committed'):
        episode.step({'action': 'wait'}, step_index=1, expected_state_version=1)
    write_json(episode.root / 'intent-2.json', {'action': 'wait'})
    resumed = interaction.RetainedEpisode(gold, template, config, 'positive')
    assert resumed.initial()['success'] is True
    assert resumed.finish()['steps'] == 2
    assert interaction.score_execution(gold, template, config, 'positive')['success'] is True
    with pytest.raises(ValueError, match='authority item'):
        interaction.score_execution({**gold, 'item_id': 'other'}, template, config, 'positive')

    # A carried-forward authored control is scoped to the exact measurement.
    # A model prediction cannot claim another item's result even if it is equivalent.
    source_template = {**template, 'controller_id': template['id'],
                       'evidence_roles': {'run': {'kind': 'episode'}},
                       'operator_program': {'steps': [{'id': 'passed', 'op': 'terminal_boolean',
                                                       'args': [{'role': 'run'}, {'value': 'success'}]}]}}
    source_gold = {**gold, 'item_id': 'control-example', 'parameters': {'target': .28},
                   'oracle_version': source_template['id'] + '/program-v1'}
    rebound_template = {**source_template, 'id': 'C82-X-admitted-revision', 'protocol_id': 'test/revision'}
    rebound_gold = {**source_gold, 'item_id': 'admitted-example', 'template_id': rebound_template['id'],
                    'protocol_id': rebound_template['protocol_id'],
                    'oracle_version': rebound_template['id'] + '/program-v1'}
    source_binding = interaction._binding(source_gold, source_template)
    authored = tmp_path / 'authored'
    authored.mkdir()
    original = authored / 'binding.json'
    write_json(original, source_binding)
    for step in (0, 1, 2):
        receipt = (episode.root / f'step-{step}.json').read_bytes()
        (authored / f'step-{step}.json').write_bytes(receipt)

    with monkeypatch.context() as scoped:
        scoped.setattr(interaction, '_location', lambda *_: authored)
        assert interaction.control_example_answer(rebound_gold, rebound_template, config, 'old', 2) == {
            'action': '{"action":"wait"}',
        }
        assert interaction.score_execution(
            rebound_gold, rebound_template, config, 'old', authored_control=True,
        )['success'] is True
        assert interaction.execution_trace(
            rebound_gold, rebound_template, config, 'old', authored_control=True,
        )['done'] is True
        with pytest.raises(ValueError, match='authority item'):
            interaction.execution_trace(rebound_gold, rebound_template, config, 'old')
        with pytest.raises(ValueError, match='authority item'):
            interaction.score_execution(rebound_gold, rebound_template, config, 'old')
        with pytest.raises(ValueError, match='authority item'):
            interaction.control_example_answer({**rebound_gold, 'parameters': {'target': .29}},
                                               rebound_template, config, 'old', 2)
        with pytest.raises(ValueError, match='authority item'):
            interaction.control_example_answer(
                rebound_gold, {**rebound_template, 'evidence_roles': {'other': {'kind': 'episode'}}},
                config, 'old', 2,
            )
    assert json.loads(original.read_bytes()) == source_binding

    negative = interaction.RetainedEpisode(gold, template, config, 'negative')
    negative.initial()
    negative.step({'action': 'wait'})
    assert negative.step({'action': 'wait'})['success'] is False
    assert negative.finish()['done'] is True
    authoring = {**gold, 'retained_controls': {'success': 'positive', 'budget_failure': 'negative', 'answer_step': 1}}
    assert interaction.validate_control_evidence(authoring, template, scene, {
        'action': json.dumps(target, sort_keys=True, separators=(',', ':')),
    }, config) == declaration

    invalid = interaction.RetainedEpisode(gold, template, config, 'invalid')
    invalid.initial()
    with pytest.raises(interaction.IllegalInteractionAction):
        invalid.step({**target, 'target': 9})
    invalid.terminate_invalid({**target, 'target': 9})
    assert invalid.finish()['termination'] == 'illegal_action'
    assert interaction.score_execution(gold, template, config, 'invalid')['success'] is False

    from capabilities.evaluation.benchmark.reports import model_eval

    calls = []

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers['Content-Length'])
            calls.append(json.loads(self.rfile.read(length)))
            action = target if len(calls) == 1 else {'action': 'wait'}
            response = json.dumps({'choices': [{'message': {'content': json.dumps(action)}}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    dataset = tmp_path / 'dataset'
    dataset.mkdir()
    authority = dataset / 'authority.jsonl'
    authority.write_text(json.dumps(gold) + '\n')
    public = dataset / 'items.jsonl'
    public.write_text(json.dumps({
        'item_id': gold['item_id'], 'question': 'Open the drawer and hold it steadily.',
        'interaction': {'schema': interaction.SCHEMA, 'protocol': template['id'],
                        'action_contract': interaction.public_contract(declaration)},
    }) + '\n')
    destination = tmp_path / 'model-evaluation'
    original_step = interaction.RetainedEpisode.step
    disconnected = False

    def disconnect_before_native_intent(episode, action, **kwargs):
        nonlocal disconnected
        if not disconnected:
            disconnected = True
            raise OSError('disconnected before submission')
        return original_step(episode, action, **kwargs)

    monkeypatch.setattr(interaction.RetainedEpisode, 'step', disconnect_before_native_intent)
    with ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        try:
            args = {'public_items': str(public), 'items': str(authority), 'models': ['controlled']}
            service = {**config, 'models': {'controlled': {
                'model': 'test', 'url': f'http://127.0.0.1:{server.server_port}',
                'timeout_seconds': 5, 'retries': 0,
            }}}
            assert model_eval(args, destination, service)['status'] == 'incomplete'
            assert len(calls) == 1
            result = model_eval(args, destination, service)
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert result['status'] == 'completed'
    assert result['models'][0]['per_template']['C82-T01']['success_rate'] == 1
    assert len(calls) == 2
    for tick, call in zip((0, 3), calls, strict=True):
        content = call['messages'][0]['content']
        assert len([part for part in content if part['type'] == 'image_url']) == 1
        feedback = json.loads(content[-2]['text'].splitlines()[0])
        assert feedback['observation']['physics_tick'] == tick
        model_input = json.dumps(call)
        assert 'position_interval' not in model_input and '/World/Scene' not in model_input
