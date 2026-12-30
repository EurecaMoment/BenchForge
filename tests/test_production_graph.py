"""Native request sharing and atomic question-group delivery regressions."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from storage.question_groups import ProductionGraph
from tests.database_fixtures import use_postgres


class ProductionGraphTests(TestCase):
    def setUp(self):
        self.url = use_postgres(self)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.graph = ProductionGraph(self.root, database_url=self.url, run_id='batch')
        self.template = self.graph.freeze_template('distance', 1, {'task_id': 'T1', 'oracle': 'distance'})
        self.scene = self.graph.register_scene('scene-a', 0, {'objects': ['chair', 'table']})

    def group(self, name, *, template=None, scene=None, recipe=None):
        return self.graph.ensure_group(name, (template or self.template)['template_version_id'],
                                       (scene or self.scene)['scene_version_id'], recipe)

    def test_lightweight_registration_preserves_probes_only_for_the_same_receipt(self):
        profile = {'schema': 'v1', 'physical_id': 'room', 'probed': True, 'front_axis': 'available'}
        baseline = {'inventory': profile}
        light = {'inventory': dict(profile, probed=False, front_axis='unverified')}
        self.graph.register_scene('room', 0, {}, capabilities=baseline, acceptance={'capture': 1})
        saved = self.graph.register_scene('room', 0, {}, capabilities=light, acceptance={'capture': 1})
        self.assertEqual(saved['capabilities'], baseline)
        changed = self.graph.register_scene('room', 0, {}, capabilities=light, acceptance={'capture': 2})
        self.assertEqual(changed['capabilities'], light)

    def test_s3_certification_is_reused_by_s4_group_members(self):
        scene = self.scene['scene_version_id']
        spec = {'kind': 'accepted_scene_state', 'capture_token': 'verified-source-token'}
        first = self.graph.certify_observations(scene, [spec])
        self.assertEqual(self.graph.certify_observations(scene, [spec]), first)
        self.assertEqual(self.graph.capture_request(first[0])['version'], 1)
        self.group('certified', recipe={'members': [{'member_id': 'view', 'item_id': 'question'}]})
        self.graph.bind_certified_members('certified', scene, [('question', 'view', [spec], [])])
        self.assertEqual(len(self.graph.snapshot()['requests']), 1)

    def test_verified_program_scene_reuses_the_same_s3_request_in_s4(self):
        from capabilities.dataset_authoring.question_group_receipts import register_collection_evidence
        from capabilities.scene_library.capability_catalog import register_program_scene
        from capabilities.scene_library.program_scenes import program_scene, program_sources
        from database.engine import engine_for
        from service_access.access_scope import TrustedAccess, access_context
        from storage.access_identity import register_session_workspace

        workspace = self.root / 'plan'
        workspace.mkdir()
        scope = register_session_workspace(
            engine_for(self.url), host_id='host', session_id='plan', owner_id='owner', root_path=workspace)
        owner = TrustedAccess(scope, str(workspace))
        spec = {'template_id': 'N23.route', 'profile_id': 'N23.route.ring.v1', 'seed': 12345, 'difficulty': 2}
        task_id, = program_sources([spec], {'N23.route': {'world_program': 'N23.route'}})
        scene = program_scene(workspace, task_id, 0)
        parameters = scene['world_parameters']
        self.assertNotIn('split', scene)
        self.assertEqual(parameters['seed'], spec['seed'])
        scene = register_program_scene(scene, owner, database_url=self.url)
        self.assertEqual(scene['inventory'], scene['capabilities']['inventory'])
        self.assertEqual(scene['scene_group_id'], scene['inventory']['physical_id'])
        self.assertIn('source.program_world', scene['inventory']['tags'])
        version = scene['scene_version_id']
        relocated = register_program_scene({**scene, 'source_directory': str(workspace / 'copy')},
                                          owner, database_url=self.url)
        self.assertEqual(relocated['scene_version_id'], version)
        self.assertEqual(scene['capabilities']['truth_domain'], 'parameterized_world')
        self.assertEqual(scene['capabilities']['views'], [])
        with self.assertRaisesRegex(ValueError, 'frozen scene'):
            register_program_scene({**scene, 'world_integrity': {'program.json': 'changed'}}, owner,
                                   database_url=self.url)
        for replacement in ({'state': 'pending'}, {'world_program': 'N23.replan'},
                            {'native_episodes': ['unverified']}, {'authority': 'local'}):
            with self.assertRaises(ValueError):
                register_program_scene({**scene, **replacement}, owner, database_url=self.url)
        with access_context(owner):
            record = {'provenance': {'task_id': scene['task_id'], 'revision': 0}, 'media': []}
            receipts = register_collection_evidence([(record, scene)], workspace, {'_run_key': 'batch'})
            self.assertEqual(receipts['deferred_scene_versions'], [])
            request, = receipts['request_ids']
            graph = ProductionGraph(workspace, run_id='batch')
            self.assertEqual(graph.scene_version(version)['snapshot']['world_parameters'], parameters)
            template = graph.freeze_template('N23.route', 1, {'world_program': 'N23.route'})
            graph.ensure_group('route', template['template_version_id'], version)
            spec = {'kind': 'accepted_scene_state', 'capture_token': scene['capture_token']}
            graph.bind_certified_members('route', version, [('item', 'member', [spec], [])])
            snapshot = graph.snapshot()
            self.assertEqual([row['request_id'] for row in snapshot['requests']], [request])

    def test_many_to_many_subscriptions_share_one_request_and_one_lease(self):
        second = self.graph.freeze_template('direction', 1, {'task_id': 'T2', 'oracle': 'direction'})
        other_scene = self.graph.register_scene('scene-b', 0, {'objects': ['sofa', 'lamp']})
        self.group('a')
        self.group('b', template=second)
        self.group('c', scene=other_scene)
        spec = {'task_id': 'scene-a', 'revision': 0, 'camera': 'front', 'size': 1024}

        def subscribe(index):
            graph = ProductionGraph(self.root, database_url=self.url, run_id='batch')
            return graph.subscribe_capture('a' if index % 2 else 'b', spec)

        with ThreadPoolExecutor(max_workers=8) as pool:
            requests = list(pool.map(subscribe, range(8)))
        self.assertEqual(len({row['request_id'] for row in requests}), 1)
        request = requests[0]
        self.assertEqual(len(self.graph.snapshot()['requests']), 1)
        self.assertEqual(len(self.graph.snapshot()['subscriptions']), 2)
        self.assertIsNotNone(self.graph.claim_capture(request['request_id'], 'worker-a'))
        self.assertIsNone(self.graph.claim_capture(request['request_id'], 'worker-b'))
        self.assertEqual(len(self.graph.snapshot()['scenes']), 2)
        self.assertEqual(len(self.graph.snapshot()['templates']), 2)

    def test_frozen_versions_and_state_revision_reject_conflicting_writers(self):
        with self.assertRaisesRegex(ValueError, 'frozen template'):
            self.graph.freeze_template('distance', 1, {'task_id': 'T1', 'oracle': 'other'})
        with self.assertRaisesRegex(ValueError, 'frozen scene'):
            self.graph.register_scene('scene-a', 0, {'objects': ['other']})
        self.group('a')
        first = self.graph.transition_group('a', 'pending_capture', expected_version=1)
        with self.assertRaisesRegex(ValueError, 'state changed'):
            self.graph.transition_group('a', 'pending_validation', expected_version=1)
        self.assertEqual(first['version'], 2)

    def test_complete_group_delivery_is_atomic_and_keeps_member_evidence_private(self):
        self.group('a', recipe={'members': [{'member_id': 'base'}, {'member_id': 'flip'}]})
        request = self.graph.subscribe_capture('a', {'task_id': 'scene-a', 'revision': 0, 'camera': 'front'})
        with self.assertRaisesRegex(ValueError, 'completed capture'):
            self.graph.bind_item('a', 'item-base', [request['request_id']], 'base')
        self.graph.record_capture(request['request_id'], 'completed', job_id='native-job', result={'passed': True})
        self.graph.bind_item('a', 'item-base', [request['request_id']], 'base', public_evidence=['front-rgb'])
        with self.assertRaisesRegex(ValueError, 'All planned'):
            self.graph.transition_group('a', 'delivered', receipt={'passed': True})
        self.assertEqual(self.graph.snapshot()['groups'][0]['state'], 'pending_solve')
        variant = self.graph.register_scene('scene-a-flip', 0, {'objects': ['table', 'chair']},
            baseline_scene_version_id=self.scene['scene_version_id'])
        flip = self.graph.subscribe_capture('a', {'camera': 'front'}, scene_version_id=variant['scene_version_id'])
        self.graph.record_capture(flip['request_id'], 'completed', job_id='native-flip', result={'passed': True})
        self.graph.bind_item('a', 'item-flip', [flip['request_id']], 'flip', public_evidence=['flip-rgb'])
        delivered = self.graph.transition_group('a', 'delivered', receipt={'passed': True})
        self.assertEqual(delivered['state'], 'delivered')
        with self.assertRaisesRegex(ValueError, 'immutable'):
            self.graph.unsubscribe_capture('a', request['request_id'])
        self.assertEqual(self.graph.snapshot()['items'][0]['public_evidence'], ['front-rgb'])

    def test_certified_cross_state_members_keep_distinct_scene_requests(self):
        variant = self.graph.register_scene('scene-a-flip', 0, {'objects': ['table', 'chair']})
        base_id, variant_id = self.scene['scene_version_id'], variant['scene_version_id']
        members = [{'item_id': 'question-1', 'member_id': 'base', 'scene_version_id': base_id},
                   {'item_id': 'question-2', 'member_id': 'changed', 'scene_version_id': variant_id}]
        recipe = {'planned_id': 'pose', 'members': members}
        self.group('cross-state', recipe=recipe)
        spec = {'kind': 'accepted_view', 'artifact': 'capture/front.png', 'capture_token': 'native'}
        bindings = [('question-1', 'base', [spec], ['base.png']),
                    ('question-2', 'changed', [spec], ['after.png'])]
        with self.assertRaisesRegex(ValueError, 'All planned'):
            self.graph.bind_certified_members('cross-state', base_id, bindings[:1])
        self.assertEqual(self.graph.snapshot()['requests'], [])
        self.graph.bind_certified_members('cross-state', base_id, bindings)
        snapshot = self.graph.snapshot()
        self.assertEqual({row['scene_version_id'] for row in snapshot['scenes']}, {base_id, variant_id})
        self.assertEqual({row['scene_version_id'] for row in snapshot['requests']}, {base_id, variant_id})
        receipt = {'passed': True, 'run_id': 'batch', 'recipe': recipe,
                   'item_ids': ['question-1', 'question-2'], 'dataset': 'dataset',
                   'delivery_receipt': 'first/delivery-receipt.json'}
        with self.assertRaisesRegex(ValueError, 'recipe'):
            self.graph.transition_group('cross-state', 'delivered', receipt={'passed': True})
        delivered = self.graph.transition_group('cross-state', 'delivered', receipt=receipt)
        self.assertEqual(delivered['state'], 'delivered')
        retry = {**receipt, 'delivery_receipt': 'retry/delivery-receipt.json'}
        self.assertEqual(self.graph.transition_group('cross-state', 'delivered', receipt=retry), delivered)
        with self.assertRaisesRegex(ValueError, 'immutable'):
            self.graph.transition_group('cross-state', 'delivered', receipt={**retry, 'dataset': 'another'})

    def test_unsubscribe_cancels_only_after_last_consumer_and_new_consumer_can_retry(self):
        self.group('a')
        self.group('b')
        spec = {'task_id': 'scene-a', 'revision': 0, 'camera': 'front'}
        request = self.graph.subscribe_capture('a', spec)
        self.graph.subscribe_capture('b', spec)
        self.assertEqual(self.graph.unsubscribe_capture('a', request['request_id'])['state'], 'pending')
        self.assertEqual(self.graph.unsubscribe_capture('b', request['request_id'])['state'], 'cancelled')
        self.assertEqual(self.graph.subscribe_capture('a', spec)['state'], 'pending')
