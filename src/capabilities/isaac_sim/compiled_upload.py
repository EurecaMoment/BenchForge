"""Publish an internally compiled USD on the Isaac gateways' shared asset store."""

from contextlib import ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from capabilities.isaac_sim.upload_access import validate_compiled_usd
from service_access.request_context import check_cancelled
from storage.file_lock import LockBusyError, file_lock
from storage.files import safe_path, write_json


_BLOCK_BYTES = 64 * 1024 * 1024
_BUFFER_BYTES = 4 * 1024 * 1024
_LAYER_NAME = re.compile(r'(?:scene(?:-layered)?|mesh_array_\d+|object-\d+|(?:mesh|cameras|materials)-[0-9a-f]{40}(?:-array_\d+)?)\.usd[ac]')


def uses_shared_usd_upload(client, name, size):
    return (isinstance(getattr(client, 'shared_upload_root', None), Path)
            and _LAYER_NAME.fullmatch(name) is not None)


def _check_upload(deadline, stop):
    check_cancelled(stop, 'Isaac Sim shared USD upload')
    if time.monotonic() >= deadline:
        raise TimeoutError('Isaac Sim shared USD upload exhausted its deadline')


def _hash_prefix(file, digest, size, deadline, stop):
    file.seek(0)
    remaining = size
    while remaining:
        _check_upload(deadline, stop)
        data = file.read(min(_BUFFER_BYTES, remaining))
        if not data:
            raise ValueError('Isaac Sim shared USD upload ended before its confirmed offset')
        digest.update(data)
        remaining -= len(data)


def _confirm_existing(destination, expected, deadline, stop):
    digest = hashlib.sha256()
    with destination.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected['size_bytes']:
            raise ValueError('Published Isaac Sim shared USD differs from the frozen file')
        _hash_prefix(stream, digest, info.st_size, deadline, stop)
    if digest.hexdigest() != expected['sha256']:
        raise ValueError('Published Isaac Sim shared USD differs from the frozen file')


def publish_compiled_usd(root, source, asset_id, expected, *, deadline, stop=None, link_frozen=False):
    """Resume confirmed blocks and expose the original USD only after complete validation."""
    root = Path(root).resolve(strict=True)
    name = expected['relative_path']
    if not re.fullmatch(r'benchforge-[0-9a-f]{32}', asset_id) or not _LAYER_NAME.fullmatch(name):
        raise ValueError('Shared upload is reserved for internally compiled USD layers')
    destination = safe_path(root, f'{asset_id}/{name}')
    staging_root = safe_path(root, '.benchforge-usd-upload')
    staging_root.mkdir(exist_ok=True, mode=0o700)
    # Stable lock stripes survive staging cleanup. All layers of an asset share
    # a stripe so the final layer can safely remove the empty asset directory.
    marker = safe_path(staging_root, f'.locks/{asset_id[-2:]}')
    with ExitStack() as locks:
        while True:
            _check_upload(deadline, stop)
            try:
                locks.enter_context(file_lock(marker, blocking=False))
                break
            except LockBusyError:
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
        return _publish_locked(staging_root, destination, source, asset_id, expected, deadline, stop, link_frozen)


def _link_compiled_layer(source, destination, name, size, deadline, stop):
    if source.stat().st_dev != destination.parent.parent.stat().st_dev:
        return False
    _check_upload(deadline, stop)
    validate_compiled_usd(source, name)
    _check_upload(deadline, stop)
    if source.stat().st_size != size:
        raise ValueError('Compiled Isaac Sim USD changed during publication')
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as error:
        if error.errno in {errno.EXDEV, errno.EOPNOTSUPP, errno.EMLINK}:
            return False
        raise
    return True


def _publish_locked(staging_root, destination, source, asset_id, expected, deadline, stop, link_frozen):
    name, size = expected['relative_path'], expected['size_bytes']
    staging = safe_path(staging_root, f'{asset_id}/{name}')
    partial = safe_path(staging, 'data' + destination.suffix)
    progress = safe_path(staging, 'progress.json')
    receipt = {**expected, 'asset_id': asset_id}
    if destination.is_file() and source.samefile(destination):
        if source.stat().st_size != size:
            raise ValueError('Published Isaac Sim shared USD differs from the frozen file')
        return receipt
    if destination.exists():
        _confirm_existing(destination, expected, deadline, stop)
    elif link_frozen and not progress.exists() and _link_compiled_layer(
            source, destination, name, size, deadline, stop):
        return receipt
    else:
        _check_upload(deadline, stop)
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        state = {**receipt, 'confirmed_bytes': 0}
        if progress.exists():
            state = json.loads(progress.read_bytes())
        confirmed = state.get('confirmed_bytes')
        if (any(state.get(key) != value for key, value in receipt.items())
                or type(confirmed) is not int or not 0 <= confirmed <= size):
            raise ValueError('Isaac Sim shared USD upload checkpoint differs from the frozen file')
        digest = hashlib.sha256()
        with source.open('rb') as original, partial.open('a+b') as output:
            # A process can stop after an fsync and before publishing its checkpoint.
            if os.fstat(output.fileno()).st_size < confirmed:
                raise ValueError('Isaac Sim shared USD upload checkpoint is missing confirmed bytes')
            output.truncate(confirmed)
            _hash_prefix(output, digest, confirmed, deadline, stop)
            original.seek(confirmed)
            while confirmed < size:
                end = min(confirmed + _BLOCK_BYTES, size)
                while confirmed < end:
                    _check_upload(deadline, stop)
                    data = original.read(min(_BUFFER_BYTES, end - confirmed))
                    if not data:
                        raise ValueError('Compiled Isaac Sim USD changed during upload')
                    output.write(data)
                    digest.update(data)
                    confirmed += len(data)
                output.flush()
                os.fsync(output.fileno())
                state['confirmed_bytes'] = confirmed
                write_json(progress, state)
        if digest.hexdigest() != expected['sha256'] or source.stat().st_size != size:
            partial.unlink()
            progress.unlink(missing_ok=True)
            raise ValueError('Compiled Isaac Sim USD changed during upload')
        _check_upload(deadline, stop)
        validate_compiled_usd(partial, name)
        _check_upload(deadline, stop)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(partial, destination)
        except FileExistsError:
            _confirm_existing(destination, expected, deadline, stop)
    partial.unlink(missing_ok=True)
    progress.unlink(missing_ok=True)
    for directory in (staging, staging.parent):
        try:
            directory.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                raise
    return receipt
