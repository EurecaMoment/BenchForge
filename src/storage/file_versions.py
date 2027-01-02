"""Lightweight file identities with explicit legacy metadata compatibility."""
from pathlib import Path
from stat import S_ISREG


def file_record(path):
    """Record a resolved path with the size and timestamp used in asset and progress receipts."""
    path = Path(path).resolve()
    stat = path.stat()
    return {'path': str(path), 'bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


def file_version(path):
    """Identify the exact regular file without reading or hashing its contents."""
    info = Path(path).stat()
    if not S_ISREG(info.st_mode):
        raise ValueError('Versioned source must be a regular file')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def matches_version(path, expected, *, cache=None):
    """Compare legacy size/time or full identity using one stat per request cache."""
    key = str(Path(path).absolute())
    try:
        if cache is not None:
            if key not in cache:
                cache[key] = file_version(path)
            current = cache[key]
        else:
            current = file_version(path)
    except (OSError, ValueError):
        return False
    if isinstance(expected, dict):
        if 'bytes' not in expected or 'mtime_ns' not in expected:
            return False
        expected = [expected['bytes'], expected['mtime_ns']]
    if not isinstance(expected, (list, tuple)):
        return False
    if len(expected) == 2:
        return list(expected) == current[2:4]
    return len(expected) == 5 and list(expected) == current


def collection_source_versions(result):
    versions = dict(result.get('source_versions') or {})
    if result.get('evidence'):
        versions[result['evidence']] = result.get('evidence_version')
    return versions


def changed_sources(result, *, cache=None):
    return [str(path) for path, expected in collection_source_versions(result).items()
            if not matches_version(path, expected, cache=cache)]
