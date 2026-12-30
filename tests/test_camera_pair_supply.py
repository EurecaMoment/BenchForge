"""S3 can reuse certified segments while leaving submitted observations intact."""
import hashlib
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from PIL import Image

from storage.artifacts import rows, write
from tests import test_retained_collection as retained


class CameraPairSupplyTests(TestCase):
    def setUp(self):
        fixture = self.fixture = retained.RetainedCollectionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.environment['inputs']['selections'] = [{'template_ids': ['C15-T01'], 'count': 3}]
        identifier = 'trajectory-' + 'b' * 32
        path = fixture.scene / 'episode.json'
        frames, samples = [], []
        for step in range(1, 4):
            rgb = fixture.scene / f'view_{step}.png'
            Image.new('RGB', (4, 4), (step * 50, 0, 0)).save(rgb)
            job = f'job-{step}'
            frames.append({'batch_id': identifier, 'job_id': job, 'view_id': 'view_0',
                           'rgb_path': str(rgb), 'receipt_path': str(path), 'size': rgb.stat().st_size,
                           'sha256': hashlib.sha256(rgb.read_bytes()).hexdigest()})
            pose = np.eye(4)
            pose[0, 3] = step
            samples.append({'step': step, 'jobs': {'sensor_capture': job},
                            'frame': {'camera_world': pose.tolist()}})
        write(path, {'schema': 'benchforge.registered-native-trajectory/v1', 'trajectory': samples})
        self.episode = {'id': identifier, 'frames': frames, 'action': 'record_trajectory', 'succeeded': True,
                        'samples': 3, 'dt': .1, 'first_step': 1, 'last_step': 3, 'path': str(path),
                        'version': [path.stat().st_size, path.stat().st_mtime_ns]}
        self.seed = {'template_id': 'C15-T01', 'row_id': 'seed',
                     'provenance': {**fixture.scene_ref, 'kind': 'simulation', 'native_episode_id': identifier,
                                    'retained_frames': frames[:2]}}
        service = patch('capabilities.scene_library.acceptance.registered_native_episodes',
                        return_value=[self.episode])
        self.lookup = service.start()
        self.addCleanup(service.stop)

    def test_fills_missing_pairs_and_frozen_replay_is_idempotent(self):
        result = self.fixture.collect([self.seed])
        self.assertEqual(result['state'], 'completed', result.get('issues'))
        self.assertEqual(result['additional_camera_pairs'], 2)
        ledger = list(rows(result['evidence']))
        self.assertEqual(ledger[0]['row_id'], 'seed')
        self.assertEqual(len(set(result['collected_observations'])), 3)
        replay = self.fixture.collect(ledger)
        self.assertEqual(replay['collected_observations'], result['collected_observations'])
        self.assertNotIn('additional_camera_pairs', replay)

    def test_cannot_use_denied_frames_or_unverified_original(self):
        self.lookup.side_effect = [[self.episode], PermissionError('denied')]
        self.assertEqual(self.fixture.collect([self.seed])['items'], 1)
        self.lookup.side_effect = None
        self.assertEqual(self.fixture.collect([self.seed])['items'], 3)
        self.seed['provenance']['native_episode_id'] = 'trajectory-' + 'f' * 32
        self.assertEqual(self.fixture.collect([self.seed])['items'], 0)

    def test_candidate_budget_and_malformed_extra_rgb(self):
        self.fixture.environment['_candidate_pool'] = {'lane': 'primary', 'primary_candidates': 2}
        self.assertEqual(self.fixture.collect([self.seed])['items'], 2)
        self.fixture.environment.pop('_candidate_pool')
        self.episode['frames'][2]['sha256'] = '0' * 64
        self.assertEqual(self.fixture.collect([self.seed])['items'], 1)

    def test_index_only_media_must_match_exact_native_order(self):
        self.seed['media'] = [
            {'role': 'trajectory_rgb', 'frame': role, 'batch_id': ref['batch_id'],
             'job_id': ref['job_id'], 'view_id': ref['view_id']}
            for role, ref in zip(('before', 'after'), self.seed['provenance']['retained_frames'])]
        self.assertEqual(self.fixture.collect([self.seed])['items'], 3)
        self.seed['media'][0]['job_id'] = 'job-3'
        self.assertEqual(self.fixture.collect([self.seed])['items'], 0)

    def test_ambiguous_camera_pairs_do_not_hide_shortfall(self):
        from storage.artifacts import read

        path = self.fixture.scene / 'episode.json'
        episode = read(path)
        pose = episode['trajectory'][-1]['frame']['camera_world']
        pose[0][:2], pose[1][:2] = [0, -1], [1, 0]
        write(path, episode)
        self.episode['version'] = [path.stat().st_size, path.stat().st_mtime_ns]
        result = self.fixture.collect([self.seed])
        self.assertEqual(result['shortfall'], {'C15-T01': 2})
        self.assertEqual(result['items'], 1)

    def test_native_question_replays_motion_and_rejects_wrong_kind(self):
        from capabilities.dataset_authoring.fixed_temporal import Trajectory, PROGRAMS
        from capabilities.dataset_authoring.native_questions import draft_native_question
        from capabilities.task_catalog.benchmark import all_templates
        from storage.artifacts import read

        templates = {item['id']: item for item in all_templates()}
        receipt = {'source_directory': str(self.fixture.scene), 'artifacts': [str(self.fixture.source)], 'native_episodes': [self.episode]}
        request = {'native_question': True, 'evidence_row_id': 'seed', 'provenance': self.seed['provenance'],
                   'media': [f['rgb_path'] for f in self.episode['frames'][:2]]}
        base = self.fixture.workspace
        pure = dict(request)
        draft_native_question(pure, templates['C15-T01'], base, receipt)
        self.assertEqual(PROGRAMS['C15-T01'](Trajectory(pure, receipt), pure['parameters']), {'label': 'right'})
        self.assertEqual(pure['parameters']['options'], pure['question_spec']['options'])
        with self.assertRaisesRegex(ValueError, 'requires yaw'):
            draft_native_question(dict(request), templates['C15-T03'], base, receipt)

        path = self.fixture.scene / 'episode.json'
        doc = read(path)
        pose = doc['trajectory'][1]['frame']['camera_world']
        pose[0][:3], pose[2][:3] = [0, 0, 1], [-1, 0, 0]
        write(path, doc)
        self.episode['version'] = [path.stat().st_size, path.stat().st_mtime_ns]
        mixed = dict(request)
        draft_native_question(mixed, templates['C15-T03'], base, receipt)
        answer = PROGRAMS['C15-T03'](Trajectory(mixed, receipt), mixed['parameters'])
        options = mixed['parameters']['options']
        self.assertEqual(options[answer['choice_id']], {'translation': 'right', 'yaw': 'turn left'})
        self.assertEqual(len(mixed['question_spec']['options']), 4)
        with self.assertRaisesRegex(ValueError, 'excludes camera rotation'):
            draft_native_question(dict(request), templates['C15-T01'], base, receipt)

    def test_incremental_episode_references_use_only_certified_pairs(self):
        from pipelines.benchmark.execution.runner import step_evidence_bindings

        fixture = self.fixture
        plan = {'assessment': True, 'steps': [{'id': 'camera', 'uses': 'collection.validate',
                                               'arguments': {'evidence_template': 'C15-T01'}}]}
        group = {**fixture.scene_ref, 'native_episode_ids': [self.episode['id'], self.episode['id']]}
        binding = {'evidence_by_step': {'camera': [group]}}
        result = step_evidence_bindings(plan, {'steps': {}}, binding, {}, fixture.workspace, None, source_policy={})
        candidates = list(rows(result['evidence_by_step']['camera']))
        self.assertEqual(len(candidates), 1)
        fixture.environment['_assessment'] = {'dataset': {'deduplication': 'Unique key: native_episode_id'}}
        receipt = fixture.collect(candidates)
        self.assertEqual(receipt['items'], 1, receipt.get('issues'))
        self.assertEqual(receipt['shortfall'], {'C15-T01': 2})
        fixture.environment.pop('_assessment')
        verified = fixture.collect(candidates)
        self.assertEqual(verified['state'], 'completed', verified.get('issues'))
        frozen = list(rows(verified['evidence']))
        self.assertEqual(len(frozen), 3)
        self.assertNotIn('camera_pair_from_episode', frozen[0])
        self.assertEqual(len(frozen[0]['provenance']['retained_frames']), 2)
        self.lookup.side_effect = [[self.episode], PermissionError('revoked'), PermissionError('revoked')]
        denied = fixture.collect(candidates)
        self.assertEqual(denied['items'], 0)
        group['retained_frames'] = self.episode['frames']
        with self.assertRaisesRegex(ValueError, 'Camera collection'):
            step_evidence_bindings(plan, {'steps': {}}, binding, {}, fixture.workspace, None, source_policy={})

    def test_body_binding_preserves_registered_frames_and_rejects_foreign_batches(self):
        from copy import deepcopy
        from pipelines.benchmark.execution.camera_pairs import body_frame_claim
        from pipelines.benchmark.execution.runner import step_evidence_bindings

        fixture = self.fixture
        plan = {'assessment': True, 'steps': [{'id': 'motion', 'uses': 'collection.validate',
                                               'arguments': {'evidence_template': 'C16-T03'}}],
                'evidence_supply': {'C16-T03': {'motion_source': 'body', 'registered_trajectory': True}}}
        episode = deepcopy(self.episode)
        episode['motion_subject'] = '/World/Objects/body'
        group = {**fixture.scene_ref, 'native_episode_ids': [episode['id']]}
        binding = {'evidence_by_step': {'motion': [group]}}
        result = step_evidence_bindings(plan, {'steps': {}}, binding, {}, fixture.workspace, None, source_policy={})
        candidate, = rows(result['evidence_by_step']['motion'])
        self.assertTrue(candidate['body_frames_from_episode'])
        receipt = {'native_episodes': [episode]}
        claim = body_frame_claim(candidate['provenance'], receipt)
        self.assertEqual([ref['job_id'] for ref in claim['retained_frames']],
                         [ref['job_id'] for ref in episode['frames']])
        episode['frames'][0]['batch_id'] = 'foreign'
        with self.assertRaises(ValueError):
            body_frame_claim(candidate['provenance'], receipt)

    def test_body_tracks_must_remain_distinct_and_identifiable_across_all_ticks(self):
        from capabilities.dataset_authoring.fixed_temporal import _tracked_positions, measured_body_paths

        def measured(path):
            return {'prim_path': path, 'position_world_m': [1, 0, 0]}

        rows = [{'bodies': [measured('/A/block'), measured('/B/cup')]} for _ in range(2)]
        self.assertEqual(measured_body_paths(rows), ['/A/block', '/B/cup'])
        self.assertEqual(len(_tracked_positions(rows, {'a': 'block', 'b': '/B/cup'})), 2)
        with self.assertRaises(ValueError):
            _tracked_positions(rows, {'a': 'block', 'b': '/A/block'})
        rows[1]['bodies'].append(measured('/B/block'))
        with self.assertRaises(ValueError):
            _tracked_positions(rows, {'a': 'block', 'b': 'cup'})
        rows[1]['bodies'].pop(0)
        self.assertEqual(measured_body_paths(rows), ['/B/cup'])
        with self.assertRaises(ValueError):
            _tracked_positions(rows, {'a': 'block', 'b': 'cup'})

    def test_trajectory_key_does_not_count_two_pairs_from_one_recording(self):
        from copy import deepcopy

        self.fixture.environment['_assessment'] = {
            'dataset': {'deduplication': 'No duplicate (scene_id, template_id, trajectory_id) tuples.'}}
        second = deepcopy(self.seed)
        second['row_id'] = 'different-pair'
        second['provenance']['retained_frames'] = self.episode['frames'][1:]
        result = self.fixture.collect([self.seed, second])
        self.assertEqual(result['items'], 1)
        self.assertEqual(result['shortfall'], {'C15-T01': 2})
        self.assertEqual(result['issues'][0]['check'], 'duplicate_observation')

    def test_inventory_is_scoped_and_discovered_frames_need_fresh_acceptance(self):
        from copy import deepcopy
        from capabilities.scene_library.acceptance import _camera_inventory

        self.fixture.environment['_assessment'] = {'dataset': {'deduplication': 'Unique key: native_episode_id'}}
        extra = deepcopy(self.episode)
        extra['id'] = 'trajectory-' + 'c' * 32
        for frame in extra['frames']:
            frame['batch_id'] = extra['id']
        root = self.fixture.scene / 'registered_trajectories'
        (root / extra['id']).mkdir(parents=True)
        self.lookup.side_effect = PermissionError('no handoff')
        self.assertEqual(_camera_inventory({'source_directory': str(self.fixture.scene)}, set()), [])
        self.lookup.side_effect = [[self.episode], [extra], PermissionError('revoked')]
        self.assertEqual(self.fixture.collect([self.seed])['items'], 1)
        self.lookup.side_effect = [[self.episode], [extra], [self.episode, extra]]
        result = self.fixture.collect([self.seed])
        self.assertEqual(result['items'], 2)
        self.assertEqual(result['additional_camera_pairs'], 1)
        self.assertEqual(result['collection']['native_episodes'], 2)

    def test_batch_recovery_respects_selected_identity(self):
        from pipelines.benchmark.execution.recovery_tasks import _collection_preview

        plan = {'evidence_supply': {'C15-T03': {'answer_program': 'c15-t03/v1'}},
                'assessment': {'dataset': {'deduplication': 'No duplicate (scene_id, template_id, trajectory_id)'}}}
        task = {'scope': {'missing': {'C15-T03': 5}}, 'completion': {}}
        _collection_preview(task, plan, {})
        self.assertIn('distinct trajectory ID', task['completion']['value'])
        self.assertIn('prepare_trajectory_batch', task['completion']['value'])
        plan['assessment']['dataset']['deduplication'] = 'No duplicate view pairs.'
        _collection_preview(task, plan, {})
        self.assertNotIn('distinct trajectory ID', task['completion']['value'])
