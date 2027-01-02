"""Content versions for the control inputs consumed by one package."""
from hashlib import blake2s
import json
from pathlib import Path

from capabilities.dataset_authoring.control_files import CONTROL_ROLES, read_control_file, unwrap_control_pair
from service_access.access_scope import current_access


def merge_controls(saved, updates):
    """Allow a role delta only between two unambiguous inline pairs."""
    roles = set(CONTROL_ROLES)
    merged = dict(saved)
    for item, patch in updates.items():
        prior = saved.get(item)
        if (isinstance(prior, dict) and prior.keys() <= roles
                and isinstance(patch, dict) and patch and patch.keys() < roles):
            patch = {**prior, **patch}
        merged[item] = patch
    return merged


def _fingerprint(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    return blake2s(data, digest_size=16).hexdigest()


def control_version(value, products, workspace, cache):
    """Follow only the batch, pair and role references, never paths in a native record.

    Cache lifetime is a single queue refresh. Leave malformed inputs to the actual
    validator. A repaired reference must wake its owner even under the same name.
    """
    access = current_access()
    root = Path(access.root_path if access else workspace or '.').absolute()

    def load(parent, name):
        path = parent / name
        try:
            return read_control_file(root, path, cache)
        except (ValueError, OSError, RuntimeError):
            return None, path.parent

    def reference(row, *, role=False):
        if isinstance(row, str):
            return row
        keys = {'path', 'task_id', 'revision', 'kind'} if role else {'path'}
        if isinstance(row, dict) and row.keys() <= keys and isinstance(row.get('path'), str):
            return row['path']

    batch = value if isinstance(value, str) else None
    parent = root
    if batch:
        value, parent = load(root, batch)
    if not isinstance(value, dict):
        return _fingerprint([batch, value])

    owned = set(value)
    if products and all('item_ids' in product for product in products):
        owned = owned.intersection(item for product in products for item in product['item_ids'])
    if not owned:
        return None if value else _fingerprint([batch, value])

    records = {}
    for item in owned:
        pair = value[item]
        base = parent
        parts = [pair]
        if name := reference(pair):
            pair, base = load(parent, name)
            parts.append(pair)
        try:
            pair = unwrap_control_pair(item, pair)
        except ValueError:
            records[item] = parts
            continue
        for role in CONTROL_ROLES:
            if name := reference(pair.get(role), role=True):
                parts.append([role, load(base, name)[0]])
        records[item] = parts
    return _fingerprint([str(parent), records])
