"""Jobs do not confer ownership of another conversation's simulator world."""

from unittest import TestCase
from unittest.mock import patch
from capabilities.isaac_sim.resource_access import NativeResources
from database.access import AccessScope
from service_access.access_scope import TrustedAccess, access_context


class NativeResourceAccessTests(TestCase):
    def test_uploaded_asset_features_do_not_require_a_retained_world(self):
        """Asset import and conversion follow the same authorization rules as native commits, not requiring prior world creation."""
        access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), '/tmp/workspace')
        cases = {'assets.import_robot': 'import_robot', 'assets.convert_glb': 'convert_asset',
                 'robot_types.robot_assets': 'import_robot'}
        with access_context(access), patch('capabilities.isaac_sim.resource_access.engine_for'):
            resources = NativeResources('127.0.0.1:50051')
            for feature, task in cases.items():
                request = {'asset_id': 'mine', 'relative_path': 'robot.urdf'}
                with self.subTest(feature=feature), patch.object(resources, 'require') as require:
                    resources.check({'feature_id': feature, 'arguments': request}, feature=True)
                    require.assert_called_once_with('asset', 'mine')
                    require.reset_mock()
                    resources.check({task: request})
                    require.assert_called_once_with('asset', 'mine')

    def test_asset_features_cannot_bypass_ownership_or_service_path_checks(self):
        """Allowing asset processing must not grant asset, world, or server file permissions for other sessions."""
        access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), '/tmp/workspace')
        with access_context(access), patch('capabilities.isaac_sim.resource_access.engine_for'):
            resources = NativeResources('127.0.0.1:50051')
            requests = ({'asset_id': 'other'}, {'source_path': '/private/robot.urdf'},
                        {'source': '/private/robot.urdf'}, {'session_id': 'other'})
            for feature in ('assets.import_robot', 'assets.convert_glb', 'robot_types.robot_assets'):
                for request in requests:
                    with (self.subTest(feature=feature, request=request),
                          patch.object(resources, 'owns', return_value=False),
                          self.assertRaises(PermissionError)):
                        resources.check({'feature_id': feature, 'arguments': request}, feature=True)
            with self.assertRaises(PermissionError):
                resources.check({'feature_id': 'scene.capture', 'arguments': {}}, feature=True)
            with self.assertRaises(PermissionError):
                resources.check({'extension': {'operation': 'assets.import_robot', 'arguments': {}}})

    # Verify that cross-session worlds are rejected, while USD scene node paths in owned worlds function correctly.
    def test_other_world_is_denied_and_owned_session_is_allowed(self):
        access = TrustedAccess(AccessScope('host','session','workspace','owner',1,1), '/tmp/workspace')
        with access_context(access), patch('capabilities.isaac_sim.resource_access.engine_for'), \
                patch('capabilities.isaac_sim.resource_access.read_document', return_value=None):
            resources = NativeResources('127.0.0.1:50051')
            with self.assertRaisesRegex(PermissionError, 'action=capture_views'):
                resources.check({'extension': {'operation': 'scene.capture', 'arguments': {'session_id': 'other'}}})
            with self.assertRaisesRegex(PermissionError, 'Omit asset_id on the first upload'):
                resources.require('asset', 'new-label')
            with patch.object(resources, 'owns', return_value=True):
                resources.check({'extension': {'operation': 'scene.capture', 'arguments': {'session_id': 'mine', 'cameras': [{'path': '/World/Camera'}]}}})

    # Verify that global modifications without world attribution and service-local source paths are rejected.
    def test_global_world_mutation_and_local_source_paths_are_rejected(self):
        access = TrustedAccess(AccessScope('host','session','workspace','owner',1,1), '/tmp/workspace')
        with access_context(access), patch('capabilities.isaac_sim.resource_access.engine_for'):
            resources = NativeResources('127.0.0.1:50051')
            with self.assertRaises(PermissionError):
                resources.check({'step': {'count': 10}})
            with self.assertRaises(PermissionError):
                resources.check({'extension': {'operation': 'asset.import', 'arguments': {'source': '/service/secret.usd'}}})

    # Verify that absolute node paths in the USD scene tree are not mistakenly treated as host file paths.
    def test_usd_prim_paths_are_not_host_paths(self):
        from service_access.input_policy import check_arguments
        access = TrustedAccess(AccessScope('host','session','workspace','owner',1,1), '/tmp/workspace')
        with access_context(access):
            check_arguments({'request': {'path': '/World/Robot', 'config': {'stiffness': 10}}})
