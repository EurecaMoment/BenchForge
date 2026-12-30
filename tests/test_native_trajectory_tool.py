"""Submit the same completed jobs through the DSH tool and the scoped production service."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from database.access import AccessScope
from server import http_api
from server.operations import isaac_sim
from service_access.access_scope import TrustedAccess, access_context
from service_access.configuration import validate_providers


@unittest.skipUnless(__import__("sys").platform == "linux", "Requires Linux descriptor-based registration")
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

    def test_draft_reports_field_differences_and_retains_native_execution_guards(self):
        from capabilities.scene_library.trajectory_collection import _plan

        draft = {'task_id': 'source', 'revision': 0, 'template_id': 'custom-route',
                 'tracks': [{'camera_path': '/World/Camera'}], 'samples': [[], []],
                 'capture': {'size': 64, 'spp': 1, 'render_mode': 'hybrid'},
                 'physics': {'steps': 1, 'dt': 0.01}, 'clearance': {}}
        with self.assertRaisesRegex(ValueError, 'missing fields: tracks.*unsupported fields: track'):
            _plan({'track': [], **{k: v for k, v in draft.items() if k != 'tracks'}}, validate_only=True)
        with self.assertRaisesRegex(ValueError, 'authorized import_job_id'):
            _plan(draft)
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            _plan({**draft, 'navigation': {'template_id': 'different'}}, validate_only=True)
        with self.assertRaisesRegex(ValueError, 'nonempty template_id'):
            _plan({**draft, 'template_id': {}}, validate_only=True)
        with self.assertRaisesRegex(ValueError, 'two to 64 ordered samples'):
            _plan({**draft, 'samples': [[]]}, validate_only=True)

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

    def test_completed_checkpoint_returns_certified_frames_without_reopening_world(self):
        from capabilities.scene_library import trajectory_collection as collection

        episode_id = 'trajectory-' + '1' * 32
        track = {'camera_path': '/World/Scene/Cameras/View4'}
        plan = {'task_id': self.body['task_id'], 'revision': 0, 'tracks': [track], 'samples': [[], [], []]}
        checkpoint = self.root / 'checkpoint.json'
        checkpoint.write_text(json.dumps({'plan': {'plan': plan, 'endpoint': 'isaac'},
                                          'episodes': [{**track, 'id': episode_id, 'samples': 3}],
                                          'samples': [{}, {}, {}]}))
        frame = {'batch_id': episode_id, 'job_id': 'job', 'view_id': 'view_0',
                 'physics_tick': 8, 'rgb_path': '/service/rgb.png'}
        episode = {'id': episode_id, 'samples': 3, 'path': '/service/episode.json', 'frames': [{**frame, 'frame': {'native_camera': track['camera_path']}}]}
        with (
            access_context(self.owner),
            patch.object(collection, 'persistent_outputs', return_value=nullcontext(self.root)),
            patch.object(collection, 'A100Client') as client,
            patch.object(collection, 'NativeResources', side_effect=AssertionError('opened native world')),
            patch.object(collection, 'accepted_scenes', return_value={'scenes': [{'capture_token': 'accepted'}]}),
            patch.object(collection, 'registered_native_episodes', return_value=[episode]) as resolve,
        ):
            client.return_value.endpoint = 'isaac'
            for request in ({}, None):
                result = collection.collect_trajectories(self.store, self.config, request, 'same-batch')
                self.assertEqual(result['state'], 'SUCCEEDED')
                self.assertEqual(result['episodes'], [{**track, 'id': episode_id, 'samples': 3,
                                                      'receipt_path': episode['path'], 'frames': [{**frame,
                                                          'native_camera': track['camera_path'],
                                                          'scene_view_id': 'view_4'}]}])
            resolve.assert_called_once()
            client.return_value.submit.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'plan or endpoint changed'):
                collection.collect_trajectories(self.store, self.config, {'tracks': []}, 'same-batch')

    def test_concurrent_collection_reads_owned_checkpoint_without_advancing_it(self):
        from capabilities.scene_library import trajectory_collection as collection
        from storage.execution_lock import RunBusyError

        plan = {'tracks': [{}], 'samples': [[], [], []]}
        checkpoint = self.root / 'checkpoint.json'
        with (
            access_context(self.owner),
            patch.object(collection, 'persistent_outputs', side_effect=RunBusyError(self.root)),
            patch.object(collection, 'A100Client') as client,
        ):
            client.return_value.endpoint = 'isaac'
            accepted = collection.collect_trajectories(self.store, self.config, {}, 'same-batch')
            self.assertTrue(accepted['checkpoint_busy'])
            self.assertEqual(accepted['samples_completed'], 0)
            checkpoint.write_text(json.dumps({'plan': {'plan': plan, 'endpoint': 'isaac'},
                                              'episodes': [], 'samples': [{}]}))
            progress = collection.collect_trajectories(self.store, self.config, {}, 'same-batch')
            self.assertEqual((progress['state'], progress['samples_completed']), ('RUNNING', 1))
            self.assertEqual(progress['resume']['request_id'], 'same-batch')
            with self.assertRaisesRegex(ValueError, 'plan or endpoint changed'):
                collection.collect_trajectories(self.store, self.config, {'tracks': []}, 'same-batch')
            client.return_value.submit.assert_not_called()

    def test_trajectory_resume_request_envelopes_share_one_identity(self):
        for action in ({'action': 'collect_trajectories'},
                       {'action': 'invoke', 'feature_id': 'benchforge.collect_trajectories'}):
            args = {**action, 'request': {'request_id': 'same-batch'}}
            with (patch('pipelines.scene_production.service.create_store', return_value=self.store),
                  patch('capabilities.scene_library.trajectory_collection.collect_trajectories',
                        return_value={'state': 'RUNNING'}) as collect):
                isaac_sim(args, self.root, self.config)
                collect.assert_called_once_with(self.store, self.config, {}, 'same-batch')
                self.assertEqual(args['request'], {'request_id': 'same-batch'})
                with self.assertRaisesRegex(ValueError, 'Conflicting'):
                    isaac_sim({**args, 'request_id': 'different'}, self.root, self.config)
                collect.assert_called_once()

    def test_launch_options_do_not_change_trajectory_identity(self):
        from capabilities.scene_library.trajectory_collection import _submission, _resume_plan

        draft = {'task_id': 'scene', 'revision': 0, 'tracks': [{'camera_path': '/World/Cam'}]}
        (self.root / 'draft.json').write_text(json.dumps(draft))
        plan = {**draft, 'import_job_id': 'a'*32}
        ledger = {'plan': {'plan': plan, 'endpoint': 'native'}}
        request = {'plan_path': 'draft.json', 'task_id': 'scene', 'revision': 0, 'import_job_id': 'a'*32}
        for data in (plan, request):
            for flag in (True, False):
                body = {**data, 'background': flag}
                value, background = _submission(body)
                self.assertIs(background, flag)
                self.assertEqual(_resume_plan(self.root, value, ledger, 'original', 'native'), plan)
                self.assertIn('background', body)
        for bad in ({'revision': 1}, {'revision': False}, {'task_id': 'other'},
                    {'import_job_id': 'b'*32}, {'samples': []}):
            with self.assertRaises(ValueError):
                _resume_plan(self.root, {**request, **bad}, ledger, 'original', 'native')
        with self.assertRaisesRegex(ValueError, 'boolean'):
            _submission({**plan, 'background': 'false'})

    def test_compatible_trajectory_reuses_the_same_owned_checkpoint(self):
        from capabilities.scene_library.trajectory_collection import _checkpoint_directory, _compatible_request

        root = self.root / 'retained'
        imported = '8' * 32
        endpoint = 'daemon'
        plan = {'import_job_id': imported, 'tracks': [{'camera_path': '/World/Cam'}],
                'physics': {'steps': 5, 'dt': 0.01}, 'capture': {'size': 640}}
        checkpoint = _checkpoint_directory(root, 'workspace-owner', 'original') / 'checkpoint.json'
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps({'plan': {'endpoint': endpoint, 'plan': plan}}))
        (root / 'worlds').mkdir()
        (root / 'worlds' / (imported + '.json')).write_text(json.dumps({'key': 'original'}))
        args = (root, self.root, plan, 'another-group', 'workspace-owner', endpoint)
        self.assertEqual(_compatible_request(*args), ('original', plan))
        changed = {**plan, 'physics': {'steps': 6, 'dt': 0.01}}
        self.assertEqual(_compatible_request(*args[:2], changed, *args[3:]), ('another-group', changed))
        self.assertEqual(_compatible_request(*args[:4], 'another-owner', endpoint), ('another-group', plan))

    def test_navigation_preview_derives_route_and_checks_camera_before_native_import(self):
        from capabilities.scene_library import trajectory_collection as collection
        from storage.files import write_json

        actor, camera = '/World/Scene/Objects/cart', '/World/Scene/Cameras/View0'
        task = {'task_id': self.body['task_id'], 'revision': 0}
        request = {'validate_only': True, 'navigation_preview': {**task, 'body_path': actor, 'category': 'post'}}
        program = self.root / 'program.json'
        evidence = self.root / 'capture/evidence.json'
        write_json(program, {'scene_id': 'hall', 'cameras': [{'id': 'view_0'}], 'rooms': [
            {'id': 'room', 'bounds': {'center': [2, 0, 1.5], 'size': [10, 5, 3]}}]})
        write_json(evidence, {'entities': {
            'cart': {'id': 'cart', 'dynamic': True, 'size': [.2, .2, .5],
                     'world_transform': [[0, 0, .25, 1]],
                     'world_aabb': {'min': [-.1, -.1, 0], 'max': [.1, .1, .5]}},
            'post': {'id': 'post', 'dynamic': False, 'label': 'post', 'current_center': [4.3, 0, .25],
                     'world_aabb': {'min': [4.25, -.05, 0], 'max': [4.35, .05, .5]}}}})
        scene = {'source_directory': str(self.root), 'artifacts': [str(program), str(evidence)]}
        with (access_context(self.owner), patch.object(collection, 'A100Client') as client,
              patch('capabilities.scene_library.acceptance.accepted_scene_source',
                    return_value=(scene, None, None)) as source):
            preview = collection.collect_trajectories(self.store, self.config, request, None)
            source.assert_called_once_with(self.store, task['task_id'], 0,
                                           required_operations=('execute', 'register', 'replay'))
            self.assertFalse(preview['physical_route_certified'])
            self.assertEqual(preview['navigation']['actions'], ['east'] * 8 + ['STOP'])
            self.assertEqual(preview['samples_total'], 10)
            discover = {'validate_only': True, 'navigation_preview': {**task, 'discover': True}}
            route = collection.collect_trajectories(self.store, self.config, discover, None)
            self.assertEqual(route['navigation'], preview['navigation'])
            self.assertEqual(route['navigation_plan']['tracks'][0]['body_path'], '/World/Scene/Scene/Objects/cart')
            self.assertFalse(route['physical_route_certified'])
            covered = [route['body_path'], route['navigation']['category']]
            query = {'template_id': 'C77-T01', 'discover': True,
                     'candidates': [{**task, 'exclude_targets': [covered]}, task]}
            selected = collection.collect_trajectories(self.store, self.config,
                {'validate_only': True, 'navigation_preview': query}, None)
            self.assertEqual(selected['checked_before_match'][0]['rejected']['already_covered'], 1)
            self.assertEqual(selected['navigation'], route['navigation'])
            second = {**task, 'task_id': task['task_id'] + '-second'}
            cursor = {**query, 'candidates': [task, second], 'offset': 1}
            advanced = collection.collect_trajectories(self.store, self.config,
                {'validate_only': True, 'navigation_preview': cursor}, None)
            self.assertEqual(advanced['task_id'], second['task_id'])
            self.assertEqual(len(advanced['checked_before_match']), 1)
            with self.assertRaisesRegex(ValueError, 'offset'):
                collection.collect_trajectories(self.store, self.config,
                    {'validate_only': True, 'navigation_preview': {**cursor, 'offset': True}}, None)
            query['candidates'][0]['exclude_targets'] = ['malformed']
            with self.assertRaisesRegex(ValueError, 'exclude_targets'):
                collection.collect_trajectories(self.store, self.config,
                    {'validate_only': True, 'navigation_preview': query}, None)
            discover['navigation_preview'] = route['discovery']['next_preview']
            exhausted = collection.collect_trajectories(self.store, self.config, discover, None)
            self.assertEqual(exhausted['eligible'], 1)
            self.assertEqual(exhausted['state'], 'BLOCKED')
            self.assertNotIn('navigation_plan', exhausted)
            with self.assertRaisesRegex(ValueError, 'offset'):
                collection.collect_trajectories(self.store, self.config,
                    {'validate_only': True, 'navigation_preview': {**task, 'discover': True, 'offset': True}}, None)
            from storage.operation_outputs import operation_outputs
            from storage.files import safe_path

            draft = {**request['navigation_preview'], 'camera_path': camera, 'camera_offset_m': [0, 0, 1]}
            args = {'action': 'collect_trajectories',
                    'request': {'validate_only': True, 'navigation_preview': draft}}
            with (patch('pipelines.scene_production.service.create_store', return_value=self.store),
                  operation_outputs(self.root, 'route-preview', scoped=True) as stage):
                prepared = isaac_sim(args, stage, self.config)
            batch = {'template_id': 'C77-T02', 'discover': True, 'batch_size': 2,
                     'candidates': [task, task, second]}
            with (patch('pipelines.scene_production.service.create_store', return_value=self.store),
                  operation_outputs(self.root, 'batch-preview', scoped=True) as stage):
                actions = isaac_sim({'action': 'collect_trajectories', 'request': {
                    'validate_only': True, 'navigation_preview': batch}}, stage, self.config)
            routes = actions['launch']['request']['routes']
            from capabilities.scene_library.navigation_batch import read_batch
            from capabilities.scene_library.prepared_trajectory_batch import prepare_trajectory_batch
            compact = actions['launch_all']
            self.assertEqual(actions['dispatch']['worlds'], 2)
            self.assertEqual([r['task_id'] for r in actions['checked']], [task['task_id'], second['task_id']])
            # One direct dispatch discovers, stages and starts both routes before
            # the workspace can see the staged plans. Replanning reuses each key.
            context = {'session_id': self.owner.scope.session_id}
            ids = {row['request_id'] for row in routes}

            def imported(args, directory, config, *, capture_store):
                self.assertEqual(args['action'], 'open_scene')
                return {'job': {'job_id': 'a' * 32, 'state': 'SUCCEEDED',
                                'result': {'session_id': 'world', 'path': '/World/Scene'}}}

            def launch(store, config, plan, request_id):
                self.assertEqual(plan['import_job_id'], 'a' * 32)
                self.assertTrue(plan['background'])
                self.assertEqual(plan['navigation']['template_id'], batch['template_id'])
                return {'state': 'RUNNING', 'action': 'collect_trajectories', 'request_id': request_id}

            direct = {'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
                      '_dsh_context': context, 'request': {'navigation_preview': batch}}
            with (patch('pipelines.scene_production.service.create_store', return_value=self.store),
                  patch('capabilities.scene_library.prepared_trajectory_batch.execute', side_effect=imported),
                  patch('capabilities.scene_library.prepared_trajectory_batch.collect_trajectories',
                        side_effect=launch) as submitted,
                  operation_outputs(self.root, 'batch-dispatch', scoped=True) as stage):
                launched = isaac_sim(direct, stage, self.config)
                self.assertEqual(launched['state'], 'RUNNING')
                self.assertEqual(submitted.call_count, 2)
                self.assertEqual({row['request_id'] for row in launched['routes']}, ids)
            selected = read_batch(launched['collect_all']['request']['navigation_batch_path'])
            self.assertEqual({row['request_id'] for row in selected['routes']}, ids)
            self.assertTrue(all('batch-dispatch' in row['plan_path'] for row in selected['routes']))
            with (patch('capabilities.scene_library.prepared_trajectory_batch.execute') as native,
                  operation_outputs(self.root, 'batch-empty', scoped=True) as stage):
                excluded = {**batch, 'candidates': [{**task, 'exclude_targets': [covered]}]}
                blocked = prepare_trajectory_batch(self.store, self.config, stage,
                    {**direct, 'request': {'navigation_preview': excluded}})
                native.assert_not_called()
                self.assertEqual(blocked['state'], 'BLOCKED')
            self.assertEqual(actions['dispatch']['launch'], 'launch_all')
            self.assertEqual(actions['dispatch']['resume'], 'collect_all')
            with patch('capabilities.scene_library.navigation_batch._route',
                       return_value=({'state': 'RUNNING'}, None)):
                from capabilities.scene_library.navigation_batch import collect_batch
                pending = collect_batch(self.store, self.config, self.root, compact['request'])
            self.assertEqual(pending['collect'], actions['collect_all'])
            self.assertEqual(actions['collect_all']['request'], compact['request'])
            self.assertEqual(read_batch(compact['request']['navigation_batch_path'])['routes'], routes)
            compact = {**compact, '_dsh_context': {'session_id': self.owner.scope.session_id}}
            with patch('capabilities.scene_library.prepared_trajectory_batch._prepare_route',
                       return_value={'state': 'RUNNING'}) as prepare:
                prepared_batch = prepare_trajectory_batch(self.store, self.config, self.root, compact)
            self.assertEqual(prepared_batch['state'], 'RUNNING')
            self.assertCountEqual([call.args[-1] for call in prepare.call_args_list], routes)
            from storage.execution_lock import RunBusyError

            def competing(store, config, directory, root, context, route, **kwargs):
                if route == routes[0]:
                    raise RunBusyError(self.root)
                return {'request_id': route['request_id'], 'state': 'RUNNING'}

            with patch('capabilities.scene_library.prepared_trajectory_batch._prepare_route',
                       side_effect=competing):
                busy = prepare_trajectory_batch(self.store, self.config, self.root, compact)
                self.assertEqual(busy['preparation_pending'], 1)
                self.assertEqual(busy['launch_all'], actions['launch_all'])
                self.assertEqual(busy['collect_all'], actions['collect_all'])
                self.assertEqual(busy['routes'][1]['request_id'], routes[1]['request_id'])
            other = TrustedAccess(AccessScope('host', 'other', 'ws', 'owner', 1, 1), str(self.root))
            with access_context(other), self.assertRaises(PermissionError):
                read_batch(compact['request']['navigation_batch_path'])
            self.assertEqual(len(routes), 2)
            self.assertEqual(actions['collect']['request']['navigation_batch']['routes'], routes)
            self.assertEqual(len({row['request_id'] for row in routes}), 2)
            for row in routes:
                plan_file = safe_path(self.root, row['plan_path'], must_exist=True)
                frozen = json.loads(plan_file.read_text())
                self.assertEqual(frozen['navigation']['template_id'], batch['template_id'])
                collection._plan(frozen, validate_only=True)
            route, = prepared['launch']['request']['routes']
            self.assertEqual(route['request_id'], prepared['collect']['request_id'])
            plan_file = safe_path(self.root, route['plan_path'], must_exist=True)
            generated = json.loads(plan_file.read_bytes())
            self.assertEqual(generated['navigation'], preview['navigation'])
            self.assertEqual(len(generated['samples']), 10)
            self.assertTrue(all(len(row) == 1 and row[0]['path'] == camera for row in generated['samples']))
            self.assertNotIn('s3_collection', prepared)
            for tid, reason in [('C77-T02', 'image_goal_stop_replay'), ('C77-T03', 'recall_action_receipt')]:
                gap = collection.collect_trajectories(self.store, self.config,
                    {'validate_only': True, 'navigation_preview': {'template_id': tid}}, None)
                self.assertEqual(gap['state'], 'BLOCKED')
                self.assertIn(reason, gap['missing'])
                self.assertNotIn('navigation', gap)
            plan = {**task, 'navigation': preview['navigation'], 'physics': preview['physics'],
                    'tracks': [{'camera_path': camera, 'body_path': actor}],
                    'samples': [[{'path': camera, 'translation': [i * .5, 0, 1]}] for i in range(10)],
                    'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                    'clearance': {'parked_paths': [], 'camera_radius_m': .05, 'margin_m': .05}}
            saved = self.root / 'route.json'
            write_json(saved, plan)
            check = {'validate_only': True, 'plan_path': saved.name}
            audit = collection.collect_trajectories(self.store, self.config, check, None)
            self.assertEqual(audit['navigation_shortest_path'], 8)
            self.assertFalse(audit['physical_route_certified'])
            plan['samples'][-1][0]['translation'] = [4.3, 0, .25]
            write_json(saved, plan)
            with self.assertRaisesRegex(ValueError, 'intersects'):
                collection.collect_trajectories(self.store, self.config, check, None)
            source.side_effect = PermissionError('unavailable')
            with self.assertRaises(PermissionError):
                collection.collect_trajectories(self.store, self.config, request, None)
            client.assert_not_called()

    def test_navigation_recovery_requires_scoped_actions_and_explicit_stop(self):
        from capabilities.scene_library import trajectory_collection as collection

        identifier = 'trajectory-' + '2' * 32
        payload = {'task_id': self.body['task_id'], 'revision': 0, 'native_episode_id': identifier,
                   'category': 'post', 'action_sample_ends': [2, 3]}
        request = {'replay_navigation': payload}
        commands = [{'command_linear_velocity_world_m_s': velocity}
                    for velocity in ([.5, 0, 0], [.15, 0, 0], [0, 0, 0])]
        episode = {'id': identifier, 'succeeded': True, 'samples': 4, 'motion_subject': '/World/Scene/Objects/cart',
                   'action': 'physx_interaction', 'executed_body_commands': commands,
                   'executed_body_motion': commands[:-1],
                   'frames': [{'batch_id': identifier, 'job_id': str(i), 'view_id': 'view_0'} for i in range(4)]}
        with (access_context(self.owner), patch.object(collection, 'A100Client') as client,
              patch('capabilities.scene_library.navigation_evidence.accepted_scenes',
                    return_value={'scenes': [{'native_episodes': [episode]}]}) as authorize):
            recovered = collection.collect_trajectories(self.store, self.config, request, None)
            self.assertEqual(recovered['navigation_source']['navigation']['actions'], ['east', 'STOP'])
            self.assertEqual(recovered['state'], 'REGISTERED')
            self.assertNotIn('s3_collection', recovered)
            commands[-1]['command_linear_velocity_world_m_s'] = [.1, 0, 0]
            with self.assertRaisesRegex(ValueError, 'STOP'):
                collection.collect_trajectories(self.store, self.config, request, None)
            episode['action'] = 'record_trajectory'
            with self.assertRaisesRegex(ValueError, 'measured body'):
                collection.collect_trajectories(self.store, self.config, request, None)
            authorize.side_effect = PermissionError('owner')
            with self.assertRaises(PermissionError):
                collection.collect_trajectories(self.store, self.config, request, None)
            client.assert_not_called()

    def test_single_checkpoint_uses_original_goal_and_requires_history(self):
        from capabilities.scene_library import trajectory_collection, navigation_evidence

        track = {'id': 'trajectory-' + 'a' * 32, 'frames': [], 'action_sample_ends': [1, 2]}
        source = {'task_id': 'scene', 'revision': 1, 'navigation': {'category': 'desk'}}
        ledger = {'plan': {'plan': source}, 'samples': [], 'episodes': [track]}
        legacy = trajectory_collection._progress('old', ledger, 2, 'SUCCEEDED')
        self.assertEqual(legacy['navigation_source'], source)
        category = {'parameters': {}, 'provenance': {'native_episode_id': track['id'], 'derivation': {}}}
        with (patch.object(navigation_evidence, 'accepted_scenes', return_value={'scenes': [{}]}),
              patch.object(navigation_evidence, 'replay_candidate', return_value=category),
              patch('capabilities.dataset_authoring.scene_navigation_goals.goal_candidate') as goal):
            source['navigation']['template_id'] = 'C77-T03'
            history = trajectory_collection._progress('first', ledger, 2, 'SUCCEEDED')
            navigation_evidence.publish_navigation(self.store, self.root, history)
            self.assertNotIn('s3_collection', history)
            self.assertEqual(history['history_source']['native_episode_id'], track['id'])
            goal.assert_not_called()
            source['navigation']['template_id'] = 'C77-T02'
            result = trajectory_collection._progress('image', ledger, 2, 'SUCCEEDED')
            goal.return_value = ({'template_id': 'C77-T02'}, None)
            navigation_evidence.publish_navigation(self.store, self.root, result)
            self.assertEqual(result['s3_collection']['template_id'], 'C77-T02')
            self.assertEqual(goal.call_args.args[0], 'C77-T02')
            self.assertEqual(source['navigation']['template_id'], 'C77-T02')
            goal.side_effect = ValueError('missing target')
            failed = trajectory_collection._progress('image', ledger, 2, 'SUCCEEDED')
            navigation_evidence.publish_navigation(self.store, self.root, failed)
            self.assertEqual(failed['s3_collection']['state'], 'BLOCKED')
            self.assertEqual(failed['s3_collection']['candidates'], 0)

    def test_navigation_batch_waits_for_history_and_reuses_exact_prior(self):
        from capabilities.scene_library import navigation_batch

        track = {'id': 'trajectory-' + 'a' * 32, 'action_sample_ends': [1, 2]}
        source = {'navigation': {'category': 'post'}}
        registered = {'state': 'SUCCEEDED', 'episodes': [track], 'navigation_source': source}
        query = {'template_id': 'C77-T03', 'routes': [{'request_id': 'first', 'plan_path': 'first.json'}]}
        with (access_context(self.owner),
              patch.object(navigation_batch, 'collect_trajectories', return_value={'state': 'RUNNING'}) as collect,
              patch.object(navigation_batch, 'navigation_candidate') as replay):
            pending = navigation_batch.collect_batch(self.store, self.config, self.root, query)
            self.assertEqual(pending['collect']['request']['navigation_batch'], query)
            self.assertNotIn('launch', pending)
            replay.assert_not_called()
            collect.return_value = registered
            history = navigation_batch.collect_batch(self.store, self.config, self.root, query)
            self.assertEqual(history['state'], 'HISTORY_REGISTERED')
            self.assertNotIn('s3_collection', history)
            follow = history['collect']['request']['navigation_batch']
            route, = follow['routes']
            self.assertNotEqual(route['request_id'], 'first')
            self.assertEqual(route['prior']['native_episode_id'], track['id'])
            self.assertEqual(route['prior']['action_sample_ends'], [1, 2])
            self.assertEqual(route['request_id'], history['launch']['request']['routes'][0]['request_id'])
            replay.side_effect = PermissionError('denied')
            denied = navigation_batch.collect_batch(self.store, self.config, self.root, follow)
            self.assertEqual(denied['state'], 'BLOCKED')
            self.assertNotIn('s3_collection', denied)

    def test_navigation_batch_keeps_independent_candidates_and_reports_repeats(self):
        from capabilities.scene_library import navigation_batch

        query = {'template_id': 'C77-T01', 'routes': [
            {'request_id': name, 'plan_path': name+'.json'} for name in ('a', 'b', 'c')]}

        def resume(store, config, template, route, directory):
            key = route['request_id']
            grid = {'actor_path': 'cart', 'category': 'sign' if key == 'c' else 'marker'}
            row = {'row_id': key, 'provenance': {'task_id': 'fixture', 'revision': 0,
                                                'derivation': {'native_navigation': grid}}}
            return {'state': 'candidate'}, row

        with access_context(self.owner), patch.object(navigation_batch, '_route', side_effect=resume):
            result = navigation_batch.collect_batch(self.store, self.config, self.root, query)
            self.assertEqual(result['state'], 'PARTIAL')
            self.assertEqual(result['s3_collection']['candidates'], 2)
            self.assertEqual(result['routes'][1]['state'], 'duplicate_navigation')
            rows = Path(result['s3_collection']['evidence']).read_text().splitlines()
            self.assertEqual([json.loads(row)['row_id'] for row in rows], ['a', 'c'])
            def mixed(store, config, template, route, directory):
                if route['request_id'] == 'c':
                    return {'state': 'RUNNING'}, None
                return resume(store, config, template, route, directory)
            with patch.object(navigation_batch, '_route', side_effect=mixed):
                pending = navigation_batch.collect_batch(self.store, self.config, self.root, query)
            self.assertEqual(pending['state'], 'RUNNING')
            self.assertEqual(pending['collect']['request']['navigation_batch'], query)
            self.assertEqual(pending['s3_collection']['candidates'], 1)

    def test_navigation_publication_requires_complete_registration_and_verified_owner(self):
        from capabilities.scene_library.navigation_evidence import publish_navigation
        from capabilities.scene_library.trajectory_collection import _progress

        plan = {'task_id': self.body['task_id'], 'revision': 0, 'navigation': {'category': 'post', 'budget': 10, 'actions': ['east'] * 8 + ['STOP']}}
        ledger = {'samples': [], 'episodes': [], 'plan': {'plan': plan}}
        pending = _progress('route', ledger, 10, 'RUNNING')
        self.assertNotIn('navigation_source', pending)
        ledger['episodes'] = [{'id': 'trajectory-' + '1'*32, 'frames': [], 'body_path': '/World/Scene/Objects/cart'}]
        complete = _progress('route', ledger, 10, 'SUCCEEDED')
        with patch('capabilities.scene_library.navigation_evidence.accepted_scenes',
                   side_effect=PermissionError('unavailable')):
            with self.assertRaises(PermissionError):
                publish_navigation(self.store, self.root, complete)
        self.assertFalse((self.root / 'navigation-candidate.jsonl').exists())

    def _accepted_inventory(self, *ids):
        (self.root / 'program.json').write_text(json.dumps({
            'objects': [{'id': name, 'dynamic': True} for name in ids] + [{'id': 'wall'}]}))
        capture = self.root / 'capture'
        capture.mkdir(exist_ok=True)
        entities = {'wall': {'world_aabb': {'min': [4, 4, 0], 'max': [5, 5, 2]}}}
        for n, name in enumerate(ids):
            x = 2 * n - 1
            entities[name] = {'world_aabb': {'min': [x-.3, 1.6, 0], 'max': [x+.3, 2.4, 1]},
                              'world_transform': [[1,0,0,x], [0,1,0,2], [0,0,1,.5], [0,0,0,1]]}
        (capture / 'evidence.json').write_text(json.dumps({'entities': entities}))
        scene = {'source_directory': str(self.root)}
        return patch('capabilities.scene_library.trajectory_inventory.accepted_scene_source',
                     return_value=(scene, None, None))

    def test_rejected_camera_routes_only_suggest_selected_authorized_static_scenes(self):
        from capabilities.scene_library import trajectory_inventory as inventory
        from capabilities.scene_library import trajectory_collection as collection

        camera = '/World/Scene/Cameras/View0'
        plan = {'task_id': 'sf_a.scene0', 'revision': 0, 'tracks': [{'camera_path': camera}],
                'physics': {'steps': 8, 'dt': .02}, 'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                'samples': [[{'path': camera, 'translation': [x, 0, 2]}] for x in (-1., 1.)],
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': 0., 'parked_paths': [],
                              'static_obstacles': []}}
        folder = self.root / 'accepted'
        (folder / 'capture').mkdir(parents=True)
        (folder / 'capture/evidence.json').write_text('{}')
        program = folder / 'program.json'
        program.write_text('{"objects":[],"cameras":[{}]}')
        pins = {('sf_denied.scene0', 2), ('sf_ok.scene0', 1)}
        def authorized(store, task, revision, *, required_operations):
            self.assertEqual(set(required_operations), {'execute', 'register', 'replay'})
            if task != 'sf_ok.scene0':
                raise PermissionError('unauthorized')
            return {'source_directory': str(folder)}, None, None
        drafts = {'r1': plan, 'mounted': {**plan, 'mount_job_id': 'old'}}
        with patch.object(inventory, 'selected_scene_pins', return_value=pins), \
                patch.object(inventory, 'accepted_scene_source', side_effect=authorized), \
                patch.object(inventory, '_frozen_native_clearance') as sweep:
            self.assertEqual(inventory.camera_alternatives(self.store, self.owner, drafts),
                             [{'request_id': 'r1', 'task_id': 'sf_ok.scene0', 'revision': 1,
                               'tracks': [{'camera_path': camera}]}])
            self.assertEqual(plan['task_id'], 'sf_a.scene0')
            invalid = {**plan, 'clearance': {**plan['clearance'], 'margin_m': -.08}}
            suggestion, = inventory.camera_alternatives(self.store, self.owner, {'retry': invalid})
            self.assertEqual(suggestion['margin_m'], .08)
            self.assertEqual(sweep.call_args.args[1]['clearance']['margin_m'], .08)
            self.assertEqual(invalid['clearance']['margin_m'], -.08)
            with self.assertRaisesRegex(ValueError, 'nonnegative'):
                collection._plan(invalid, validate_only=True)
            body = '/World/Objects/mobile'
            combined = {**plan, 'tracks': [{'camera_path': camera, 'body_path': body}]}
            suggestion, = inventory.camera_alternatives(self.store, self.owner, {'r': combined})
            self.assertEqual(suggestion['tracks'], plan['tracks'])
            self.assertIn('body_path', combined['tracks'][0])
            combined['samples'] = [sample + [{'path': body, 'translation': [i, 0, 1]}]
                                   for i, sample in enumerate(plan['samples'])]
            self.assertEqual(inventory.camera_alternatives(self.store, self.owner, {'r': combined}), [])
            sweep.reset_mock()
            sweep.side_effect = ValueError('collision')
            self.assertEqual(inventory.camera_alternatives(self.store, self.owner, drafts), [])
            self.assertEqual(sweep.call_count, 1)
            program.write_text('{"objects":[{"dynamic":true}],"cameras":[{}]}')
            self.assertEqual(inventory.camera_alternatives(self.store, self.owner, drafts), [])
            self.assertEqual(sweep.call_count, 1)

    def test_batch_preview_and_launch_share_confined_plan_paths(self):
        from capabilities.scene_library import prepared_trajectory_batch as batch
        from capabilities.scene_library import trajectory_collection as collection

        camera = '/World/Scene/Camera'
        plan = {'task_id': 'sf_source.scene0', 'revision': 0,
                'tracks': [{'camera_path': camera}], 'physics': {'steps': 8, 'dt': .02},
                'samples': [[{'path': camera, 'translation': [x, 0, 2]}] for x in (-1., 0., 1.)],
                'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': 0., 'parked_paths': [],
                              'static_obstacles': []}}
        file = self.root / 'camera.json'
        file.write_text(json.dumps(plan))
        link = self.root / 'linked.json'
        link.symlink_to(file)
        routes = [{'request_id': f'route-{i}', 'plan_path': path} for i, path in enumerate(
            [str(file), file.name, str(link), '../camera.json', str(self.root.parent / 'outside.json')])]
        args = {'_dsh_context': {'session_id': self.owner.scope.session_id},
                'request': {'routes': routes, 'validate_only': True}}
        with access_context(self.owner), self._accepted_inventory(), patch.object(batch, 'execute') as native, \
                patch.object(collection, 'A100Client') as client:
            result = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual(result['state'], 'PARTIAL')
            self.assertEqual(result['launch']['request']['routes'], routes[:2])
            native.assert_not_called()
            client.assert_not_called()
            native.return_value = {'job': {'state': 'RUNNING', 'job_id': 'test'}}
            args['request'] = {'routes': routes}
            launched = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual([r['state'] for r in launched['routes']], ['PREPARING'] * 2 + ['BLOCKED'] * 3)
            self.assertEqual(native.call_count, 4)
            self.assertFalse((self.root / 'bound').exists())

        with access_context(self.owner), self._accepted_inventory('cart', 'crate') as source, \
                patch.object(batch, 'execute') as native:
            args['request'] = {'routes': routes[:2]}
            blocked = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            source.assert_called_once_with(self.store, plan['task_id'], plan['revision'],
                                           required_operations=('execute', 'register', 'replay'))
            native.assert_not_called()
            for row in blocked['routes']:
                self.assertEqual(row['state'], 'BLOCKED')
                self.assertRegex(row['issue'], 'cart.*0.5.*crate.*0.5')
            plan['clearance']['parked_paths'] = [
                {'path': '/World/Scene/Objects/' + name, 'radius_m': .5} for name in ('cart', 'crate')]
            file.write_text(json.dumps(plan))
            args['request']['validate_only'] = True
            preview = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual(preview['ready'], 2)
            evidence = self.root / 'capture' / 'evidence.json'
            contents = json.loads(evidence.read_text())
            contents['entities']['wall']['world_aabb'] = {'min': [-2, 1, 0], 'max': [0, 2, 1]}
            evidence.write_text(json.dumps(contents))
            rejected = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual(rejected['ready'], 0)
            self.assertIn('overlaps static obstacle wall', rejected['routes'][0]['issue'])
            source.side_effect = PermissionError('Scene grant expired')
            denied = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual(denied['ready'], 0)
            native.assert_not_called()

    def test_revised_route_preflight_reuses_no_bound_world_and_offers_stable_retry(self):
        from capabilities.scene_library import prepared_trajectory_batch as batch

        original = {'task_id': 'sf_source.scene0', 'revision': 0, 'samples': [1], 'import_job_id': 'a' * 32}
        bound = self.root / 'bound' / 'x.plan.json'
        bound.parent.mkdir()
        bound.write_text(json.dumps(original))
        revised = {'task_id': original['task_id'], 'revision': 0, 'samples': [2]}
        (self.root / 'a.json').write_text(json.dumps(revised))
        route = {'plan_path': 'a.json', 'request_id': 'x'}
        args = {'_dsh_context': {'session_id': self.owner.scope.session_id}, 'request': {'routes': [route]}}
        with access_context(self.owner), patch.object(batch, 'inventory_check'), patch.object(batch, '_plan'), \
                patch.object(batch, 'execute') as native, patch.object(batch, 'collect_trajectories', return_value={}):
            first = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            args['request']['validate_only'] = True
            preview = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual(first['launch_revised'], preview['launch_revised'])
            self.assertEqual(preview['ready'], 0)
            self.assertEqual(first['routes'][0]['changed_fields'], ['samples'])
            retry, = first['launch_revised']['request']['routes']
            self.assertNotEqual(retry['request_id'], route['request_id'])
            self.assertTrue(retry['fresh_world'])
            self.assertEqual(json.loads(bound.read_text()), original)
            self.assertIsNone(batch._bound_change(self.root, route, {**revised, 'samples':[1]}))
            native.assert_not_called()

    def test_same_world_is_detected_before_import_and_recovery_keeps_original_plan(self):
        from capabilities.scene_library import prepared_trajectory_batch as batch

        paths = ['a.json', 'b.json']
        plan = {'task_id': 'source', 'revision': 2, 'import_job_id': 'a' * 32}
        for path in paths:
            (self.root / path).write_text(json.dumps(plan))
        routes = [{'request_id': p[0], 'plan_path': p} for p in paths]
        args = {'_dsh_context': {'session_id': self.owner.scope.session_id}, 'request': {'routes': routes}}
        with access_context(self.owner), patch.object(batch, 'execute') as native, \
                patch.object(batch, 'collect_trajectories') as collect, patch.object(batch, '_plan'), \
                patch.object(batch, 'inventory_check'):
            blocked = batch.prepare_trajectory_batch(self.store, self.config, self.root, args)
            self.assertEqual([v['code'] for v in blocked['routes']], ['shared_import'] * 2)
            native.assert_not_called()
            collect.assert_not_called()
            single = {**args, 'request': {'routes': routes[:1]}}
            collect.return_value = {'state': 'RUNNING'}
            batch.prepare_trajectory_batch(self.store, self.config, self.root, single)
            self.assertEqual(collect.call_args.args[2], {**plan, 'background': True})
            native.assert_not_called()
            native.return_value = {'job': {'state': 'RUNNING', 'job_id': 'pending'}}
            restart = {**args, 'request': blocked['launch_independent']['request']}
            prepared = batch.prepare_trajectory_batch(self.store, self.config, self.root, restart)
            self.assertEqual(prepared['preparation_pending'], 2)
            for path in paths:
                self.assertEqual(json.loads((self.root / path).read_text()), plan)

    def test_camera_handoff_references_only_completed_camera_recordings(self):
        from capabilities.scene_library.trajectory_collection import _progress

        plan = {'task_id': 'scene', 'revision': 0, 'tracks': [{'camera_path': '/Camera'}]}
        ledger = {'plan': {'plan': plan}, 'episodes': [{'id': 'a'}, {'id': 'b'}], 'samples': [1, 2]}
        self.assertNotIn('camera_collection', _progress('route', ledger, 2, 'RUNNING'))
        self.assertEqual(_progress('route', ledger, 2, 'SUCCEEDED')['camera_collection'],
                         {'task_id': 'scene', 'revision': 0, 'native_episode_ids': ['a', 'b']})
        plan['tracks'][0]['body_path'] = '/Body'
        self.assertNotIn('camera_collection', _progress('route', ledger, 2, 'SUCCEEDED'))

    def test_trajectory_preflight_requires_no_native_import_and_reports_all_nearby_conflicts(self):
        from capabilities.scene_library import trajectory_collection as collection

        camera = '/World/Scene/Camera'
        plan = {'task_id': 'sf_source.scene0', 'revision': 0,
                'tracks': [{'camera_path': camera}], 'physics': {'steps': 8, 'dt': .02},
                'samples': [[{'path': camera, 'translation': [x, 0, 2]}] for x in (-1., 0., 1.)],
                'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': 0., 'parked_paths': [],
                              'static_obstacles': []}}
        file = self.root / 'route.json'
        file.write_text(json.dumps(plan))
        request = {'plan_path': file.name, 'validate_only': True}
        with access_context(self.owner), self._accepted_inventory(), patch.object(collection, 'A100Client') as client:
            result = collection.collect_trajectories(self.store, self.config, request, None)
            self.assertTrue(result['preflight_only'])
            self.assertEqual((result['state'], result['samples_total']), ('NATIVE_CLEARANCE_PENDING', 3))
            parked_path = '/World/Scene/Objects/reference'
            for record, error in [(parked_path, r'parked_paths\[0\].*radius_m'),
                                  ({'path': parked_path, 'radius_m': 0}, r'parked_paths\[0\].radius_m'),
                                  ({'path': 'relative', 'radius_m': 1}, r'parked_paths\[0\].path')]:
                plan['clearance']['parked_paths'] = [record]
                file.write_text(json.dumps(plan))
                with self.assertRaisesRegex(ValueError, error):
                    collection.collect_trajectories(self.store, self.config, request, None)
            plan['clearance']['parked_paths'] = [{'path': parked_path, 'radius_m': .4}]
            file.write_text(json.dumps(plan))
            result = collection.collect_trajectories(self.store, self.config, request, None)
            self.assertEqual(result['state'], 'NATIVE_CLEARANCE_PENDING')
            plan['clearance']['parked_paths'] = []
            plan['clearance']['static_obstacles'] = [
                {'id': 'start', 'center': [-1., 0.], 'half_extents': [.1, .1]},
                {'id': 'finish', 'center': [1., 0.], 'half_extents': [.1, .1]},
            ]
            file.write_text(json.dumps(plan))
            with self.assertRaisesRegex(ValueError, 'finish.*start'):
                collection.collect_trajectories(self.store, self.config, request, None)
            client.assert_not_called()

    def test_body_only_collection_runs_formal_world_clearance_before_native_steps(self):
        from capabilities.scene_library import trajectory_collection as collection
        from storage.files import write_json

        body = '/World/Scene/Objects/cup'
        identity = {'task_id': self.body['task_id'], 'revision': 0, 'capture_token': 'accepted'}
        plan = {'task_id': identity['task_id'], 'revision': 0, 'import_job_id': '1' * 32,
                'tracks': [{'body_path': body}], 'samples': [[], []], 'physics': {'steps': 1, 'dt': .01},
                'capture': {'size': 64, 'spp': 1, 'render_mode': 'hybrid', 'indices': []},
                'clearance': {'bounds': {'x': [-4., 4.], 'y': [-3., 3.]}, 'margin_m': .01,
                              'camera_radius_m': 0., 'body_radius_m': .3, 'parked_paths': [],
                              'static_obstacles': []}}
        source = self.root / 'scene'
        write_json(source / 'program.json', {'objects': [{'id': 'cup', 'dynamic': True}, {'id': 'wall'}]})
        write_json(source / 'capture/evidence.json', {'entities': {
            'cup': {'world_aabb': {'min': [-.1, -.1, .9], 'max': [.1, .1, 1.1]},
                    'world_transform': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1], [0, 0, 0, 1]]},
            'wall': {'world_aabb': {'min': [1.8, -.1, 0], 'max': [2., .1, 3.]}}}})
        save = self.root / 'checkpoint' / 'checkpoint.json'
        scene = {**identity, 'source_directory': str(source)}
        with (
            access_context(self.owner),
            patch.object(collection, 'A100Client') as client,
            patch.object(collection, 'persistent_outputs', return_value=nullcontext(save.parent)),
            patch.object(collection, 'NativeJobs'),
            patch.object(collection, 'NativeResources'),
            patch.object(collection, '_source', return_value=(None, None, identity)),
            patch.object(collection, '_requests'),
            patch.object(collection, '_owned_job', return_value=(Mock(), {})),
            patch.object(collection, 'document', return_value={'result': {'session_id': 'native', 'path': '/World/Scene'}}),
            patch.object(collection, 'verify_import'),
            patch.object(collection, 'accepted_scenes', return_value={'scenes': [scene]}),
            patch.object(collection, '_advance', return_value={'state': 'RUNNING'}) as advance,
        ):
            client.return_value.endpoint = 'fixture'
            self.assertEqual(collection.collect_trajectories(self.store, self.config, plan, 'body-only')['state'], 'RUNNING')
            ledger = json.loads(save.read_bytes())
            self.assertEqual(ledger['validated_tracks'], {'cameras': [], 'bodies': [body]})
            self.assertFalse(ledger['imu_requested'])
            self.assertEqual(ledger['native_clearance']['authority'], 'accepted-native-world-bounds')
            advance.assert_called_once()
            save.unlink()
            plan['samples'][1].append({'path': body, 'translation': [3., 0., 1.]})
            with self.assertRaisesRegex(ValueError, 'body swept corridor hits static obstacle wall'):
                collection.collect_trajectories(self.store, self.config, plan, 'unsafe-body')
            advance.assert_called_once()

    def test_stationary_mounted_sensor_sampling_checks_accepted_body_without_swept_route(self):
        from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
        from capabilities.scene_library import trajectory_collection as collection
        from storage.files import write_json

        source = self.root / 'stationary-sensor-scene'
        (source / 'capture').mkdir(parents=True)
        write_json(source / 'program.json', {'objects': [{'id': 'carrier', 'dynamic': True}]})
        write_json(source / 'capture/evidence.json', {'entities': {'carrier': {}}})
        plan = {'tracks': [{'body_path': '/World/Scene/Objects/carrier',
                           'camera_path': '/World/Scene/Objects/carrier/Camera'}],
                'sensor_mount_contract': MOUNT_CONTRACT, 'samples': [[], [], []]}
        with patch('capabilities.scene_library.trajectory_preflight.audit_trajectory_clearance') as route_audit:
            clearance = collection._frozen_native_clearance({'source_directory': str(source)}, plan, '/World/Scene/')
            self.assertEqual(clearance['authority'], 'accepted-native-unedited-sensor-observations')
            self.assertFalse(clearance['physical_route_certified'])
            route_audit.assert_not_called()
            plan['tracks'][0]['body_path'] = '/World/Scene/Objects/unknown'
            with self.assertRaisesRegex(ValueError, 'accepted movable native body'):
                collection._frozen_native_clearance({'source_directory': str(source)}, plan, '/World/Scene/')
            route_audit.assert_not_called()

    def test_continuous_native_clearance_uses_oriented_wall(self):
        from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance

        camera = '/World/Scene/Cameras/view_0'
        plan = {'tracks': [{'camera_path': camera}],
                'samples': [[{'path': camera, 'translation': [-.9, .4, 1.]}],
                            [{'path': camera, 'translation': [-.4, .9, 1.]}]],
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'body_radius_m': 0., 'camera_radius_m': .05,
                              'parked_paths': [], 'static_obstacles': []}}
        axis = 2 ** -.5
        wall = {'id': 'wall', 'center': [0., 0., 1.], 'half_extents': [2., .1, 1.],
                'axes': [[axis, axis, 0.], [-axis, axis, 0.], [0., 0., 1.]]}
        axis_aligned = {'id': 'wall', 'center': wall['center'], 'half_extents': [2.1 * axis, 2.1 * axis, 1.]}
        with self.assertRaisesRegex(ValueError, 'hits static obstacle wall'):
            audit_trajectory_clearance(plan, native_obstacles=[axis_aligned])
        report = audit_trajectory_clearance(plan, native_obstacles=[wall])
        self.assertGreater(report['minimum_static_clearance_m'], .7)

        plan['samples'][1][0]['translation'] = [.9, -.4, 1.]
        with self.assertRaisesRegex(ValueError, 'between samples'):
            audit_trajectory_clearance(plan, native_obstacles=[wall])

    def test_continuous_native_clearance_uses_height_and_inherits_fixed_poses(self):
        from capabilities.scene_library.trajectory_clearance import audit_trajectory_clearance

        camera = '/World/Scene/Camera'
        plan = {'tracks': [{'camera_path': camera}],
                'samples': [[], [{'path': camera, 'translation': [2., 0., 5.]}]],
                'clearance': {'bounds': {'x': [-3., 3.], 'y': [-3., 3.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': 0.,
                              'parked_paths': [], 'static_obstacles': []}}
        car = {'id': 'parked_car', 'center': [0., 0., .6], 'half_extents': [.1, .4, .6]}
        safe = audit_trajectory_clearance(plan, native_obstacles=[car],
                                          initial_poses={camera: [-2., 0., 5.]})
        self.assertGreater(safe['minimum_static_clearance_m'], 3.)
        plan['samples'][1][0]['translation'][2] = .5
        with self.assertRaisesRegex(ValueError, 'swept corridor.*parked_car'):
            audit_trajectory_clearance(plan, native_obstacles=[car], initial_poses={camera: [-2., 0., .5]})

    def test_event_collection_stream_orders_capture_before_next_native_tick(self):
        from capabilities.scene_library import trajectory_collection as collection
        from google.protobuf.json_format import ParseDict
        from capabilities.isaac_sim.grpc.native_pb2 import Job

        subject = '/World/Scene/Objects/cup'
        camera = '/World/Scene/Cameras/View1'
        observations = [{'role': role, 'channels': ['rgb']} for role in ('before', 'event', 'after')]
        event = {'kind': 'body_displacement', 'subject_path': subject, 'threshold_m': .1,
                 'minimum_duration_ticks': 1, 'window': {'before_ticks': 1, 'after_ticks': 2},
                 'observations': observations}
        plan = {'import_job_id': '1' * 32, 'task_id': self.body['task_id'], 'revision': 0,
                'tracks': [{'body_path': subject, 'camera_path': camera}], 'samples': [[], [], [], [], []],
                'event': event, 'physics': {'steps': 1, 'dt': .01},
                'capture': {'size': 64, 'spp': 1, 'render_mode': 'hybrid'}}
        world = 'native-session'
        tick, calls, jobs = 0, [], {}
        positions = [0., .01, .21, .22, .23]

        def submit(identity, payload):
            nonlocal tick
            operation = payload['extension']['operation']
            if operation == 'physics.step':
                tick += 1
            calls.append((operation, tick))
            job_id = f'{len(calls):032x}'
            result = {'session_id': world, 'physics_tick': tick, 'dt': .01, 'steps': 1,
                      'bodies': [{'prim_path': subject, 'position_world_m': [positions[tick - 1], 0, 0]}]}
            jobs[job_id] = ParseDict({'job_id': job_id, 'request_id': identity,
                                     'operation': 'extension.' + operation, 'state': 'SUCCEEDED',
                                     'result': result}, Job())
            return jobs[job_id]

        destination = self.root / 'batch'
        client = SimpleNamespace(endpoint='fixture', get=jobs.__getitem__)
        episode = {'id': 'fixture', 'path': '/private/episode.json', 'samples': 5, 'frames': []}
        ledger = {'samples': [], 'episodes': []}
        with (
            access_context(self.owner),
            patch.object(collection, 'persistent_outputs', return_value=nullcontext(destination)),
            patch.object(collection, 'DurableTasks', return_value=SimpleNamespace(submit=submit)),
            patch.object(collection, '_registration', return_value=nullcontext(())),
            patch.object(collection, '_register_episode', return_value=episode) as register,
        ):
            result = collection._advance(self.store, self.config, plan, 'event', self.root, Mock(),
                                         Mock(), client, world, [camera], [subject],
                                         destination / 'checkpoint.json', ledger)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertEqual([number for operation, number in calls if operation == 'scene.capture'], [1, 2, 3, 5])
        for index, (operation, number) in enumerate(calls):
            if operation == 'scene.capture':
                self.assertEqual(calls[index - 1], ('physics.step', number))
        self.assertEqual(register.call_args.args[-1]['event'], event)
        self.assertEqual([row['tick'] for row in ledger['event_timeline']], [1, 2, 3, 4, 5])

    def test_trajectory_sensor_policy_preserves_native_request_shape_on_resume(self):
        from capabilities.scene_library import trajectory_collection as collection
        from google.protobuf.json_format import ParseDict
        from capabilities.isaac_sim.grpc.native_pb2 import Job

        body = '/World/Scene/Objects/cup'
        plan = {'import_job_id': '1' * 32, 'task_id': self.body['task_id'], 'revision': 0,
                'tracks': [{'body_path': body}], 'samples': [[], []],
                'physics': {'steps': 1, 'dt': .01},
                'capture': {'size': 64, 'spp': 1, 'render_mode': 'hybrid', 'indices': []}}
        for index, policy in enumerate(({}, {'imu_requested': False}, {'imu_requested': True})):
            with self.subTest(policy=policy):
                submitted = []
                def submit(identity, payload):
                    submitted.append(payload['extension'])
                    return ParseDict({'job_id': f'{len(submitted):032x}', 'request_id': identity,
                                      'operation': 'extension.' + payload['extension']['operation'],
                                      'state': 'SUCCEEDED', 'result': {}}, Job())
                directory = self.root / str(index) / 'batch'
                ledger = {'samples': [], 'episodes': [], **policy}
                episode = {'id': 'episode', 'path': '/private/episode.json', 'samples': 2, 'frames': []}
                with (
                    access_context(self.owner),
                    patch.object(collection, 'persistent_outputs', return_value=nullcontext(directory)),
                    patch.object(collection, 'DurableTasks', return_value=SimpleNamespace(submit=submit)),
                    patch.object(collection, '_registration', return_value=nullcontext(())),
                    patch.object(collection, '_register_episode', return_value=episode),
                ):
                    result = collection._advance(self.store, self.config, plan, str(index), directory,
                                                 Mock(), Mock(), SimpleNamespace(endpoint='fixture'),
                                                 'world', [], [body], directory / 'checkpoint.json', ledger)
                self.assertEqual(result['state'], 'SUCCEEDED')
                self.assertEqual(len(submitted), 4)
                expected = policy.get('imu_requested', True)
                for row in submitted:
                    self.assertEqual(row['arguments'].get('imu', False), expected)

    def test_background_acceptance_binds_import_before_returning(self):
        from capabilities.scene_library import trajectory_collection as collection

        plan = {'import_job_id': '1' * 32, 'task_id': self.body['task_id'], 'revision': 0,
                'tracks': [{}], 'samples': [[], [], []]}
        checkpoint = self.root / 'batch' / 'checkpoint.json'
        ledger = {'samples': [], 'episodes': []}

        def submit(key):
            return collection._advance(self.store, self.config, plan, key, self.root,
                                       None, None, None, 'world', [], [], checkpoint, ledger,
                                       submit_only=True)

        with access_context(self.owner):
            result = submit('initial')
            self.assertEqual((result['state'], result['samples_completed']), ('RUNNING', 0))
            self.assertEqual(result['resume']['request_id'], 'initial')
            self.assertEqual(submit('initial'), result)
            with self.assertRaisesRegex(ValueError, "belongs to request_id='initial'"):
                submit('other')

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


class TrajectoryRenderBoundaryTests(unittest.TestCase):
    def test_batch_reference_bodies_are_explicit_native_observation_targets(self):
        from capabilities.scene_library.trajectory_collection import _plan

        camera = '/World/Scene/Cameras/Main'
        first, second = '/World/Scene/Objects/A', '/World/Scene/Objects/B'
        plan = {'task_id': 'sf_fixture.scene0', 'revision': 0,
                'tracks': [{'camera_path': camera, 'body_path': first, 'reference_body_paths': [second]}],
                'samples': [[], []], 'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                'physics': {'steps': 8, 'dt': .02},
                'clearance': {'bounds': {'x': [-4., 4.], 'y': [-4., 4.]}, 'margin_m': .05,
                              'camera_radius_m': .05, 'body_radius_m': .2,
                              'parked_paths': [{'path': second, 'radius_m': .2}], 'static_obstacles': []}}
        self.assertEqual(_plan(plan, validate_only=True), ([camera], [first, second]))
        plan['tracks'][0]['reference_body_paths'] = [first]
        with self.assertRaisesRegex(ValueError, 'distinct absolute native prim paths'):
            _plan(plan, validate_only=True)
        del plan['tracks'][0]['reference_body_paths']
        self.assertEqual(_plan(plan, validate_only=True), ([camera], [first]))

    def test_render_values_match_the_uint32_native_wire_fields(self):
        from capabilities.scene_library.trajectory_collection import _plan

        camera = '/World/Scene/Cameras/Main'
        plan = {
            'task_id': 'sf_fixture.scene0', 'revision': 0,
            'tracks': [{'camera_path': camera}],
            'samples': [[{'path': camera, 'translation': [0., 0., 2.]}] for _ in range(2)],
            'capture': {'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
            'physics': {'steps': 8, 'dt': .02},
            'clearance': {'bounds': {'x': [-4., 4.], 'y': [-4., 4.]}, 'margin_m': .05,
                          'camera_radius_m': .05, 'body_radius_m': 0.,
                          'parked_paths': [], 'static_obstacles': []}}
        for field in ('size', 'spp'):
            for value in (1, 2**32 - 1):
                with self.subTest(field=field, value=value):
                    _plan({**plan, 'capture': {**plan['capture'], field: value}},
                          validate_only=True)
            for value in (0, -1, 2**32, True, 1.0):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'uint32'):
                    _plan({**plan, 'capture': {**plan['capture'], field: value}},
                          validate_only=True)


def test_batch_preview_fills_unused_capacity_with_distinct_authorized_targets(tmp_path):
    from unittest.mock import patch
    from capabilities.scene_library import navigation_batch as batch

    def discover(store, config, request, key):
        query = request['navigation_preview']
        candidate, = query['candidates']
        assert candidate['exclude_targets'] == [['actor', 'old']]
        offset = query['offset']
        if offset >= 2:
            return {'checked': []}
        return {'task_id': candidate['task_id'], 'revision': 0, 'body_path': 'actor',
                'navigation': {'category': ['one', 'two'][offset]}, 'navigation_plan': {}}

    def publish(store, folder, preview):
        route = {'request_id': folder.name, 'plan_path': str(folder / 'plan.json')}
        return {**preview, 'launch': {'request': {'routes': [route]}}}

    scene = {'task_id': 's', 'revision': 0, 'exclude_targets': [['actor', 'old']]}
    query = {'candidates': [scene, scene], 'template_id': 'C77-T01', 'batch_size': 4, 'discover': True}
    with patch.object(batch, 'collect_trajectories', discover), patch.object(batch, 'publish_navigation', publish):
        result = batch.preview_batch(None, {}, tmp_path, query)
        assert len(result['launch']['request']['routes']) == 2
        assert [row['navigation']['category'] for row in result['checked']] == ['one', 'two']
        query['candidates'] = [scene, {**scene, 'task_id': 'other'}]
        result = batch.preview_batch(None, {}, tmp_path, query)
        assert [row['task_id'] for row in result['checked']] == ['s', 'other', 's', 'other']
        assert len({row['request_id'] for row in result['checked']}) == 4
