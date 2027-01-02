"""Verify new roots and their descendants use the updated backend contract."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from service_access.backend_revision import current_backend_revision


class BackendRevisionTests(TestCase):
    def test_root_and_descendants_keep_the_same_backend(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'release.json'
            binding = root / 'bindings.json'
            objects = {
                'old': {'rootPath': '/old', 'createdAt': 10},
                'old-child': {'rootPath': '/old-child', 'createdAt': 30, 'parentSessionId': 'old'},
                'new': {'rootPath': '/new', 'createdAt': 20},
                'new-child': {'rootPath': '/new-child', 'createdAt': 30, 'parentSessionId': 'new'},
            }
            binding.write_text(json.dumps({'tables': {'workspaces': objects}}))
            settings.write_text(json.dumps({'host_bindings': str(binding), 'activation_ms': 20}))
            with patch.dict('os.environ', {'BENCHFORGE_BACKEND_REVISION_FILE': str(settings)}):
                for session, expected in [('old', 'legacy'), ('old-child', 'legacy'),
                                          ('new', 'current'), ('new-child', 'current')]:
                    access = SimpleNamespace(scope=SimpleNamespace(session_id=session), root_path='/' + session)
                    self.assertEqual(current_backend_revision(access), expected)
                access.root_path = '/unverified'
                self.assertEqual(current_backend_revision(access), 'legacy')
