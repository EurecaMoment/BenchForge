"""Frozen asset identities and metadata remain valid while duplicate payloads are reclaimed."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from capabilities.asset_generation.shared_library import current_reconstruction, registration_record
from capabilities.asset_generation.storage_migration import bound_asset_paths, deduplicate_mesh
from database.access import AccessScope
from service_access.access_scope import TrustedAccess


class AssetStorageMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.asset_id = 'asset_' + 'a' * 16
        self.generated = self.root / 'generated_assets' / self.asset_id
        self.bundle = self.root / '.shared-assets/bundles/sealed'
        self.generated.mkdir(parents=True)
        self.bundle.mkdir(parents=True)
        metadata = {'asset_id': self.asset_id, 'status': 'generated'}
        self.row = {'asset_id': self.asset_id, 'asset_version_id': 'version-first',
                    'storage_ref': 'bundles/sealed', 'manifest': []}
        for name, data in (
                ('mesh.json', b'{"vertices":[[0,0,0]]}'),
                ('asset.glb', b'original-geometry'),
                ('asset.json', json.dumps(metadata).encode())):
            for folder in (self.generated, self.bundle):
                (folder / name).write_bytes(data)
            self.row['manifest'].append({'path': name, 'bytes': len(data),
                                         'sha256': hashlib.sha256(data).hexdigest()})
        (self.generated / 'asset.json').write_text(json.dumps({
            **metadata, 'source': ['fasttrellis2'], 'provenance': {'input': {'path': '/private/input.glb'}}}))
        self.access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(self.root))
        self.addCleanup(self.make_writable)

    def make_writable(self):
        for path in self.root.rglob('*'):
            if path.is_file():
                path.chmod(0o600)

    def test_dry_run_keeps_both_identities_and_migration_is_idempotent(self):
        source, sealed = self.generated / 'mesh.json', self.bundle / 'mesh.json'
        before = source.stat()
        self.assertEqual(deduplicate_mesh(self.root, self.row)['status'], 'ready')
        self.assertFalse(source.samefile(sealed))
        self.assertTrue(source.stat().st_mode & 0o222)
        result = deduplicate_mesh(self.root, self.row, apply=True)
        self.assertEqual(result['status'], 'migrated')
        self.assertTrue(source.samefile(sealed))
        after = source.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns, after.st_ino),
                         (before.st_size, before.st_mtime_ns, before.st_ino))
        self.assertFalse(after.st_mode & 0o222)
        self.assertEqual(deduplicate_mesh(self.root, self.row, apply=True)['status'], 'shared')

    def test_sealed_snapshot_reference_prevents_inode_replacement(self):
        sealed = self.bundle / 'mesh.json'
        before = sealed.stat().st_ino
        paths = bound_asset_paths([{'mesh_versions': {str(sealed): [10, 20, before]}}], self.root / '.shared-assets')
        result = deduplicate_mesh(self.root, self.row, protected_paths=paths, apply=True)
        self.assertEqual(result['status'], 'retained')
        self.assertEqual(sealed.stat().st_ino, before)

    def test_relative_frozen_paths_and_symlinks_protect_the_same_payload(self):
        sealed = self.bundle / 'mesh.json'
        relative = sealed.relative_to(self.root).as_posix()
        protected = bound_asset_paths([{'mesh_version': {relative: [10, 20]}}], self.root / '.shared-assets')
        self.assertIn(str(sealed), protected)
        alias = self.root / '.shared-assets' / 'alias'
        alias.symlink_to(self.bundle, target_is_directory=True)
        protected = bound_asset_paths([str(alias / 'mesh.json')], self.root / '.shared-assets')
        self.assertIn(str(sealed), protected)
        self.row['storage_ref'] = 'alias'
        with self.assertRaisesRegex(ValueError, 'Symlinks'):
            deduplicate_mesh(self.root, self.row, apply=True)

    def test_changed_geometry_cannot_be_deduplicated(self):
        (self.generated / 'mesh.json').write_bytes(b'{"vertices":[[1,0,0]]}')
        with self.assertRaisesRegex(ValueError, 'immutable publication'):
            deduplicate_mesh(self.root, self.row, apply=True)
        self.assertFalse((self.generated / 'mesh.json').samefile(self.bundle / 'mesh.json'))

    def test_pinned_version_reads_private_metadata_only_after_geometry_matches(self):
        with patch('capabilities.asset_generation.shared_library.resolve_asset_version', return_value=self.row) as resolve:
            record = registration_record(self.root, self.access, self.asset_id, engine=object(),
                                         asset_version_id='version-first')
            self.assertEqual(record['source'], ['fasttrellis2'])
            self.assertEqual(resolve.call_args.kwargs['asset_version_id'], 'version-first')
            (self.generated / 'asset.glb').write_bytes(b'tampered-geometry')
            with self.assertRaisesRegex(ValueError, 'requested asset version'):
                registration_record(self.root, self.access, self.asset_id, engine=object(),
                                    asset_version_id='version-first')

    def test_missing_staging_geometry_keeps_verified_version_available(self):
        (self.generated / 'asset.glb').unlink()
        (self.bundle / 'asset.glb').chmod(0o400)
        with patch('capabilities.asset_generation.shared_library.resolve_asset_version', return_value=self.row) as resolve:
            path = current_reconstruction(object(), self.root, self.access, self.row)
        self.assertEqual(path, self.bundle / 'asset.glb')
        self.assertEqual(resolve.call_args.kwargs['asset_version_id'], self.row['asset_version_id'])

    def test_scope_denial_never_reads_private_registration(self):
        with patch('capabilities.asset_generation.shared_library.resolve_asset_version',
                   side_effect=PermissionError('not granted')):
            with self.assertRaises(PermissionError):
                registration_record(self.root, self.access, self.asset_id, engine=object())


if __name__ == '__main__':
    unittest.main()
