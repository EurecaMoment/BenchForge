"""Private task-code receipts shared by overlapping backend generations."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import time

from storage.file_lock import file_lock
from storage.json_io import write_json


def job_directory(root):
    directory = Path(root) / '.task-code-jobs'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


@contextmanager
def journal(root):
    directory = job_directory(root)
    with file_lock(directory / '.registry.lock'):
        yield directory


def process_start(pid):
    if type(pid) is not int or pid < 1:
        return None
    try:
        state = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
        return None if state[0] == 'Z' else state[19]
    except (FileNotFoundError, ProcessLookupError):
        return None


def process_identity(pid):
    if type(pid) is not int:
        return None
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return [pid, process_start(pid), boot]


def process_alive(identity):
    if not identity or identity[1] is None or process_start(identity[0]) != identity[1]:
        return False
    return len(identity) == 2 or identity[2] == Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def read_record(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def result_path(root, call_id):
    return job_directory(root) / (call_id + '.result.json')


def stop_process(identity):
    """Only stop a still-identical session leader created for this task."""
    if not process_alive(identity):
        return
    pid = identity[0]
    try:
        if os.getpgid(pid) != pid:
            return
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 1
        while process_alive(identity) and time.monotonic() < deadline:
            time.sleep(.05)
        if process_alive(identity):
            os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def reconcile(path, record):
    """Recover private outcomes and keep live orphan work in the capacity budget."""
    reply = record['reply']
    if reply.get('state') != 'running':
        return record
    call_id = reply.get('call_id')
    outcome = read_record(path.parent / (call_id + '.result.json')) if call_id else None
    if record.get('cancel_requested'):
        if process_alive(record.get('execution')) or (
                not record.get('execution') and process_alive(record.get('process'))):
            return record
        reply.update(state='canceled', finished_at=time.time())
    elif outcome and outcome.get('owner') == record['owner']:
        result = outcome['result']
        state = 'timed_out' if result['timed_out'] else 'succeeded' if result['returncode'] == 0 else 'failed'
        reply.update(state=state, result=result, finished_at=outcome['finished_at'])
    elif process_alive(record.get('process')):
        return record
    else:
        execution = record.get('execution')
        if process_alive(execution):
            started = record.get('execution_started_at', reply['started_at'])
            if time.time() < started + reply['timeout_seconds']:
                return record
            stop_process(execution)
            if process_alive(execution):
                return record
        reply.update(state='interrupted', finished_at=time.time(),
                     error='The executor exited before a private completion receipt. Inspect the retained workspace outputs before using a new request_key.')
    write_json(path, record)
    return record


def records(directory, *, now, retention):
    """Reconcile slots under the journal lock and prune completed old receipts."""
    found = []
    for path in sorted(directory.glob('task-code-*.json')):
        record = read_record(path)
        if record is None:
            continue
        record = reconcile(path, record)
        finished = record['reply'].get('finished_at')
        if finished is not None and finished + retention <= now:
            path.unlink()
            path.with_suffix('.py').unlink(missing_ok=True)
        else:
            found.append((path, record))
    return found
