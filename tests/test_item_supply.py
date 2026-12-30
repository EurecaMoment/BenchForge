"""S1 estimates keep audited scene observations and provisional item identities distinct."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.task_catalog.benchmark import catalog_definitions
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
        self.catalog = {row['id']: row for row in catalog_definitions()}
        self.tid = 'C29-T01'
        self.plan = {'assessment': {}, 'inputs': {}, 'template_contracts': [{'id': self.tid}],
                     'selections': [{'count': 4, 'template_ids': [self.tid]}]}

    def estimate(self, scenes=(), planned=0):
        return estimate_item_supply(self.plan, self.catalog, list(scenes), planned)['per_template'][self.tid]

    def test_only_proven_absence_prevents_planning(self):
        self.tid = 'C19-T03'
        self.plan['template_contracts'] = [{'id': self.tid}]
        self.plan['selections'][0]['template_ids'] = [self.tid]
        source = dict(scene([1]), source_directory='/accepted',
                      artifacts=['/accepted/capture/evidence.json', '/accepted/capture/scene.usdc'])
        with patch('pipelines.benchmark.design.item_supply.semantic_inventory') as inventory:
            for targets in ([], None, ['object']):
                with self.subTest(targets=targets):
                    inventory.return_value = targets
                    result = estimate_item_supply(self.plan, self.catalog, [source], 0)
                    self.assertEqual('infeasible_templates' in result, targets == [])
                    self.assertEqual(bool(result['per_template'][self.tid]['accepted_observations']), targets != [])
                    if not targets:
                        self.assertNotIn('infeasible_templates', estimate_item_supply(
                            self.plan, self.catalog, [source], 1))

    def test_motion_preflight_and_dispatch_agree_on_source_revision_and_track_count(self):
        from pipelines.benchmark.execution.recovery_tasks import _collection_preview

        tid = 'C16-T03'
        self.plan['template_contracts'] = [{'id': tid}]
        self.plan['selections'][0]['template_ids'] = [tid]
        sources = [dict(scene([1]), revision=i) for i in range(3)]
        probes = [{'state': state} for state in ('no_draft', 'unverified', 'draft_available')]
        with patch('capabilities.scene_library.body_preview.motion_inventory', side_effect=probes) as inspect:
            inventory = estimate_item_supply(self.plan, self.catalog, sources, 0)
        self.assertTrue(all(call.args[1] for call in inspect.call_args_list))
        supply = inventory['per_template'][tid]
        self.assertEqual(supply['capture_requests'][0]['scene_sources'], [{'task_id': 'scene', 'revision': 2}])
        self.assertEqual(supply['certified_items'], 0)
        self.plan.update(item_supply=inventory, steps=[{'id': 's', 'uses': 'scene.acceptance'}],
                         evidence_supply={tid: {'motion_source': 'body', 'registered_trajectory': True}})
        state = {'steps': {'s': {'result': {'scenes': [dict(row, state='accepted') for row in sources]}}}}
        task = {'scope': {'missing': {tid: 4}}, 'completion': {}}
        _collection_preview(task, self.plan, state)
        preview = task['completion']['preflight']['request']['body_preview']
        self.assertTrue(preview['references'])
        self.assertEqual([row['revision'] for row in preview['candidates']], [2, 1])
        state['steps']['s']['result']['scenes'] = [dict(sources[0], state='accepted')]
        task['completion'] = {}
        _collection_preview(task, self.plan, state)
        self.assertNotIn('preflight', task['completion'])
        self.assertIn('revise the plan', task['completion']['value'])

    def test_front_axis_inventory_shares_truth_requirements(self):
        from unittest.mock import Mock

        from capabilities.dataset_authoring.fixed_geometry import semantic_target_ids
        from pipelines.benchmark.execution.recovery_tasks import _native_geometry_fix

        capture = Mock()
        capture.entities.return_value = {'a': {'id': 'a', 'prim_path': '/a',
                                                'world_transform': [[1,0,0],[0,1,0],[0,0,1]]}}
        axis = capture.native_stage.return_value.GetPrimAtPath.return_value.GetAttribute.return_value
        for value, expected in ((None, []), ([0,0,1], []), ([1,0,0], ['a'])):
            axis.Get.return_value = value
            self.assertEqual(semantic_target_ids(capture, 'front_axis'), expected)
        dep = {'kind': 'native_scene_geometry', 'source_count': 0, 'attribute': 'front_axis'}
        self.assertIn('frontAxis', _native_geometry_fix({'dependency': dep}))
        dep['unverified'] = 1
        self.assertIn('unreadable', _native_geometry_fix({'dependency': dep}))

    def test_replan_only_on_verified_exhaustion_of_closed_inventory(self):
        from pipelines.benchmark.execution.source_collection import closed_attribute_shortage

        env = {'accepted_scenes': {'state': 'completed'}, 'inputs': {'split': 'test'}}
        gap = {'example': 3}
        dep = {'kind': 'native_scene_geometry', 'attribute': 'front_axis', 'source_count': 0, 'unverified': 0}
        rows = [{'template_id': 'example', 'dependency': dep}]
        self.assertEqual(closed_attribute_shortage(env, rows, gap), {'example': 'front_axis'})
        from pipelines.benchmark.execution.recovery_tasks import scoped_step_tasks

        step = {'id': 'observations', 'uses': 'collection.validate'}
        plan = {'inputs': env['inputs'], 'steps': [{'id': 'accepted', 'uses': 'scene.acceptance'}, step]}
        state = {'steps': {'accepted': {'result': env['accepted_scenes']}}}
        receipt = {'state': 'needs_evidence', 'issues': rows, 'shortfall': gap}
        work, = scoped_step_tasks(step, receipt, plan, state, None)
        self.assertEqual(work['completion']['tool'], 'benchforge_pipeline_plan')
        self.assertNotIn('dispatch', work)
        state['steps']['accepted']['result'] = {'state': 'needs_evidence'}
        work, = scoped_step_tasks(step, receipt, plan, state, None)
        self.assertEqual(work['operation'], 'collect_evidence')
        self.assertFalse(closed_attribute_shortage(env, rows, {}))
        self.assertFalse(closed_attribute_shortage({**env, '_partial_scene_supply': True}, rows, gap))
        for key in ('unverified', 'source_count'):
            dep[key] = 1
            self.assertFalse(closed_attribute_shortage(env, rows, gap))
            dep[key] = 0

    def test_geometry_inventory_is_scoped_to_the_accepted_revision(self):
        self.tid = 'C19-T01'
        self.plan['template_contracts'] = [{'id': self.tid}]
        self.plan['selections'][0]['template_ids'] = [self.tid]
        base = dict(scene([1]), source_directory='/accepted',
                    artifacts=['/accepted/capture/evidence.json', '/previous/capture/scene.usdc'])
        other = dict(base, revision=2, source_directory='/new',
                     artifacts=['/new/capture/evidence.json', '/new/capture/native_geometry.usdc'])
        row = self.estimate([base, other])
        self.assertEqual(row['sources_without_native_geometry'], [{'task_id': 'scene', 'revision': 1}])
        self.assertEqual([v['revision'] for v in row['accepted_observations']], [2])
        self.assertEqual(row['certified_items'], 0)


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

    def test_s1_and_replay_share_the_unique_native_target_domain(self):
        self.tid = 'C12-T01'
        self.plan['template_contracts'] = [{'id': self.tid}]
        self.plan['selections'] = [{'count': 4, 'template_ids': [self.tid]}]
        with TemporaryDirectory() as work:
            evidence = Path(work) / 'capture' / 'evidence.json'
            evidence.parent.mkdir()
            evidence.write_text(json.dumps({'entities': {
                'upper': {'kind': 'mesh'}, 'lower': {'kind': 'mesh'}}}), encoding='utf-8')
            accepted = {**scene([1, 1]), 'source_directory': work, 'artifacts': [str(evidence)]}
            report = estimate_item_supply(self.plan, self.catalog, [accepted], 0)
            self.assertEqual(report['infeasible_templates'],
                             [{'template_id': self.tid, 'parameter': 'category'}])
            self.assertEqual(report['per_template'][self.tid]['source_parameter_options']['sources'][0]['values'], [])
            self.assertNotIn('infeasible_templates', estimate_item_supply(self.plan, self.catalog, [accepted], 1))
            self.assertNotIn('infeasible_templates', estimate_item_supply(
                self.plan, self.catalog, [accepted, {**scene([]), 'revision': 3}], 0))
            evidence.write_text(json.dumps({'entities': {
                'upper': {'kind': 'mesh'}, 'lower': {'kind': 'mesh'}, 'stand': {'kind': 'box'}}}),
                encoding='utf-8')
            report = estimate_item_supply(self.plan, self.catalog, [accepted], 0)
            self.assertNotIn('infeasible_templates', report)
            self.assertEqual(report['per_template'][self.tid]['source_parameter_options']['sources'][0]['values'], ['box'])

    def test_native_referring_selectors_share_the_accepted_label_inventory(self):
        self.plan['template_contracts'] = [{'id': tid} for tid in ('C13-T01', 'C14-T01')]
        self.plan['selections'] = [{'count': 2, 'template_ids': [tid]} for tid in ('C13-T01', 'C14-T01')]
        with TemporaryDirectory() as work:
            evidence = Path(work) / 'capture' / 'evidence.json'
            evidence.parent.mkdir()
            evidence.write_text(json.dumps({'entities': {
                'left': {'label': 'chair'}, 'right': {'label': 'chair'}, 'near': {'label': 'low table'},
            }}))
            accepted = {**scene([1]), 'source_directory': work, 'artifacts': [str(evidence)]}
            report = estimate_item_supply(self.plan, self.catalog, [accepted], 0)
            for tid in ('C13-T01', 'C14-T01'):
                domain = report['per_template'][tid]['source_parameter_options']
                self.assertEqual(domain['parameter'], 'referring')
                self.assertEqual(domain['sources'][0]['values'], ['low table'])

    def test_solid_box_domain_uses_the_same_accepted_geometry_as_replay(self):
        self.tid = 'C69-T01'
        self.plan['template_contracts'] = [{'id': self.tid}]
        self.plan['selections'] = [{'count': 2, 'template_ids': [self.tid]}]
        with TemporaryDirectory() as work:
            evidence = Path(work) / 'capture' / 'evidence.json'
            evidence.parent.mkdir()
            box = {'id': 'first', 'geometry_parts': {'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]},
                   'world_transform': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                   'world_aabb': {'min': [0, 0, 0], 'max': [1, 1, 1]}}
            sphere = {'id': 'second', 'geometry_parts': {'parts': [{'shape': 'sphere'}]}}
            snapshot = {**scene([1]), 'source_directory': work, 'artifacts': [str(evidence)]}
            evidence.write_text(json.dumps({'entities': {'first': box, 'second': sphere}}))
            # Without the second object's settled transform, the inventory is incomplete.
            self.assertIsNone(self.estimate([snapshot])['source_parameter_options']['sources'][0]['values'])
            sphere['world_transform'] = box['world_transform']
            evidence.write_text(json.dumps({'entities': {'first': box, 'second': sphere}}))
            report = estimate_item_supply(self.plan, self.catalog, [snapshot], 0)
            self.assertEqual(report['infeasible_templates'], [{'template_id': self.tid, 'parameter': 'A and B'}])
            evidence.write_text(json.dumps({'entities': {'first': box, 'second': {**box, 'id': 'second'}}}))
            report = estimate_item_supply(self.plan, self.catalog, [snapshot], 0)
            self.assertNotIn('infeasible_templates', report)
            self.assertEqual(report['per_template'][self.tid]['source_parameter_options']['sources'][0]['values'],
                             ['first', 'second'])

    def test_surface_distance_supply_requires_one_nonpenetrating_pair(self):
        self.tid = 'C01-T02'
        self.plan['template_contracts'] = [{'id': self.tid}]
        self.plan['selections'] = [{'count': 2, 'template_ids': [self.tid]}]
        with TemporaryDirectory() as work:
            evidence = Path(work) / 'capture' / 'evidence.json'
            evidence.parent.mkdir()
            box = {'world_aabb': {'min': [0, 0, 0], 'max': [1, 1, 1]},
                   'world_transform': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                   'geometry_parts': {'source': 'executed_primitive_construction',
                                      'parts': [{'shape': 'box', 'rotation_deg_xyz': [0, 0, 0]}]}}
            second = deepcopy(box)
            snapshot = {**scene([1]), 'source_directory': work, 'artifacts': [str(evidence)]}
            evidence.write_text(json.dumps({'entities': {'first': box, 'second': second}}))
            report = estimate_item_supply(self.plan, self.catalog, [snapshot], 0)
            self.assertEqual(report['infeasible_templates'], [{'template_id': self.tid, 'parameter': 'A and B'}])
            second['world_aabb'] = {'min': [1, 0, 0], 'max': [2, 1, 1]}
            evidence.write_text(json.dumps({'entities': {'first': box, 'second': second}}))
            report = estimate_item_supply(self.plan, self.catalog, [snapshot], 0)
            self.assertNotIn('infeasible_templates', report)
            self.assertEqual(report['per_template'][self.tid]['source_parameter_options']['sources'][0]['values'],
                             ['first', 'second'])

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
