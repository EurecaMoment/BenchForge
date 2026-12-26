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

    def test_s3_certification_is_reused_by_s4_group_members(self):
        scene = self.scene['scene_version_id']
        spec = {'kind': 'accepted_scene_state', 'capture_token': 'verified-source-token'}
        first = self.graph.certify_observations(scene, [spec])
        self.assertEqual(self.graph.certify_observations(scene, [spec]), first)
        self.assertEqual(self.graph.capture_request(first[0])['version'], 1)
        self.group('certified', recipe={'members': [{'member_id': 'view', 'item_id': 'question'}]})
        self.graph.bind_certified_members('certified', scene, [('question', 'view', [spec], [])])
        self.assertEqual(len(self.graph.snapshot()['requests']), 1)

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
