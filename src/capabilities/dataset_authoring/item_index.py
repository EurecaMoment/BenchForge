"""Write delivered JSONL with a compact random-access index for item review."""
import json
import os
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile


_OFFSET = struct.Struct('<Q')


def write_indexed(path, records):
    from storage.json_io import atomic_text
    from service_access.access_scope import current_access
    from storage.operation_outputs import trusted_output_path
    from storage.confined_files import open_write

    path = Path(path)
    index = path.with_suffix('.offsets')
    offsets = bytearray()
    offset = 0
    with atomic_text(path) as stream:
        for record in records:
            text = json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n'
            offsets.extend(_OFFSET.pack(offset))
            offset += len(text.encode('utf-8'))
            stream.write(text)
    access = current_access()
    if access and path.resolve().is_relative_to(Path(access.root_path)) and not trusted_output_path(index):
        with open_write(access.root_path, index) as stream:
            stream.write(offsets)
    else:
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(offsets)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(index)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def indexed_item(path, item_id, first_id=0):
    path = Path(path)
    offsets = path.with_suffix('.offsets')
    if offsets.is_file() and isinstance(item_id, str) and item_id.startswith('item_'):
        from service_access.access_scope import current_access, workspace_path
        from storage.operation_outputs import trusted_output_path
        try:
            local = int(item_id.removeprefix('item_')) - first_id
        except ValueError:
            local = -1
        if 0 <= local < offsets.stat().st_size // _OFFSET.size:
            if current_access() and not trusted_output_path(offsets):
                offsets = workspace_path(offsets)
            with offsets.open('rb') as stream:
                stream.seek(local * _OFFSET.size)
                offset = stream.read(_OFFSET.size)
            if len(offset) == _OFFSET.size:
                with path.open('rb') as stream:
                    stream.seek(_OFFSET.unpack(offset)[0])
                    line = stream.readline()
                if line:
                    try:
                        value = json.loads(line)
                    except (UnicodeError, ValueError):
                        value = {}
                    if isinstance(value, dict) and value.get('item_id') == item_id:
                        return value
    # Old S4 datasets and an interrupted index update remain readable.
    with path.open(encoding='utf-8-sig') as stream:
        for line in stream:
            if line.strip():
                value = json.loads(line)
                if value.get('item_id') == item_id:
                    return value
    return None
