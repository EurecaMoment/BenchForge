"""Lossless Zstandard storage for NumPy capture arrays."""

from contextlib import contextmanager
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile, TemporaryFile

import numpy as np


def capture_array_path(path):
    """Resolve a capture array written by either storage format."""
    path = Path(path)
    compressed = path.with_suffix(path.suffix + '.zst')
    return compressed if compressed.is_file() else path


class _PipeWriter:
    """Expose write without a file descriptor so NumPy uses buffered writes."""

    def __init__(self, stream):
        self.write = stream.write


def save_capture_array(path, array):
    path = Path(path)
    compressed = path.with_suffix(path.suffix + '.zst')
    with NamedTemporaryFile(dir=path.parent, prefix='.capture-array-', delete=False) as output:
        temporary = Path(output.name)
        try:
            with subprocess.Popen(['zstd', '-1', '-q', '-c'], stdin=subprocess.PIPE, stdout=output) as encoder:
                with encoder.stdin:
                    np.save(_PipeWriter(encoder.stdin), array, allow_pickle=False)
                code = encoder.wait()
                if code:
                    raise subprocess.CalledProcessError(code, encoder.args)
            output.close()
            temporary.replace(compressed)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def open_capture_array(path):
    path = Path(path)
    if path.suffix == '.zst':
        with _decompressed_stream(path) as stream:
            yield stream
    else:
        with path.open('rb') as stream:
            yield stream


def _decompressed_stream(path):
    """Let zstd stream bounded blocks into a seekable, automatically removed file."""
    stream = TemporaryFile(mode='w+b', prefix='.benchforge-capture-', dir=Path(path).parent)
    try:
        subprocess.run(['zstd', '-q', '-dc', '--', str(path)], stdout=stream,
                       stderr=subprocess.PIPE, check=True)
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def load_capture_array(path):
    path = capture_array_path(path) if Path(path).suffix == '.npy' else Path(path)
    if path.suffix == '.zst':
        stream = _decompressed_stream(path)
        try:
            value = np.load(stream, allow_pickle=False)
        except BaseException:
            stream.close()
            raise
        if isinstance(value, np.lib.npyio.NpzFile):
            # np.load owns a filename-opened archive in the same way. Transfer
            # this stream so archive.close()/context exit also removes its file.
            value.fid = stream
        else:
            stream.close()
        return value
    return np.load(path, allow_pickle=False)
