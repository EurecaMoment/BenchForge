"""Reuse immutable service artifacts on the shared filesystem."""

import errno
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


def link_or_copy(source, destination):
    """Atomically install a service-owned payload without rewriting existing inodes."""
    destination = Path(destination)
    if destination.is_file() and os.path.samefile(source, destination):
        return
    with TemporaryDirectory(prefix='.publish-', dir=destination.parent) as directory:
        pending = Path(directory) / 'payload'
        try:
            os.link(source, pending, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in {errno.EXDEV, errno.EOPNOTSUPP, errno.EMLINK}:
                raise
            shutil.copyfile(source, pending)
        pending.replace(destination)
