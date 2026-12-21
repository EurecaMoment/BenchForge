"""Operation-local reuse of validated immutable artifact versions."""
from collections import OrderedDict
from contextvars import ContextVar
from functools import wraps
from pathlib import Path


_operation_cache = ContextVar('replay_artifact_cache', default=None)


def with_replay_cache(function):
    @wraps(function)
    def run(*args, **kwargs):
        if _operation_cache.get() is not None:
            return function(*args, **kwargs)
        token = _operation_cache.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _operation_cache.reset(token)
    return run


def version(path):
    stat = Path(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def cached_file(path, category, loader, *, binding=None, capacity=64):
    """Cache only a stable version, never a path alone. Bound large arrays separately."""
    path = Path(path)
    cache = _operation_cache.get()
    if cache is None:
        return loader()
    before = version(path)
    key = str(path), before, binding
    entries = cache.setdefault(category, OrderedDict())
    if key in entries:
        entries.move_to_end(key)
        return entries[key]
    value = loader()
    if version(path) != before:
        raise ValueError('Artifact changed while validating or reading: ' + str(path))
    entries[key] = value
    if len(entries) > capacity:
        entries.popitem(last=False)
    return value
