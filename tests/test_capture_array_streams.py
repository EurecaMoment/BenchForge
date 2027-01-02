"""Compressed arrays use seekable temporary storage and release it on every exit."""
import io
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

import numpy as np

from storage.capture_arrays import load_capture_array, open_capture_array


@skipUnless(shutil.which('zstd'), 'zstd is required for compressed capture arrays')
class CaptureArrayStreamTests(TestCase):
    def compress(self, path):
        output = path.with_suffix(path.suffix + '.zst')
        subprocess.run(['zstd', '-q', '-f', str(path), '-o', str(output)], check=True)
        path.unlink()
        return output

    def test_npy_npz_seek_shapes_and_close(self):
        with TemporaryDirectory() as temporary:
            expected = np.arange(240, dtype=np.float32).reshape(12, 20)
            npy = Path(temporary) / 'depth.npy'
            np.save(npy, expected)
            compressed = self.compress(npy)
            with open_capture_array(compressed) as stream:
                self.assertFalse(isinstance(stream, io.BytesIO))
                self.assertEqual(stream.seek(0), 0)
                np.testing.assert_array_equal(np.load(stream, allow_pickle=False), expected)
            self.assertTrue(stream.closed)
            value = load_capture_array(npy)
            self.assertEqual(value.dtype, expected.dtype)
            np.testing.assert_array_equal(value, expected)
            npz = Path(temporary) / 'sensors.npz'
            np.savez(npz, depth=expected, normal=expected.astype(np.int16))
            with load_capture_array(self.compress(npz)) as archive:
                backing = archive.fid
                np.testing.assert_array_equal(archive['depth'], expected)
                self.assertEqual(archive['normal'].dtype, np.dtype('int16'))
            self.assertTrue(backing.closed)

    def test_failure_and_interrupted_consumer_close_temporary_stream(self):
        with TemporaryDirectory() as temporary:
            broken = Path(temporary) / 'broken.npy.zst'
            broken.write_bytes(b'bad compressed data')
            with self.assertRaises(subprocess.CalledProcessError):
                load_capture_array(broken)
            npy = Path(temporary) / 'values.npy'
            np.save(npy, np.arange(5))
            compressed = self.compress(npy)
            with self.assertRaises(InterruptedError):
                with open_capture_array(compressed) as stream:
                    raise InterruptedError('consumer canceled')
            self.assertTrue(stream.closed)

    def test_concurrent_archives_have_independent_temporary_resources(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'sensors.npz'
            expected = np.arange(1000, dtype=np.int32)
            np.savez(path, sensor=expected)
            compressed = self.compress(path)
            def read(_index):
                with load_capture_array(compressed) as archive:
                    backing = archive.fid
                    value = archive['sensor'].sum()
                self.assertTrue(backing.closed)
                return value
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(list(pool.map(read, range(8))), [expected.sum()] * 8)
