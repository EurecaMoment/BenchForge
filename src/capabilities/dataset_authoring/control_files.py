"""Shared JSON boundaries for batch, per-item and per-role control inputs."""
import json
from pathlib import Path

from service_access.access_scope import current_access, workspace_path
from storage.confined_files import open_read


CONTROL_ROLES = ('changed', 'invariant')


def _unique_fields(pairs):
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError(f'Duplicate control field {name!r}')
        fields[name] = value
    return fields


def decode_control_file(data):
    return json.loads(data.decode('utf-8-sig'), object_pairs_hook=_unique_fields)


def read_control_file(root, candidate, cache):
    """Resolve references from their containing file within one trusted workspace."""
    root = Path(root).resolve()
    candidate = Path(candidate)
    if not candidate.is_absolute():
        candidate = root / candidate
    access = current_access()
    path = workspace_path(candidate) if access else candidate.resolve(strict=True)
    if not path.is_relative_to(root):
        raise PermissionError('Control file is outside this workspace')
    if path not in cache:
        if access:
            with open_read(root, path) as stream:
                data = stream.read()
        else:
            data = path.read_bytes()
        cache[path] = decode_control_file(data)
    return cache[path], path.parent


def unwrap_control_pair(item, pair):
    """A single-item reference may repeat its exact authorized target once."""
    if isinstance(pair, dict) and pair.keys() == {item} and item not in CONTROL_ROLES:
        pair = pair[item]
    if not isinstance(pair, dict) or not pair:
        raise ValueError('Expected a nonempty pair with changed or invariant replay records')
    unknown = pair.keys() - set(CONTROL_ROLES)
    if unknown:
        names = ', '.join(sorted(map(str, unknown)))
        raise ValueError(f'Unexpected field(s) {names} for {item}. Use changed and invariant, '
                         'or submit a multi-item file as the whole batch')
    return pair
