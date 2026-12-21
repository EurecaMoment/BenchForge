"""布局请求须兼容宿主附加的运行身份，同时保持领域合同和会话隔离。"""

from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from capabilities.asset_generation.layout import start_design_request
from capabilities.asset_generation.layout import validate_layout
from database.access import AccessScope
from database.schema import request_keys
from server import http_api
from server.access_requests import authorize_request
from service_access.access_scope import TrustedAccess, access_context
from storage.scene_jobs.store import Store


import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux production filesystem and renderer")

class LayoutAccessTests(unittest.TestCase):
    def setUp(self):
        """准备真实存储提交逻辑，仅替换数据库连接与后台生成执行。"""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = object.__new__(Store)
        self.store.root = self.root
        self.store.artifact_free_reserve = 0
        self.store.default_view_render_mode = None
        self.store.lifecycle = MagicMock()
        self.store.repo = MagicMock()
        self.store.keys = request_keys
        self.connection = self.store.repo.transaction.return_value.__enter__.return_value
        self.connection.execute.return_value.mappings.return_value.first.return_value = None
        self.access = TrustedAccess(AccessScope('host', 'session-a', 'workspace-a', 'owner', 1, 1), str(self.root))
        self.request = {'request_key': 'dsh:session-a:call-layout', 'name': 'villa2f_drone_explore',
                        'description': '现代二层别墅室内斜俯视广角，黑色四旋翼无人机悬停楼梯上方',
                        'layout': {'mode': 'generate', 'prompt': 'Modern villa interior with a static drone display.',
                                   'objects': [{'object_id': 'drone', 'label': 'black quadcopter drone'},
                                               {'object_id': 'sofa', 'label': 'sofa'}]}}

    def inserted(self):
        """读取真实存储层生成的插入参数，核对持久化身份与业务意图。"""
        return [call.args[0].compile().params for call in self.connection.execute.call_args_list
                if getattr(call.args[0], 'is_insert', False)]

    def test_layout_http_accepts_host_identity_without_changing_model_input(self):
        """走实际 HTTP 授权与分派，验证两会话隔离并拒绝未知业务字段。"""
        ready, holder = Event(), {}

        def server_factory(_address, handler):
            """把测试服务绑定到随机本机端口并通知请求端。"""
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            holder['server'] = server
            ready.set()
            return server

        config = {'artifacts': str(self.root), 'operator_token': 'fixture-only', 'port': 0}
        with (
            patch('sys.argv', ['http_api', '--config', 'fixture.json']),
            patch('service_access.runtime_config.load_service_config', return_value=config),
            patch('service_access.runtime_config.apply_runtime_environment'),
            patch('storage.scene_jobs.migrate_capture.migrate_capture', return_value={}),
            patch.object(http_api, 'create_store', return_value=self.store),
            patch.object(http_api, 'coordinate'),
            patch.object(http_api, 'ThreadingHTTPServer', side_effect=server_factory),
            patch('service_access.access_scope.resolve_ticket') as resolve,
            patch('storage.plan_versions.current', return_value=None),
            patch('storage.access_identity.bind_run_scope') as bind,
            patch('storage.scene_jobs.store.lock_entity'),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(http_api.main)
            self.assertTrue(ready.wait(10))
            server = holder['server']

            def post(body):
                """发送宿主已签名的布局请求，不向业务输入暴露身份凭据。"""
                return urlopen(Request(
                    f'http://127.0.0.1:{server.server_address[1]}/layout',
                    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json',
                        'Authorization': 'Bearer fixture-only', 'X-BenchForge-Scope': 'host-fixture'},
                ), timeout=10)

            try:
                keys = []
                for name in ('a', 'b'):
                    access = TrustedAccess(AccessScope('host', f'session-{name}', f'workspace-{name}',
                                                      'owner', 1, 1), str(self.root))
                    resolve.return_value = access
                    self.connection.execute.reset_mock()
                    # 模型伪造身份也不能覆盖 HTTP 层绑定的可信会话。
                    with post({**self.request, 'layout': {**self.request['layout'], 'source_image': ''},
                               'context': {'session_id': 'forged', 'review_provider': 'sol-route',
                                                          'review_model': 'sol', 'review_effort': 'max'}}) as response:
                        result = json.load(response)
                    self.assertEqual(result['state'], 'accepted')
                    inserted = self.inserted()
                    plan = next(row['plan'] for row in inserted if 'plan' in row)
                    unit = next(row['unit'] for row in inserted if 'unit' in row)
                    keys.append(next(row['id'] for row in inserted if 'run_id' in row and 'unit' not in row))
                    self.assertEqual(plan['context']['session_id'], access.scope.session_id)
                    self.assertEqual(plan['context']['workspace_id'], access.scope.workspace_id)
                    self.assertEqual((plan['context']['review_provider'], plan['context']['review_model'],
                                      plan['context']['review_effort']), ('sol-route', 'sol', 'max'))
                    self.assertEqual(unit['run_context'], plan['context'])
                    self.assertNotIn('source_image', plan['intents'][0]['layout'])
                    self.assertEqual(set(plan['intents'][0]), {'name', 'description', 'layout'})
                    bind.assert_called_with(self.store.repo.engine, access.scope, result['run_id'])
                self.assertNotEqual(*keys)
                self.store.lifecycle.admit.reset_mock()
                with self.assertRaises(HTTPError) as denied:
                    post({**self.request, 'unexpected_layout_option': True})
                self.assertEqual(denied.exception.code, 400)
                denied.exception.close()
                self.store.lifecycle.admit.assert_not_called()
            finally:
                server.shutdown()
                future.result(timeout=10)

    def test_direct_layout_validates_context_and_preserves_operator_calls(self):
        """直调仍校验运行身份，未携带上下文的维护调用保持兼容。"""
        invalid = ({'run_id': 'forged'}, {'unexpected': 'field'}, {'session_id': 5}, 'session')
        for context in invalid:
            with self.subTest(context=context), self.assertRaises(ValueError):
                start_design_request(self.store, {**self.request, 'context': context})
        with access_context(self.access), self.assertRaises(PermissionError):
            start_design_request(self.store, {**self.request, 'context': {'session_id': 'other'}})
        self.store.lifecycle.admit.assert_not_called()
        with patch('storage.scene_jobs.store.lock_entity'):
            result = start_design_request(self.store, self.request)
        self.assertEqual(result['state'], 'accepted')
        self.assertNotIn('session_id', next(row['plan'] for row in self.inserted() if 'plan' in row)['context'])

    def test_new_layout_accepts_a_brief_for_visual_inventory(self):
        request = {key: value for key, value in self.request.items() if key != 'layout'}
        with patch('storage.scene_jobs.store.lock_entity'):
            self.assertEqual(start_design_request(self.store, request)['state'], 'accepted')
        self.store.lifecycle.admit.assert_called_once()

    def test_planned_layout_freezes_current_reviewed_scene_design(self):
        from server.scene_requests import start_layout_request

        plan_path = self.root / 'plan.json'
        design = {
            'id': 'villa', 'name': 'Drone inside a villa',
            'summary': 'Keep the camera above the two-floor lobby.',
            'hard_requirements': ['The drone has native active control.', 'Capture ten trajectories.'],
            'requirement_stages': ['S2', 'S3'],
            'physical_assumptions': ['The sofa remains fixed.'],
            'object_roles': [
                {'object_id': 'drone', 'role': 'Flight platform', 'representation': 'articulated_robot'},
                {'object_id': 'sofa', 'role': 'Static landmark'},
            ],
            'relations': [{'type': 'supported_by', 'source': 'sofa', 'target': 'ground',
                           'description': 'The sofa feet rest on the floor.'}],
        }
        plan_path.write_text(json.dumps({'assessment': {'scenes': {'designs': [design]}}}))
        request = {**self.request, 'plan_path': str(plan_path), 'scene_design_id': 'villa'}
        with (
            access_context(self.access),
            patch('pipelines.benchmark.execution.review_artifacts.current',
                  return_value={'plan': str(plan_path), 'pending': False}),
            patch('pipelines.reviews.service.gate', return_value={'can_continue': False}) as gate,
            patch('storage.scene_jobs.store.lock_entity'),
            patch('storage.access_identity.bind_run_scope'),
        ):
            with self.assertRaisesRegex(ValueError, 'review must allow continuation'):
                start_layout_request(self.store, request)
            self.store.lifecycle.admit.assert_not_called()
            gate.return_value = {'can_continue': True}
            self.assertEqual(start_layout_request(self.store, request)['state'], 'accepted')
        unit = next(row['unit'] for row in self.inserted() if 'unit' in row)
        binding = unit['intent']['scene_design']
        self.assertEqual(binding['source'], {'kind': 'scene_plan', 'path': str(plan_path), 'scene_design_id': 'villa'})
        self.assertEqual(binding['hard_requirements'], [{'index': 0, 'requirement': design['hard_requirements'][0]}])
        self.assertEqual(binding['object_roles'], design['object_roles'])

    def test_legacy_layout_resolves_the_reviewed_scene_by_name_or_id(self):
        from server.scene_requests import start_layout_request

        plan_path = self.root / 'plan.json'
        design = {
            'id': 'villa', 'name': 'Drone inside a villa', 'summary': 'Keep the lobby visible.',
            'hard_requirements': ['Keep a native flight platform.'],
            'physical_assumptions': ['The sofa remains fixed.'],
            'object_roles': [{'object_id': 'sofa', 'role': 'Static landmark'}],
            'relations': [{'type': 'supported_by', 'source': 'sofa', 'target': 'ground',
                           'description': 'The sofa feet rest on the floor.'}],
        }

        def write_plan(*designs):
            plan_path.write_text(json.dumps({'assessment': {'scenes': {'designs': designs}}}))

        write_plan(design)
        active = {'plan': str(plan_path), 'pending': False}
        with (
            access_context(self.access),
            patch('storage.plan_versions.current', return_value=active) as current,
            patch('pipelines.benchmark.execution.review_artifacts.current',
                  return_value=active),
            patch('pipelines.reviews.service.gate', return_value={'can_continue': False}) as gate,
            patch('storage.scene_jobs.store.lock_entity'),
            patch('storage.access_identity.bind_run_scope'),
        ):
            named = {**self.request, 'name': 'Drone inside a villa\uff08seed42\uff09'}
            with self.assertRaisesRegex(ValueError, 'review must allow continuation'):
                start_layout_request(self.store, named)
            self.store.lifecycle.admit.assert_not_called()
            current.assert_called_once_with(str(self.root), self.access.scope.session_id)
            gate.assert_called_once_with(str(self.root), self.access.scope.session_id, 'S1',
                                         str(plan_path), str(plan_path))
            gate.return_value = {'can_continue': True}
            for name in (named['name'], 'villa'):
                with self.subTest(name=name):
                    self.connection.execute.reset_mock()
                    start_layout_request(self.store, {**named, 'name': name})
                    unit = next(row['unit'] for row in self.inserted() if 'unit' in row)
                    self.assertEqual(unit['intent']['scene_design']['source'], {
                        'kind': 'scene_plan', 'path': str(plan_path), 'scene_design_id': 'villa',
                    })

            write_plan(design, {**design, 'id': 'other-villa'})
            self.store.lifecycle.admit.reset_mock()
            with self.assertRaisesRegex(ValueError, 'matches multiple S1 designs'):
                start_layout_request(self.store, named)
            self.store.lifecycle.admit.assert_not_called()

            self.connection.execute.reset_mock()
            gate.reset_mock()
            start_layout_request(self.store, {**named, 'name': 'Unrelated layout'})
            unit = next(row['unit'] for row in self.inserted() if 'unit' in row)
            self.assertNotIn('scene_design', unit['intent'])
            gate.assert_not_called()

    def test_layout_object_ids_are_unique_after_count_expansion(self):
        request = {'mode': 'generate', 'prompt': 'Room interior', 'objects': [
            {'object_id': 'chair', 'label': 'chair', 'count': 2},
            {'object_id': 'chair_1', 'label': 'another chair'},
        ]}
        with self.assertRaisesRegex(ValueError, 'collide after count expansion'):
            validate_layout(request)

    def test_invalid_layout_camera_is_rejected_before_admission(self):
        request = {
            'request_key': 'call-layout-camera',
            'name': 'camera validation',
            'description': 'Validate image-derived camera input.',
            'layout': {
                'mode': 'generate', 'prompt': 'A room with a table.',
                'objects': [{'object_id': 'table', 'label': 'table'}],
                'camera': {'position': [0, 0, 1]},
            },
        }
        with self.assertRaisesRegex(ValueError, 'requires position and target'):
            start_design_request(self.store, request)
        self.store.lifecycle.admit.assert_not_called()

    def test_layout_reference_is_scoped_to_the_current_session(self):
        request = {'request_key': 'call-layout', 'layout': {
            'mode': 'reference', 'design_task_id': 'sf_0123456789abcdef.scene0',
        }}
        with access_context(self.access), patch('server.access_requests.require_run') as require_run:
            authorize_request(self.store, '/layout', request)

        require_run.assert_called_once_with(self.store.repo.engine, 'sf_0123456789abcdef')
