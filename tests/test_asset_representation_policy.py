"""Default to FastTrellis for normal visible assets; native representations are limited to explicit exceptions."""
import unittest

from pipelines.scene_production.review import reference_mesh_usage

from capabilities.scene_authoring.validation.asset_policy import check_reference_asset_substitutions
from capabilities.scene_authoring.validation.asset_policy import is_structural_geometry
from capabilities.scene_authoring.validation.asset_policy import layout_native_reason
from capabilities.scene_authoring.validation.asset_policy import layout_representation
from capabilities.scene_authoring.validation.diagnostics import SceneDiagnostics


class AssetRepresentationPolicyTests(unittest.TestCase):
    def test_static_props_and_robot_shells_default_to_trellis(self):
        for item in (
            {'label': 'chair', 'requires_articulation': False},
            {'label': 'static drone shell', 'requires_articulation': False},
            {'label': 'Unitree Go2 visual shell', 'requires_articulation': False},
            {'label': 'floor-standing water cooler', 'requires_articulation': False},
            {'label': 'road sign', 'requires_articulation': False},
        ):
            with self.subTest(label=item['label']):
                self.assertEqual(layout_representation(item)[0], 'trellis')

    def test_native_is_limited_to_fixed_structure_or_explicit_articulation(self):
        for label in ('floor', 'concrete wall panel', 'door frame', 'Stairs'):
            with self.subTest(label=label):
                self.assertEqual(layout_representation({'label': label})[0], 'native')

        self.assertEqual(layout_representation({
            'label': 'Unitree Go2', 'requires_articulation': True,
        })[0], 'native')

    def test_ordinary_object_cannot_bypass_trellis_with_native_hint(self):
        representation, reason = layout_representation({
            'label': 'office chair', 'representation': 'native',
        })

        self.assertEqual(representation, 'trellis')
        self.assertIsNotNone(reason)

    def test_prop_names_that_mention_a_surface_are_not_structural(self):
        for label in ('chair against wall', 'ceiling fan', 'wall art', 'floor lamp',
                      'floor-standing water cooler', 'road sign'):
            with self.subTest(label=label):
                reason = layout_native_reason(label)
                self.assertIsNone(reason)
                self.assertFalse(is_structural_geometry({
                    'id': 'prop', 'label': label, 'size': [0.5, 0.5, 1.2], 'dynamic': False,
                }))

    def test_structural_geometry_requires_architecture_label_or_tag(self):
        self.assertTrue(is_structural_geometry({
            'id': 'floor_slab_main', 'label': 'slab', 'size': [4, 5, 0.2], 'dynamic': False,
        }))
        self.assertTrue(is_structural_geometry({
            'id': 'part_1', 'label': 'part', 'tags': ['architectural_structure'],
            'size': [4, 5, 0.2], 'dynamic': False,
        }))


    def test_reference_props_report_replaced_and_unavailable_meshes(self):
        objects = [
            {'id': 'basin_near', 'kind': 'composite'},
            {'id': 'basin_far', 'kind': 'composite'},
            {'id': 'near_tree', 'kind': 'composite', 'metadata': {'reference_object_id': 'tree'}},
            {'id': 'lawn', 'kind': 'box'},
            {'id': 'bin', 'kind': 'mesh', 'asset_id': 'asset_1111111111111111'},
        ]
        basin_asset = 'asset_eeeeeeeeeeeeeeee'
        estimate = {'objects': [
            {'object_id': 'basin_far', 'label': 'bird bath', 'representation': 'trellis',
             'mesh_asset_id': basin_asset, 'trellis_fit': {'normalized_mesh_size_m': [0.5, 0.5, 0.1]}},
            {'object_id': 'tree', 'label': 'tree', 'representation': 'trellis',
             'reconstruction_status': 'failed', 'reconstruction_error': 'Provider canceled reconstruction'},
            {'object_id': 'lawn', 'label': 'lawn', 'representation': 'trellis',
             'reconstruction_status': 'failed'},
            {'object_id': 'bin', 'label': 'trash bin', 'representation': 'trellis',
             'mesh_asset_id': 'asset_2222222222222222'},
        ], 'scene_program_draft': {'objects': [
            {'id': 'basin_far', 'kind': 'mesh', 'asset_id': basin_asset, 'size': [0.55, 0.55, 0.11]},
        ]}}
        brief = {'object_roles': [{'object_id': obj['id']}
                                  for obj in objects if obj['id'] != 'lawn']}
        indexes = {obj['id']: index for index, obj in enumerate(objects)}
        previous = {'objects': [{'id': 'basin_near', 'kind': 'mesh', 'asset_id': basin_asset}]}
        diagnostics = SceneDiagnostics()

        check_reference_asset_substitutions(objects, indexes, brief, estimate, diagnostics,
                                            previous_program=previous)

        near, far, tree = diagnostics.issues
        self.assertEqual((near['object_ids'], near['basis']), (['basin_near'], 'previous_program_and_reference_layout'))
        self.assertEqual(far['code'], 'trellis_proxy_substitution')
        self.assertEqual(far['path'], '/objects/1/kind')
        self.assertEqual(far['evidence']['registered_asset_id'], basin_asset)
        self.assertEqual(far['evidence']['reference_mesh_size_m'], [0.5, 0.5, 0.1])
        self.assertEqual(far['evidence']['reference_draft_size_m'], [0.55, 0.55, 0.11])
        self.assertEqual(tree['code'], 'trellis_reconstruction_unresolved')
        self.assertEqual(tree['evidence']['reference_object_id'], 'tree')
        self.assertEqual(tree['evidence']['reconstruction_error'], 'Provider canceled reconstruction')
        self.assertTrue(all(issue['severity'] == 'warning' for issue in diagnostics.issues))

    def test_formal_asset_gate_requires_a_mesh_or_accepted_evidence(self):
        proxy = {'id': 'lamp_new', 'kind': 'composite', 'label': 'desk lamp',
                 'metadata': {'reference_object_id': 'lamp'}}
        lamp = {'object_id': 'lamp_new', 'role': 'Desk lamp must be recognizable'}
        brief = {'object_roles': [lamp], 'hard_requirements': ['Recognizable desk lamp']}
        estimate = {'objects': [{'object_id': 'lamp', 'representation': 'trellis',
                                 'reconstruction_status': 'failed'}]}

        def issues(obj, accepted=None, previous=None):
            result = SceneDiagnostics()
            check_reference_asset_substitutions([obj], {'lamp_new': 0}, brief, estimate,
                result, enforce=True, accepted_source=accepted, previous_program=previous)
            return result.issues

        self.assertEqual([(row['code'], row['blocking']) for row in issues(proxy)],
                         [('trellis_reconstruction_unresolved', True)])
        self.assertEqual(issues({**proxy, 'kind': 'generated'}), [])
        self.assertEqual(issues({**proxy, 'kind': 'mesh', 'asset_id': 'registered_alternative'}), [])
        self.assertEqual(issues(proxy, ({'lamp_new': proxy}, brief)), [])
        self.assertTrue(issues({**proxy, 'label': 'other'}, ({'lamp_new': proxy}, brief))[0]['blocking'])
        self.assertTrue(issues(proxy, ({'lamp_new': proxy}, {**brief, 'hard_requirements': []}))[0]['blocking'])
        prior = {'objects': [{**proxy, 'kind': 'mesh', 'asset_id': 'existing'}]}
        self.assertEqual(issues(proxy, previous=prior)[0]['code'], 'trellis_proxy_substitution')


    def test_allows_architecture_scoped_geometry_and_specialist_assets(self):
        objects = [
            {'id': 'floor_slab', 'label': 'concrete floor slab', 'kind': 'box',
             'size': [4, 6, 0.2], 'dynamic': False},
            {'id': 'demo', 'label': 'demo prop', 'kind': 'box'},
            {'id': 'arm', 'label': 'robotic arm', 'kind': 'native'},
        ]
        estimate = {'objects': [
            {'object_id': obj['id'], 'label': obj['label'], 'representation': 'trellis',
             'mesh_asset_id': 'asset_eeeeeeeeeeeeeeee'} for obj in objects
        ]}
        brief = {'object_roles': [{'object_id': obj['id']} for obj in objects]}
        indexes = {obj['id']: index for index, obj in enumerate(objects)}
        diagnostics = SceneDiagnostics()

        check_reference_asset_substitutions(objects, indexes, brief, estimate, diagnostics,
                                            simplified={'demo'})

        self.assertEqual(diagnostics.issues, [])


    def test_required_open_basin_rejects_solid_composite_but_allows_an_actual_rim(self):
        top = {'shape': 'cylinder', 'size': [0.44, 0.44, 0.11], 'offset': [0, 0, 0.035]}
        inner = {'shape': 'sphere', 'size': [0.36, 0.36, 0.05], 'offset': [0, 0, 0.045]}
        rim = {'shape': 'box', 'size': [0.04, 0.24, 0.10], 'offset': [0.19, 0, 0.1]}
        objects = [
            {'id': 'basin', 'kind': 'composite', 'parts': [top, inner]},
            {'id': 'open_basin', 'kind': 'composite', 'parts': [top, inner, rim]},
            {'id': 'bollard', 'kind': 'composite', 'parts': [top, inner]},
        ]
        brief = {
            'object_roles': [{'object_id': obj['id']} for obj in objects],
            'relations': [
                {'source': 'basin', 'description': 'Shallow water visible on disk'},
                {'source': 'open_basin', 'description': 'Shallow water visible inside the basin'},
            ],
        }
        indexes = {obj['id']: index for index, obj in enumerate(objects)}
        diagnostics = SceneDiagnostics()

        check_reference_asset_substitutions(objects, indexes, brief, None, diagnostics)

        errors = [issue for issue in diagnostics.issues if issue['blocking']]
        self.assertEqual(len(errors), 1)
        issue = errors[0]
        self.assertEqual(issue['code'], 'functional_basin_blocked_by_solid_geometry')
        self.assertEqual(issue['path'], '/objects/0/parts/0')
        self.assertEqual(issue['evidence']['relation_indices'], [0])
        self.assertEqual(issue['evidence']['solid_top_diameter_m'], 0.44)
        self.assertAlmostEqual(issue['evidence']['top_z_local_m'], 0.09)

    def test_review_links_a_reused_prior_mesh_to_the_basin_and_keeps_its_base_separate(self):
        asset = 'asset_eeeeeeeeeeeeeeee'
        estimate = {'objects': [
            {'object_id': 'far_basin', 'label': 'bird bath', 'representation': 'trellis',
             'mesh_asset_id': asset, 'reconstruction_status': 'registered'},
            {'object_id': 'tree', 'label': 'tree', 'representation': 'trellis',
             'reconstruction_status': 'failed', 'reconstruction_error': 'reconstruction canceled'},
        ], 'scene_program_draft': {'objects': [
            {'id': 'far_basin', 'kind': 'mesh', 'asset_id': asset, 'size': [0.5, 0.5, 0.11]},
        ]}}
        previous = {'objects': [{'id': 'basin', 'kind': 'mesh', 'asset_id': asset, 'size': [0.5, 0.5, 0.11]}]}
        program = {'objects': [
            {'id': 'basin', 'kind': 'composite', 'support': 'base'},
            {'id': 'base', 'kind': 'composite', 'support': 'ground'},
            {'id': 'tree', 'kind': 'composite', 'support': 'ground'},
        ]}

        review = reference_mesh_usage(estimate, program, previous)['instance_context']

        self.assertEqual(review['basin']['support_object_id'], 'base')
        self.assertEqual(review['base']['supported_object_ids'], ['basin'])
        self.assertEqual(review['basin']['prior_asset_id'], asset)
        self.assertEqual(review['basin']['crop_asset_id'], asset)
        self.assertEqual(review['basin']['crop_draft_size_m'], [0.5, 0.5, 0.11])
        self.assertNotIn('crop_asset_id', review['base'])
        self.assertIsNone(review['tree']['crop_asset_id'])
        self.assertEqual(review['tree']['crop_reconstruction_error'], 'reconstruction canceled')


if __name__ == '__main__':
    unittest.main()
