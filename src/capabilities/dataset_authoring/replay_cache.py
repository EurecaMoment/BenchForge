"""Bounded reuse of validated artifact versions and collection row replay."""
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import asdict
from functools import wraps
from hashlib import sha256
import json
import logging
from pathlib import Path
from threading import Lock

from service_access.access_scope import current_access
from storage.file_versions import file_version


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

# Bump this contract if any cached validation behavior or dependency boundary changes.
_ROW_CONTRACT = 'benchforge.collection-row-replay/v1'
_ROW_CACHE_DOCUMENT = '.collection-replay.json'
_ROW_CACHE_BYTES = 4 * 1024 * 1024
_ROW_CACHE_COUNT = 4096
_ROW_VALUE_BYTES = 16 * 1024
_row_caches = OrderedDict()
_row_cache_lock = Lock()
_log = logging.getLogger(__name__)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def _digest(value):
    return sha256(_encode(value).encode()).hexdigest()


class CollectionReplay:
    """Persist service-authored replay only; workspace files never supply cache data."""

    def __init__(self, directory, environment):
        access = current_access()
        documents = environment.get('_collection_documents')
        self.documents = documents if documents is not None and documents.access == access else None
        self.key = (access.scope, access.root_path, str(Path(directory).resolve())) if access else None
        self.access_key = _digest([asdict(access.scope), access.root_path]) if access else None
        self.entries = None
        self.revision = 0
        self.pending = {}
        self.receipt_keys = {}
        self.template_keys = {}
        self.contract = None

    def key_for(self, template, row, base, receipt, seed):
        if self.key is None:
            return None
        if self.contract is None:
            # Production may replace code without changing the model template version.
            # Bind the entry to the loaded local validation implementation as well.
            source = Path(__file__).resolve().parents[2]
            paths = [source / 'pipelines/benchmark/execution/production_stages.py']
            for package in ('dataset_authoring', 'task_catalog'):
                paths.extend(sorted((source / 'capabilities' / package).rglob('*.py')))
            try:
                self.contract = _digest([_ROW_CONTRACT, [[str(path.relative_to(source)), *file_version(path)]
                                                        for path in paths]])
            except OSError:
                return None
        try:
            rkey = id(receipt)
            if rkey not in self.receipt_keys:
                self.receipt_keys[rkey] = (receipt, _digest(receipt))
            tid = template['id']
            if tid not in self.template_keys:
                self.template_keys[tid] = _digest(template)
            identity = (self.contract, self.access_key, str(base), self.template_keys[tid],
                        self.receipt_keys[rkey][1], seed, row)
            return _digest(identity)
        except (TypeError, ValueError, UnicodeError):
            return None

    def _load(self):
        if self.entries is not None:
            return
        self.entries = {}
        if self.documents is None:
            with _row_cache_lock:
                self.entries = dict(_row_caches.get(self.key, {}))
            return
        from sqlalchemy.exc import SQLAlchemyError
        from storage.access_documents import DocumentConflict, read_document

        doc = self.documents
        try:
            result = read_document(doc.engine, doc.access.scope, doc.key, _ROW_CACHE_DOCUMENT)
        except (DocumentConflict, SQLAlchemyError):
            _log.warning('Collection replay cache read failed', exc_info=True)
            return
        if result is not None:
            self.revision = result['revision']
            if result['document'].get('contract') == _ROW_CONTRACT:
                self.entries = result['document']['rows']

    def get(self, key, versions):
        if key is None or versions is None:
            return None
        self._load()
        cached = self.pending.get(key) or self.entries.get(key)
        if cached and cached['versions'] == versions:
            # Results are per-row JSON values. A later publication must not alter the cache.
            return json.loads(cached['result'])

    def remember(self, key, before, accepted_versions, result):
        if key is None or before is None or any(before.get(name) != stamp for name, stamp in accepted_versions.items()):
            return
        try:
            if any(file_version(name) != stamp for name, stamp in before.items()):
                return
            entry = {'versions': before, 'result': _encode(result)}
            if len(_encode(entry)) <= _ROW_VALUE_BYTES:
                self.pending[key] = entry
        except (OSError, ValueError, TypeError, UnicodeError):
            return

    def flush(self):
        if not self.pending:
            return
        self._load()
        rows, size = {}, 0
        entries = {**self.entries, **self.pending}
        for key in reversed(entries):
            entry = entries[key]
            size += len(key) + len(_encode(entry))
            if size > _ROW_CACHE_BYTES or len(rows) >= _ROW_CACHE_COUNT:
                break
            rows[key] = entry
        rows = dict(reversed(rows.items()))
        if self.documents is None:
            with _row_cache_lock:
                _row_caches[self.key] = rows
                _row_caches.move_to_end(self.key)
                while len(_row_caches) > 4:
                    _row_caches.popitem(last=False)
            return
        from sqlalchemy.exc import SQLAlchemyError
        from storage.access_documents import DocumentConflict, write_document

        doc = self.documents
        try:
            write_document(doc.engine, doc.access.scope, doc.key, _ROW_CACHE_DOCUMENT,
                           {'contract': _ROW_CONTRACT, 'rows': rows}, expected_revision=self.revision)
        except DocumentConflict:
            pass  # Another validation wrote newer results. The cache is optional.
        except SQLAlchemyError:
            _log.warning('Collection replay cache write failed', exc_info=True)
