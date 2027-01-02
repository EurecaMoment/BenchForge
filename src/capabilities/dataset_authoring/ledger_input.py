"""Read a single version of a workspace JSONL ledger within the authoring limits."""
from contextlib import contextmanager
from io import BytesIO, TextIOWrapper
from itertools import islice
import json
import os
from pathlib import Path

from capabilities.dataset_authoring.evidence_contract import open_workspace_source
from service_access.access_scope import current_access, workspace_path
from service_access.resource_files import open_owned_resource
from storage.file_versions import file_version, matches_version


LEDGER_LIMIT = 32 * 1024 * 1024
LEDGER_LINES = 20_000


@contextmanager
def ledger_text(source, *, expected=None):
    """Pin the opened descriptor and reject replacement during reading or parsing."""
    owner = current_access()
    path = workspace_path(source) if owner else Path(source)
    with (open_workspace_source(path) if owner else open_owned_resource(path)) as stream:
        info = os.fstat(stream.fileno())
        # Windows path stat uses creation time for ctime. An open descriptor
        # can instead report metadata-change time after an in-place revision.
        stamp = info.st_birthtime_ns if os.name == 'nt' and hasattr(info, 'st_birthtime_ns') else info.st_ctime_ns
        version = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp]
        if version != file_version(path) or expected is not None and not matches_version(path, expected):
            raise ValueError('Ledger version changed before reading')
        if info.st_size > LEDGER_LIMIT:
            raise ValueError('Ledger exceeds the supported size')
        content = stream.read(LEDGER_LIMIT + 1)
    if len(content) > LEDGER_LIMIT:
        raise ValueError('Ledger exceeds the supported size')
    with TextIOWrapper(BytesIO(content), encoding='utf-8-sig') as text:
        if next(islice(text, LEDGER_LINES, None), None) is not None:
            raise ValueError(f'Ledger supports at most {LEDGER_LINES} lines')
        text.seek(0)
        yield text, version
    if file_version(path) != version:
        raise ValueError('Ledger changed while being read')


def ledger_rows(source, expected):
    with ledger_text(source, expected=expected) as (lines, _):
        return [json.loads(line) for line in lines if line.strip()]
