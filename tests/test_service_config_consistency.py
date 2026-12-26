"""Services, Python clients, and DSH use the same set of deployment configuration behavior examples."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from service_access.runtime_config import load_service_config
from service_access.scene_service import load_service_client_config


class ServiceConfigConsistencyTests(unittest.TestCase):
    def test_shared_configuration_cases(self):
        """The same input yields identical addresses, credentials, schemas, and paths on server and client."""
        cases = json.loads((Path(__file__).parent / 'fixtures/service_config.json').read_text(encoding='utf-8'))
        for case in cases:
            with self.subTest(case=case['name']), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                for name, document in case['files'].items():
                    file = root / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text(json.dumps(document), encoding='utf-8')
                with patch.dict(os.environ, case['environment'], clear=True):
                    for loader, options in ((load_service_config, {'required_tokens': ()}),
                                            (load_service_client_config, {'require_operator_token': False})):
                        if case.get('error'):
                            with self.assertRaisesRegex(ValueError, case['error']):
                                loader(root / 'client.json', **options)
                            continue
                        result = loader(root / 'client.json', **options)
                        self.assertEqual({key: result[key] for key in case['expected']}, case['expected'])
                        for key, relative in case.get('paths', {}).items():
                            self.assertEqual(Path(result[key]), root / relative)

    def test_policy_discovery_uses_environment_task_root_for_both_python_entries(self):
        """After overriding the task root via environment, both ends should discover the same scene policy."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / 'tasks/scene-library/policy.json'
            policy.parent.mkdir(parents=True)
            policy.write_text('{"enabled":true,"enforce_realism":true}', encoding='utf-8')
            file = root / 'client.json'
            file.write_text('{"execution_mode":"exploration","task_root":"old-tasks"}', encoding='utf-8')
            with patch.dict(os.environ, {'BENCHFORGE_TASK_ROOT': 'tasks'}, clear=True):
                server = load_service_config(file, required_tokens=())
                client = load_service_client_config(file, require_operator_token=False)
            self.assertEqual(server['scene_policy_path'], str(policy.resolve()))
            self.assertEqual(client['scene_policy_path'], server['scene_policy_path'])
