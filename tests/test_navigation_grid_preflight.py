"""Grid-only replay must never be mistaken for a registered physical route."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from capabilities.dataset_authoring.grid_episodes import START, REGIONS, world
from capabilities.dataset_authoring.grid_views import landmark
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.scene_library.navigation_collection import navigation_preview
from pipelines.benchmark.execution.source_collection import _preflight_declared_query


class NavigationPreflightTests(unittest.TestCase):
    def preview(self, tid, **extra):
        result = navigation_preview(None, {'template_id': tid, 'grid_preview': {'seed': 41, 'budget': 12, **extra}})
        self.assertEqual(result['state'], 'BLOCKED')
        self.assertNotIn('navigation_plan', result)
        replay = result['grid_preview']
        self.assertFalse(replay['physical_route_certified'])
        record = {'template_id': tid, 'parameters': replay['parameters'], 'row_id': 'observation-1',
                  'provenance': {'derivation': replay['derivation']}}
        episode = validate_native_episode(record, {}, interaction=True)
        self.assertEqual(episode['id'], 'observation-1')
        self.assertEqual(episode['action'], 'symbolic_interaction')
        with self.assertRaisesRegex(ValueError, 'reviewed compatible controller'):
            validate_native_episode(record, {}, interaction=True, require_physical_interaction=True)
        return record

    def test_history_and_stop(self):
        tid = 'C77-T03'
        data = world(41)
        cue = [data['objects']['decoy']['region'], data['target_region']]
        record = self.preview(tid, history_cue=cue)
        actions = record['provenance']['derivation']['actions']
        self.assertEqual(actions[0], {'action': 'recall', 'region': cue[-1]})
        self.assertEqual(actions[-1], {'action': 'STOP'})
        self.assertEqual(_preflight_declared_query(record, {'id': tid}, '.', {}), set())
        actions.pop()
        with self.assertRaisesRegex(ValueError, 'successful episode'):
            _preflight_declared_query(record, {'id': tid}, '.', {})
        with self.assertRaisesRegex(ValueError, 'Historical visits'):
            self.preview(tid, history_cue=cue[::-1])

    def test_target_reference_must_be_registered_and_match(self):
        tid = 'C77-T02'
        record = self.preview(tid)
        with TemporaryDirectory() as tmp:
            initial = Path(tmp).resolve() / 'initial.png'
            target = initial.with_name('target_reference.png')
            landmark(START).save(initial)
            landmark(REGIONS[world(41)['target_region']]).save(target)
            record.update(media=[initial.name], assets=[target.name])
            receipt = {'artifacts': [str(initial)]}
            with self.assertRaisesRegex(ValueError, 'accepted capture'):
                _preflight_declared_query(record, {'id': tid}, tmp, receipt)
            receipt['artifacts'].append(str(target))
            self.assertEqual(_preflight_declared_query(record, {'id': tid}, tmp, receipt), {initial, target})
            landmark(START).save(target)
            with self.assertRaisesRegex(ValueError, 'grid projection'):
                _preflight_declared_query(record, {'id': tid}, tmp, receipt)
