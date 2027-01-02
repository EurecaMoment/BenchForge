"""Every collection/review uses the same exact and legacy file identity policy."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from storage.file_versions import changed_sources, file_version, matches_version


class FileVersionTests(TestCase):
    def test_replacement_legacy_metadata_type_changes_and_request_cache(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'source'
            path.write_bytes(b'first')
            version = file_version(path)
            self.assertTrue(matches_version(path, version))
            self.assertTrue(matches_version(path, version[2:4]))
            replacement = path.with_name('replacement')
            replacement.write_bytes(b'other')
            os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
            replacement.replace(path)
            self.assertFalse(matches_version(path, version))
            self.assertTrue(matches_version(path, version[2:4]))
            result = {'evidence': str(path), 'evidence_version': version}
            self.assertEqual(changed_sources(result), [str(path)])
            path.unlink()
            path.mkdir()
            self.assertFalse(matches_version(path, version[2:4]))
            path.rmdir()
            self.assertFalse(matches_version(path, version))
