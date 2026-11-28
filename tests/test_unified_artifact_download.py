"""Receipt-wide ordering, recovery and path isolation for concurrent downloads."""
import hashlib
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock

from capabilities.isaac_sim.grpc import simulation_pb2 as rpc
from capabilities.isaac_sim.grpc.unified_transport import SimulationClient


class ArtifactDownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.client = SimulationClient.__new__(SimulationClient)
        self.job = rpc.Job(id='fresh', state='succeeded')
        for name, payload in [('left', b'one'), ('right', b'two')]:
            self.job.artifacts.add(artifact_id=name, name='render.png', size_bytes=len(payload),
                                   sha256=hashlib.sha256(payload).hexdigest())

    def test_parallel_streams_preserve_digest_paths_and_manifest_order_on_resume(self):
        start = Barrier(2)
        def stream(job_id, item, partial, offset, *, stop):
            start.wait(timeout=5)
            partial.write_bytes(b'one' if item.artifact_id == 'left' else b'bad')
        self.client._stream = stream
        with self.assertRaisesRegex(ValueError, 'sha256'):
            self.client.download(self.job, self.root)
        self.assertFalse((self.root / 'files.json').exists())
        self.assertEqual((self.root / 'left/render.png').read_bytes(), b'one')
        partial = self.root / 'right/.render.png.partial'
        partial.write_bytes(b't')
        calls = []
        def resume(job_id, item, path, offset, *, stop):
            calls.append((item.artifact_id, offset))
            with path.open('ab') as stream:
                stream.write(b'wo')
        self.client._stream = resume
        files = self.client.download(self.job, self.root)
        self.assertEqual(calls, [('right', 1)])
        self.assertEqual([f['artifact_id'] for f in files], ['left', 'right'])
        self.assertEqual(json.loads((self.root / 'files.json').read_text())['files'], files)

    def test_aliases_are_rejected_before_any_stream_starts(self):
        self.job.artifacts[0].name = 'camera/render.png'
        self.job.artifacts[1].artifact_id = 'left/camera'
        self.client._stream = Mock()
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.client.download(self.job, self.root)
        self.client._stream.assert_not_called()
