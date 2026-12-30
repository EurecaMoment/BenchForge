import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.scene_authoring.contracts.layout_identity import physical_scene
from capabilities.scene_library.inventory import label_variants, present_scene, scene_inventory
from capabilities.scene_library.inventory_probes import capture_inventory
from capabilities.scene_library.scene_library import (
    SELECTION_SCHEMA, distinct_scene_rows, distinct_selection, load_selection, operate,
)
from capabilities.scene_library.source_policy import load_policy
from pipelines.benchmark.design.scene_supply import reconcile_scene_supply


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.program = {'title': 'Desk', 'objects': [{'id': 'cup', 'kind': 'mesh', 'asset_id': 'mug'}],
                        'cameras': [{'id': 'view_0'}]}
        entity = {'world_transform': [[1, 0, 0]], 'world_aabb': {'min': [0, 0, 0], 'max': [1, 1, 1]},
                  'dynamic': True}
        self.evidence = {'entities': {'cup': entity}, 'frames': [
            {'image': 'view.png', 'objects': [{'object_id': 'cup', 'valid_for_question_generation': True}],
             'camera': {'K': [1], 'T_world_camera_usd': [1], 'position': [x, 0, 0]}, 'step_id': tick}
            for x, tick in [(0, 1), (0, 1), (1, 1), (2, 2)]]}
        self.receipt = {'evidence_versions': {'capture/evidence.json': [], 'program.json': []}}
        self.profile = scene_inventory(self.program, self.evidence, self.receipt)

    def row(self, identifier, **changes):
        return {'id': identifier, 'task_id': identifier, 'revision': 0, 'split': 'dev', 'name': 'Desk',
                'scene_group_id': identifier, 'description': 'A desk.', 'available': True,
                'production_eligible': True, 'inventory': self.profile, 'origin_session': None, **changes}

    def test_same_scene_new_camera_is_a_distinct_observation(self):
        other = dict(self.program, title='Another name', cameras=[], provenance={'run_id': 'something'})
        profile = scene_inventory(other, self.evidence, self.receipt)
        self.assertEqual(self.profile['physical_id'], profile['physical_id'])
        self.assertEqual(self.profile['synchronized_views'], 2)
        self.assertEqual(self.profile['visible_objects'], 1)
        self.assertEqual(self.profile['front_axis'], 'layer_not_frozen')
        self.assertNotIn('interaction.validated', self.profile['tags'])

    def test_appearance_asset_position_and_split_preserve_variants(self):
        base = self.row('a')
        variants = [self.row('b', split='test')]
        for i, program in enumerate([dict(self.program, lights=[{'intensity': 1}]),
                                     dict(self.program, objects=[dict(self.program['objects'][0], asset_id='other')])]):
            variants.append(self.row(str(i), inventory=scene_inventory(program, self.evidence, self.receipt)))
        self.evidence['entities']['cup']['world_transform'] = [[1, 0, 1]]
        variants.append(self.row('moved', inventory=scene_inventory(self.program, self.evidence, self.receipt)))
        self.assertEqual(len(distinct_scene_rows([base, *variants], {})), 5)
        self.assertEqual(len({physical_scene(row) for row in [base, *variants]}), 5)

    def test_no_merge_for_unverified_or_missing_partition(self):
        unknown = scene_inventory(self.program, {}, self.receipt)
        rows = [self.row('a', inventory=unknown), self.row('b', inventory=unknown),
                self.row('c', split=None), self.row('d', split=None)]
        self.assertEqual(len(distinct_scene_rows(rows, {})), len(rows))

    def test_saved_revision_is_preferred_without_expanding_access(self):
        rows = [self.row('old', created_at='9'), self.row('new', created_at='10')]
        old = [{'id': 'old', 'revision': 0}]
        self.assertEqual(distinct_selection(rows, old, {}), old)
        self.assertEqual(distinct_scene_rows(rows, {}, preferred={('old', 0)}), rows[:1])
        self.assertEqual(distinct_scene_rows(rows, {}), rows[1:])
        self.assertEqual(distinct_scene_rows(rows, {}, candidates=rows[:1]), rows[:1])
        self.assertEqual(distinct_selection(rows, old + [{'id': 'new', 'revision': 0}], {}),
                         [{'id': 'new', 'revision': 0}])

    def test_english_legacy_and_new_display_names(self):
        row = self.row('a', name='\u5316\u5b66\u5b9e\u9a8c\u5ba4', description='\u6d4b\u8bd5', inventory={})
        present_scene(row)
        self.assertEqual(row['name'], 'Chemistry Laboratory')
        self.assertTrue(row['description'].isascii())
        other = self.row('b', name=row['name'], split='train')
        label_variants([row, other])
        self.assertNotEqual(row['name'], other['name'])
        self.assertTrue(other['name'].startswith('Chemistry Laboratory'))
        self.assertNotEqual(row['description'], other['description'])

    def test_view_tags_and_alias_search(self):
        rows = [self.row('old'), self.row('new')]
        with TemporaryDirectory() as tmp, patch(
                'capabilities.scene_library.scene_library.sync_catalog', return_value={'items': rows}), patch(
                'capabilities.scene_library.scene_library.public_media', side_effect=lambda cfg, row: row):
            result = operate({}, tmp, 'session-abc', query='synchronized_multiview')
            self.assertEqual((1, 1), (result['total'], result['all']))
            self.assertEqual(operate({}, tmp, 'session-abc', query='old')['items'][0]['id'], 'old')

    def test_stale_selection_is_retained_without_switching_to_a_new_revision(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'scene-library'
            (folder / 'selections').mkdir(parents=True)
            original = [{'id': 'old', 'revision': 0}]
            path = folder / 'selections/session-abc.json'
            path.write_text(json.dumps({'schema': SELECTION_SCHEMA, 'session_id': 'session-abc',
                                        'version': 3, 'selected': original, 'allow_new_scenes': False}))
            catalog = {'items': [self.row('old', revision=1)]}
            saved = load_selection({}, folder, 'session-abc', catalog)
            self.assertEqual(saved['selected'], [])
            self.assertEqual(saved['unavailable_sources'], original)
            self.assertEqual(load_selection({}, folder, 'session-abc', catalog)['version'], 4)

    def test_capture_probes_are_bound_to_accepted_layer_and_targets(self):
        self.receipt['evidence_versions']['capture/native_geometry.usdc'] = []
        with patch('capabilities.scene_library.inventory_probes.semantic_inventory',
                   side_effect=[None, []]), patch('capabilities.scene_library.inventory_probes.motion_inventory',
                                                return_value={'state': 'no_draft'}):
            profile = capture_inventory(Path('sf_room.scene0/revision_4'), self.program, self.evidence, self.receipt)
        self.assertEqual(profile['front_axis'], 'unverified')
        self.assertEqual(profile['pull_handle'], 'no_valid_target')
        self.assertEqual(profile['multiple_bodies'], 'no_draft')

    def test_s1_explicit_target_cannot_be_satisfied_with_aliases(self):
        rows = [self.row('old'), self.row('new')]
        plan = {'selected_scenes': [{'id': row['id'], 'revision': 0} for row in rows]}
        with patch('pipelines.benchmark.design.scene_supply.read_scene_candidates', return_value=rows):
            implicit = reconcile_scene_supply(plan, None)
            explicit = reconcile_scene_supply({**plan, 'target_scene_count': 2}, None)
        self.assertEqual((implicit['verified_selected'], implicit['maximum'], implicit['required']), (1, 1, 1))
        self.assertTrue(explicit['issues'])

    def test_resolved_production_policy_keeps_local_exclusions(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'scene-library'
            folder.mkdir()
            file = Path(tmp) / 'production.json'
            file.write_text(json.dumps({'enabled': True, 'enforce_realism': True, 'excluded_tasks': ['a']}))
            (folder / 'policy.json').write_text(json.dumps({'excluded_tasks': ['b']}))
            policy = load_policy(tmp, resolved={'execution_mode': 'production', 'scene_policy_path': str(file)})
            self.assertEqual(policy['excluded_tasks'], ['a', 'b'])
