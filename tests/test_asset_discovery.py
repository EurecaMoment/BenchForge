"""Discovery distinguishes declared assets from executable bindings."""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from capabilities.scene_authoring.catalog.operators import catalog_response
from capabilities.asset_generation.generation_stage import validate_generation_request
from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.mesh_input import validate_mesh_input
from pipelines.scene_production.planning import SCENE_ASSET_ROUTE_GUIDANCE


class AssetDiscoveryTests(unittest.TestCase):
    # Ensure scene planning treats TRELLIS as the soft default for suitable standalone objects while retaining other representations.
    def test_scene_planner_describes_instances_before_asset_search(self):
        describe = SCENE_ASSET_ROUTE_GUIDANCE.index('first describe')
        search = SCENE_ASSET_ROUTE_GUIDANCE.index('Search the registered asset library')
        self.assertLess(describe, search)
        self.assertIn('component count and arrangement', SCENE_ASSET_ROUTE_GUIDANCE)
        self.assertIn('native TRELLIS.2 before first build', SCENE_ASSET_ROUTE_GUIDANCE)
        self.assertIn('native1024', SCENE_ASSET_ROUTE_GUIDANCE)
        self.assertIn('dual 2K PBR maps', SCENE_ASSET_ROUTE_GUIDANCE)
        self.assertIn('parametric geometry and PBR surfaces', SCENE_ASSET_ROUTE_GUIDANCE)
        self.assertIn('articulated or simulator-specific assets', SCENE_ASSET_ROUTE_GUIDANCE)

    # Confirm directory descriptions match implementation; TRELLIS assets are automatically registered and return identities usable by SceneProgram directly.
    def test_trellis_catalog_reports_registered_mesh_output(self):
        store = SimpleNamespace(root=Path('.'))
        result = catalog_response(store, {'section': 'generation_tools', 'item_id': 'trellis'})
        item = result['items'][0]['value']
        self.assertIn('registered', item['outputs'])
        self.assertIn('asset_id', item['outputs'])
        self.assertNotIn('mesh_import', item['outputs'])

    # Verify that directories mark only natively bound resources as available, avoiding treating built-in names as installation proof.
    def test_catalog_does_not_claim_unbound_assets_are_installed(self):
        request = {'section': 'native_assets', 'item_id': 'mug'}
        store = SimpleNamespace(root=Path('.'))
        missing = catalog_response(store, request, settings={})['items'][0]['value']
        self.assertEqual(missing['availability'], 'unconfigured')
        self.assertIn('kind=native', missing['next_action'])
        self.assertNotIn('path', missing)
        unknown = catalog_response(store, request)['items'][0]['value']
        self.assertEqual(unknown['availability'], 'unknown')
        bound = catalog_response(store, request, settings={'asset_sources': {
            'mug': {'asset_id': 'mug-pack', 'relative_path': 'mug.usdc'}}})['items'][0]['value']
        self.assertEqual(bound['availability'], 'configured')
        self.assertIn('require native evidence', bound['availability_basis'])

    def test_catalog_empty_optional_identifiers_match_omitting_them(self):
        store = SimpleNamespace(root=Path('.'))
        for request in (
            {'section': 'native_assets', 'query': 'chair', 'offset': 0, 'limit': 10},
            {'section': 'overview', 'query': '', 'offset': 0, 'limit': 5},
        ):
            with self.subTest(section=request['section']):
                expected = catalog_response(store, request, settings={})
                result = catalog_response(
                    store, {**request, 'item_id': '', 'workspace_id': ''}, settings={}
                )
                self.assertEqual(result, expected)

    def test_catalog_rejects_invalid_supplied_identifiers(self):
        store = SimpleNamespace(root=Path('.'))
        for field, value in (('item_id', 0), ('workspace_id', '../other')):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'invalid ' + field):
                catalog_response(store, {'section': 'native_assets', field: value}, settings={})

    # Verify that static mesh imports reject USD inputs that may lose joint semantics before snapshotting and conversion.
    def test_usd_rejected_before_input_snapshot_or_conversion(self):
        tools = Mock()
        with self.assertRaisesRegex(ValueError, 'does not preserve articulation'):
            validate_generation_request(tools, 'mesh_import', {'source_mesh': 'drone.usdc', 'label': 'drone'})
        tools.source_path.assert_not_called()
        with patch.object(GenerationTools, '_publish', side_effect=AssertionError('conversion started')):
            with self.assertRaisesRegex(ValueError, 'native_asset'):
                GenerationTools.import_asset(tools, 'drone.usd', {}, '.', Mock())

    # Verify case compatibility for static mesh supported formats, explicitly rejecting native containers and unknown extensions.
    def test_static_formats_have_explicit_support(self):
        for suffix in ('GLB', 'gltf', 'obj', 'ply', 'stl'):
            validate_mesh_input('asset.' + suffix)
        for suffix in ('usdz', 'xml', 'urdf', 'zip', 'unknown'):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, 'static meshes'):
                validate_mesh_input('asset.' + suffix)
