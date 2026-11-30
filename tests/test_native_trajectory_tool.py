"""Submit the same completed jobs through the DSH tool and the scoped production service."""
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from database.access import AccessScope
from server import http_api
from server.operations import isaac_sim
from service_access.access_scope import TrustedAccess, access_context
from service_access.configuration import validate_providers


class RegistrationEntryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.owner = TrustedAccess(AccessScope('host', 'session', 'ws', 'owner', 1, 1), tmp.name)
        self.store = SimpleNamespace(root=self.root, repo=SimpleNamespace(engine=object()))
        self.config = {'artifacts': tmp.name, 'operator_token': 'fixture-token', 'port': 0}
        self.body = {'task_id': 'sf_source.scene0', 'revision': 0, 'import_job_id': 'import',
                     'samples': [{'camera_edit': f'edit-{n}', 'physics_step': f'step-{n}',
                                  'state_observation': f'observe-{n}', 'sensor_capture': f'capture-{n}'}
                                 for n in range(3)]}
        self.episode = {'id': 'trajectory-example', 'samples': 3}
        self.result = {'action': 'register_trajectory', 'episode': self.episode}

    def test_current_and_existing_tool_schemas_register_without_submitting_simulation(self):
        with (
            patch('pipelines.scene_production.service.create_store', return_value=self.store),
            patch('capabilities.scene_library.registered_trajectory.register_native_trajectory',
                  return_value=self.episode) as register,
            patch('capabilities.isaac_sim.tool_api.execute', side_effect=AssertionError('submitted a native job')),
        ):
            for action in ({'action': 'register_trajectory'},
                           {'action': 'invoke', 'feature_id': 'benchforge.register_trajectory'}):
                with self.subTest(action=action), access_context(self.owner):
                    result = isaac_sim({**action, 'request': self.body}, self.root, self.config)
                    self.assertEqual(result, self.result)
                    register.assert_called_once_with(self.store, self.config, self.body)
                    register.reset_mock()
            with self.assertRaisesRegex(PermissionError, 'original conversation scope'):
                isaac_sim({'action': 'register_trajectory', 'request': self.body}, self.root, self.config)
            register.assert_not_called()

    def test_historical_asset_roots_are_operator_configured_absolute_locations(self):
        def validate(roots):
            validate_providers({'providers': {'IsaacSim4A100': {'trajectory_asset_roots': roots}}})
        validate({'127.0.0.1:50051': str(self.root), '[::1]:50051': '/srv/isaac/assets'})
        for roots in ([], {'127.0.0.1:50051': 'relative'}, {'no-port': '/srv/isaac/assets'}):
            with self.subTest(roots=roots), self.assertRaisesRegex(ValueError, 'trajectory_asset_roots'):
                validate(roots)

    def test_http_registration_requires_scope_and_returns_the_same_episode(self):
        ready = Queue()

        def listen(_address, handler):
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            ready.put(server)
            return server

        with (
            patch('sys.argv', ['http_api', '--config', 'fixture.json']),
            patch('service_access.runtime_config.load_service_config', return_value=self.config),
            patch('service_access.runtime_config.apply_runtime_environment'),
            patch('storage.scene_jobs.migrate_capture.migrate_capture'),
            patch.object(http_api, 'create_store', return_value=self.store),
            patch.object(http_api, 'coordinate'),
            patch.object(http_api, 'ThreadingHTTPServer', side_effect=listen),
            patch('service_access.access_scope.resolve_ticket', return_value=self.owner),
            patch('server.access_requests.require_run') as require_run,
            patch('capabilities.scene_library.registered_trajectory.register_native_trajectory',
                  return_value=self.episode) as register,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(http_api.main)
            server = ready.get(timeout=10)
            try:
                url = f'http://127.0.0.1:{server.server_port}/production/register-trajectory'
                headers = {'Authorization': 'Bearer fixture-token', 'Content-Type': 'application/json'}
                data = json.dumps(self.body).encode()
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(Request(url, headers=headers, data=data), timeout=5)
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                register.assert_not_called()
                headers['X-BenchForge-Scope'] = 'signed-owner'
                with urlopen(Request(url, headers=headers, data=data), timeout=5) as response:
                    self.assertEqual(json.load(response), self.result)
                require_run.assert_called_once_with(self.store.repo.engine, 'sf_source')
                register.assert_called_once_with(self.store, self.config, self.body)
            finally:
                server.shutdown()
                future.result(timeout=5)
