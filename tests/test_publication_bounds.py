"""Production file boundaries and scoped stage publication."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from service_access.http_tools import _SameOriginRedirects
from storage import confined_files
from storage.operation_outputs import OperationOutputs


class ProductionPublicationTests(TestCase):
    def test_staged_copy_stops_if_source_grows_after_size_check(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'asset'
            target = root / 'staged'
            source.write_bytes(b'original')
            open_read = confined_files.open_read

            @contextmanager
            def growing_source(root, source):
                with open_read(root, source) as stream:
                    class Source:
                        fileno = stream.fileno

                        def read(self, size):
                            with (root / source).open('ab') as writer:
                                writer.write(b'new bytes after fstat')
                            return stream.read(size)

                    yield Source()

            with patch.object(confined_files, 'open_read', growing_source):
                with self.assertRaisesRegex(ValueError, 'supported size'):
                    confined_files.copy_input(root, source.name, target, limit=16)
            self.assertFalse(target.exists())
            confined_files.copy_input(root, source.name, target, limit=64)
            self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_provider_redirect_is_checked_before_a_new_request_is_constructed(self):
        handler = _SameOriginRedirects()
        request = Request('https://provider.invalid/start', headers={'Authorization': 'local fixture'})
        with self.assertRaisesRegex(HTTPError, 'leaves its configured origin'):
            handler.redirect_request(request, None, 302, '', {}, 'https://assets.invalid/result')
        with self.assertRaisesRegex(HTTPError, 'leaves its configured origin'):
            handler.redirect_request(request, None, 302, '', {}, 'http://provider.invalid/result')
        follow = handler.redirect_request(request, None, 302, '', {}, 'https://provider.invalid/result')
        self.assertEqual(follow.get_header('Authorization'), 'local fixture')

    def test_review_projection_visits_only_the_requested_step_tree(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / 'staging'
            public = root / 'public'
            public.mkdir()
            live_step = staging / 'steps' / 'current'
            history = staging / 'steps' / 'history'
            live_step.mkdir(parents=True)
            history.mkdir(parents=True)
            (live_step / 'media.json').write_text('{}')
            (history / 'retained.json').write_text('{}')
            review = staging / 'review.json'
            review.write_text('{}')
            with confined_files.open_directory(root, public) as descriptor:
                outputs = OperationOutputs(root, public, staging, descriptor)
                outputs.publish([review], trees=[live_step])
                self.assertTrue((public / 'steps/current/media.json').is_file())
                self.assertTrue((public / 'review.json').is_file())
                self.assertFalse((public / 'steps/history/retained.json').exists())
                outputs.publish()
                self.assertTrue((public / 'steps/history/retained.json').is_file())
