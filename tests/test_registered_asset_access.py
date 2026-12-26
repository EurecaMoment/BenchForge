"""Asset authorization remains independent of the generation implementation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.asset_generation.asset_access import registered_asset_path


class RegisteredAssetAccessTests(unittest.TestCase):
    def test_missing_asset_query_has_no_directory_side_effect(self):
        """Querying non-existent assets fails without creating generation directories or starting generators."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaises(ValueError):
                registered_asset_path(root, 'asset_' + 'a' * 16)
            self.assertEqual(list(root.iterdir()), [])

    def test_scoped_queries_keep_shared_library_authorization(self):
        """Queries must pass through trusted identity and database; rejected results must not degrade to local paths."""
        scope, engine = object(), object()
        with patch('capabilities.asset_generation.shared_library.asset_file',
                   side_effect=PermissionError('not granted')) as resolver:
            with self.assertRaises(PermissionError):
                registered_asset_path('.', 'asset_' + 'a' * 16, 'mesh.json', access=scope, engine=engine)
        resolver.assert_called_once_with(Path('.').resolve(), scope, 'asset_' + 'a' * 16,
                                         'mesh.json', engine=engine)

    def test_operator_lookup_retains_id_and_file_boundary_checks(self):
        """Maintenance entry points can only read files within registered assets and cannot traverse to adjacent directories."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / 'generated_assets' / ('asset_' + 'a' * 16)
            folder.mkdir(parents=True)
            source = folder / 'mesh.json'
            source.write_text('{}', encoding='utf-8')
            self.assertEqual(registered_asset_path(root, folder.name, 'mesh.json'), source.resolve())
            (folder.parent / 'outside.json').write_text('{}', encoding='utf-8')
            with self.assertRaises(ValueError):
                registered_asset_path(root, folder.name, '../outside.json')
