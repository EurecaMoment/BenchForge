"""Select shared backend behavior using the trusted root conversation binding."""
from functools import lru_cache
import json
import logging
import os
from pathlib import Path

from service_access.access_scope import current_access


@lru_cache(maxsize=1)
def _bindings(path, modified_ns, size):
    return json.loads(path.read_text())['tables']['workspaces']


def current_backend_revision(access=None):
    release = os.environ.get('BENCHFORGE_BACKEND_REVISION_FILE')
    if not release:
        return 'current'
    if access is None:
        access = current_access()
    if access is None:
        return 'legacy'
    try:
        config = json.loads(Path(release).read_text())
        if 'activation_ms' not in config:
            return 'legacy'
        path = Path(config['host_bindings'])
        stat = path.stat()
        rows = _bindings(path, stat.st_mtime_ns, stat.st_size)
        root = rows[access.scope.session_id]
        if root['rootPath'] != access.root_path:
            return 'legacy'
        seen = {access.scope.session_id}
        while parent := root.get('parentSessionId'):
            if parent in seen:
                return 'legacy'
            seen.add(parent)
            root = rows[parent]
        return 'current' if root['createdAt'] >= config['activation_ms'] else 'legacy'
    except (OSError, ValueError, KeyError, TypeError):
        logging.getLogger(__name__).warning('Could not read the managed backend revision; using legacy behavior')
        return 'legacy'
