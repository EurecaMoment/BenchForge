"""S1 estimates keep audited scene observations and provisional item identities distinct."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.task_catalog.benchmark import builtin_templates
from database.access import AccessScope
from pipelines.benchmark.design.item_supply import estimate_item_supply
from service_access.access_scope import TrustedAccess, access_context


def scene(ticks):
    return {'task_id': 'scene', 'revision': 1, 'scene_group_id': 'group', 'state_fingerprint': 'state',
            'capabilities': {'views': [
                {'image': f'view_{i}.png', 'step_id': tick, 'channels': ['rgb', 'depth'],
                 'camera': {'K': [[1]], 'T_world_camera_usd': [[1]], 'position': [i, 0, 0]}}
                for i, tick in enumerate(ticks)]}}


class ItemSupplyTests(unittest.TestCase):
    def setUp(self):
        self.catalog = {row['id']: row for row in builtin_templates()}
        self.tid = 'C29-T01'
        self.plan = {'assessment': {}, 'inputs': {}, 'template_contracts': [{'id': self.tid}],
                     'selections': [{'count': 4, 'template_ids': [self.tid]}]}

    def estimate(self, scenes=(), planned=0):
        return estimate_item_supply(self.plan, self.catalog, list(scenes), planned)['per_template'][self.tid]

    def test_only_shared_tick_and_state_observations_form_groups(self):
        snapshots = [scene([1, 1, 1, 1, 1, 1]), {**scene([1, 1, 1, 1, 1, 1]), 'revision': 2}]
        row = self.estimate(snapshots)
        self.assertEqual(row['estimated_observation_groups'], 2)
        self.assertEqual(row['eligible_calibrated_layouts'], 1)
        self.assertEqual(row['certified_items'], 0)
        row = self.estimate([scene([1, 1, 2, 2])], planned=2)
        self.assertEqual(row['estimated_observation_groups'], 0)
        self.assertEqual(row['capture_requests'][0]['minimum_views_per_state'], 3)
        self.assertEqual(row['planned_new_scenes'], 2)
        self.assertIn('planned_scene_acceptance', row['missing_evidence'])
        missing_inventory = self.estimate([{**scene([]), 'capabilities': None}])
        self.assertIsNone(missing_inventory['estimated_observation_groups'])
        self.assertIn('accepted_capture_inventory', missing_inventory['missing_evidence'])

    def test_only_frozen_revisions_and_distinct_candidates_count_provisionally(self):
        with TemporaryDirectory() as workspace:
            path = Path(workspace) / 'ledger.jsonl'
            raw = {'template_id': self.tid, 'provenance': {'task_id': 'scene', 'revision': 1},
                   'question_spec': {'text': 'opaque'}, 'parameters': {}}
            outside = deepcopy(raw)
            outside['provenance']['revision'] = 2
            path.write_text('\n'.join(json.dumps(row) for row in (raw, raw, outside)), encoding='utf-8')
            self.plan['inputs']['evidence'] = path.name
            with (access_context(TrustedAccess(AccessScope('host', 'workspace', 'session', 'owner', 1, 1), workspace)),
                  patch('pipelines.benchmark.design.item_supply.candidate_identity', return_value=('task', 'public'))):
                row = self.estimate([scene([1, 1, 1])])
            self.assertEqual(row['provisional_candidate_slots'], 1)
            self.assertEqual(row['certified_items'], 0)
            self.assertEqual(row['items_without_provisional_candidate'], 3)
            self.assertEqual(row['candidate_stats'], {'identity_collisions': 1, 'unique_slots': 1,
                                                      'outside_frozen_sources': 1})
