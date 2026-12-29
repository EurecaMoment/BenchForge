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
        self.seed = {'template_id': 'C15-T01', 'row_id': 'seed', 'split': 'dev',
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
        self.seed['split'] = 'test'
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
