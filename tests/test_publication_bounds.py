"""Production file boundaries and scoped stage publication."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from service_access.provider_transport import _SameOriginRedirects
from storage import confined_files
from storage.operation_outputs import OperationOutputs


class ProductionPublicationTests(TestCase):
    @skipUnless(os.name == "posix", "Confined publication requires Linux descriptors")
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

    @skipUnless(os.name == "posix", "Confined publication requires Linux descriptors")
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

    @skipUnless(os.name == "posix", "Confined publication requires Linux descriptors")
    def test_pl09_targeted_publication_reuses_unchanged_files_and_recovers_disk_failure(self):
        from storage import operation_outputs

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, public = root / "staged", root / "public"
            source.mkdir()
            public.mkdir()
            for index in range(100):
                (source / f"{index:04}.json").write_text('{"value":1}')
            index_path = root / "publication-index.json"
            target = source / "0000.json"
            with confined_files.open_directory(root, public) as descriptor:
                output = OperationOutputs(root, public, source, descriptor, index_path)
                output.publish()
                with patch.object(operation_outputs, "copy_output",
                        wraps=operation_outputs.copy_output) as copy:
                    output.publish([target])
                    self.assertEqual(copy.call_count, 0)
                    target.write_text('{"value":2}')
                    with patch.object(output, "projected_version",
                            wraps=output.projected_version) as version:
                        output.publish([target])
                    self.assertEqual(copy.call_count, 1)
                    self.assertEqual(version.call_count, 1)
                self.assertEqual((public / target.name).read_bytes(), target.read_bytes())

                previous = (public / target.name).read_bytes()
                target.write_text('{"value":3}')
                with patch.object(operation_outputs, "copy_output",
                        side_effect=OSError(errno.ENOSPC, "injected full disk")):
                    with self.assertRaises(OSError):
                        output.publish([target])
                self.assertEqual((public / target.name).read_bytes(), previous)
                restored = OperationOutputs(root, public, source, descriptor, index_path)
                restored.publish([target])
                self.assertEqual((public / target.name).read_bytes(), target.read_bytes())
                (public / target.name).write_text("corrupt")
                restored.publish([target])
                self.assertEqual((public / target.name).read_bytes(), target.read_bytes())
                self.assertEqual(len(list(public.iterdir())), 100)

    @skipUnless(os.name == "posix", "Confined publication requires Linux descriptors")
    def test_equal_stat_versions_cannot_hide_changed_artifact_bytes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, public = root / "staged", root / "public"
            source.mkdir()
            public.mkdir()
            for suffix in (".json", ".bin"):
                with self.subTest(suffix=suffix):
                    artifact = source / ("artifact" + suffix)
                    artifact.write_bytes(b"first-content")
                    with confined_files.open_directory(root, public) as descriptor:
                        output = OperationOutputs(root, public, source, descriptor)
                        with patch.object(output, "version", return_value=[1, 2, 13, 4, 4]):
                            output.publish([artifact])
                            artifact.write_bytes(b"later-content")
                            output.publish()
                        self.assertEqual((public / artifact.name).read_bytes(), b"later-content")
