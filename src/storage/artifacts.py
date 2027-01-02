"""Small JSON artifacts with atomic replacement for concurrent readers.

Each file update is atomic. A workflow still needs an execution lock to
coordinate changes to several files and external services.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import sys

if __package__:
    from service_access.processes import terminate_process_tree
    from storage.json_io import atomic_text as atomic_text, write_json, write_jsonl
else:
    from processes import terminate_process_tree
    from json_io import atomic_text as atomic_text, write_json, write_jsonl


# Read JSON files compatible with UTF-8 BOM and return the parsed value.
def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


# Parse non-empty JSONL records line by line, supporting UTF-8 BOM.
def read_jsonl(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        return [json.loads(line) for line in stream if line.strip()]


read = read_json
rows = read_jsonl
write = write_json
jsonl = write_jsonl


# Launch the Python script specified in the startup configuration, log the command and stdout/stderr, and check for timeouts and exit codes.
def run(script, argv, directory, *, config=None, env=None, timeout=600, name=None, accepted=(0,)):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stem = name or Path(script).stem
    command = list((config or {}).get('python_command', [sys.executable])) + [str(script), *map(str, argv)]
    write(directory/(stem+'.command.json'), {'command':command})
    with (directory/(stem+'.stdout.log')).open('w',encoding='utf-8') as out, (directory/(stem+'.stderr.log')).open('w',encoding='utf-8') as err:
        kwargs = {'start_new_session': True} if os.name != 'nt' else {
            'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
        result = subprocess.Popen(
            command, cwd=directory,
            env={**os.environ, 'PYTHONUTF8': '1', **(env or {})},
            stdout=out, stderr=err, **kwargs,
        )
        try:result.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate_process_tree(result)
            raise
    write(directory/(stem+'.exit.json'), {'exit_code':result.returncode})
    if result.returncode not in accepted:
        tail=(directory/(stem+'.stderr.log')).read_text(encoding='utf-8')[-3000:]
        tail+=(directory/(stem+'.stdout.log')).read_text(encoding='utf-8')[-2000:]
        raise RuntimeError(f'{stem} exited {result.returncode}; logs: {directory}; {tail}')
    return result.returncode


# Build a record index by specified fields, raising an error immediately on missing or duplicate identities.
def unique(values, key='id'):
    result={}
    for row in values:
        raw_identity = row.get(key)
        identity = str(raw_identity) if raw_identity is not None else ""
        if not identity.strip() or identity in result:
            raise ValueError(f'Missing or duplicate {key}: {identity}')
        result[identity]=row
    return result


# Traverse objects or arrays according to RFC 6901 JSON pointers, handling escaped key names.
def select(raw, pointer):
    if not isinstance(pointer, str) or (pointer and not pointer.startswith('/')):
        raise ValueError('Selectors use RFC 6901 JSON pointers')
    value = raw
    for part in pointer.split('/')[1:]:
        if re.search(r'~(?![01])', part):
            raise ValueError('Invalid RFC 6901 escape in selector')
        part = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, list):
            if not re.fullmatch(r'0|[1-9][0-9]*', part):
                raise ValueError('Invalid RFC 6901 array index')
            value = value[int(part)]
        else:
            value = value[part]
    return value
