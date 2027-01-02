"""Maintain published asset storage without changing frozen payloads or source identities."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from capabilities.asset_generation.shared_library import _digest, _file
from storage.file_lock import file_lock
from storage.files import safe_path


def deduplicate_mesh(artifact_root, version, *, protected_paths=(), apply=False):
    """Share only proven identical JSON payloads, retaining the generated file's inode."""
    root = Path(artifact_root).resolve(strict=True)
    asset_id = version['asset_id']
    manifest = next((item for item in version['manifest'] if item['path'] == 'mesh.json'), None)
    result = {'asset_id': asset_id, 'asset_version_id': version['asset_version_id']}
    if manifest is None:
        return {**result, 'status': 'native_glb'}
    library = root / '.shared-assets'
    if library.is_symlink():
        raise ValueError('Shared asset storage must remain in its service-owned directory')
    source = _file(root, f'generated_assets/{asset_id}/mesh.json')
    sealed_root = safe_path(library, version['storage_ref'])
    if not sealed_root.resolve(strict=True).is_relative_to(library.resolve(strict=True)):
        raise ValueError('Asset storage reference escapes its private library')
    sealed = _file(sealed_root, 'mesh.json')
    if source.samefile(sealed):
        return {**result, 'status': 'shared', 'bytes_reclaimed': 0}
    if str(sealed) in protected_paths:
        return {**result, 'status': 'retained', 'reason': 'sealed_path_has_frozen_file_version'}
    original, saved = source.stat(), sealed.stat()
    if original.st_dev != saved.st_dev:
        return {**result, 'status': 'retained', 'reason': 'different_filesystems'}
    if (original.st_size != manifest['bytes'] or saved.st_size != manifest['bytes']
            or _digest(source) != manifest['sha256'] or _digest(sealed) != manifest['sha256']):
        raise ValueError('Asset payload differs from its immutable publication manifest')
    result.update(source=str(source), sealed=str(sealed), bytes_reclaimed=0,
                  generated_file_version=[original.st_size, original.st_mtime_ns, original.st_ino],
                  old_sealed_file_version=[saved.st_size, saved.st_mtime_ns, saved.st_ino])
    if not apply:
        return {**result, 'status': 'ready', 'reclaimable_bytes': getattr(saved, 'st_blocks', 0) * 512 if saved.st_nlink == 1 else 0}
    with file_lock(library / '.migration-locks' / (version['asset_version_id'] + '.lock')):
        if source.samefile(sealed):
            return {**result, 'status': 'shared'}
        current, target = source.stat(), sealed.stat()
        if ((current.st_ino, current.st_mtime_ns, current.st_size) !=
                (original.st_ino, original.st_mtime_ns, original.st_size)
                or (target.st_ino, target.st_mtime_ns, target.st_size) !=
                (saved.st_ino, saved.st_mtime_ns, saved.st_size)):
            raise ValueError('Asset payload changed during migration')
        # Publication has finished. Future consumers receive the same immutable
        # inode and the source path keeps its original frozen file identity.
        source.chmod(current.st_mode & ~0o222)
        with TemporaryDirectory(prefix='.asset-dedup-', dir=library) as staging:
            pending = Path(staging) / 'mesh.json'
            os.link(source, pending, follow_symlinks=False)
            pending.replace(sealed)
        after = source.stat()
        if (after.st_ino, after.st_mtime_ns, after.st_size) != (
                original.st_ino, original.st_mtime_ns, original.st_size):
            raise RuntimeError('Generated asset identity changed during storage migration')
    return {**result, 'status': 'migrated',
            'bytes_reclaimed': getattr(saved, 'st_blocks', 0) * 512 if saved.st_nlink == 1 else 0}


def bound_asset_paths(values, library):
    """Find frozen private asset paths in service-owned documents, including mapping keys."""
    library = Path(library).resolve()
    result = set()
    pending = list(values)
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
        elif isinstance(value, str) and value.endswith('mesh.json'):
            path = Path(value)
            if not path.is_absolute():
                if value.startswith('bundles/'):
                    path = library / path
                elif '.shared-assets' in path.parts:
                    path = library.parent / path
                else:
                    continue
            for candidate in (Path(os.path.normpath(path)), path.resolve(strict=False)):
                if candidate.is_relative_to(library):
                    result.add(str(candidate))
    return result
