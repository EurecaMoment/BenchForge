"""Execute task Python in its Host-owned conversation workspace."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
import base64
import json
import logging
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from threading import Event, Lock, Thread
from typing import BinaryIO
import time
import uuid

from service_access.task_paths import task_directory
from service_access.access_scope import TrustedAccess, access_context, current_access
from service_access.processes import terminate_process_tree
from capabilities.scene_authoring.task_resources import python_command
from storage.json_io import write_json
from server import task_code_jobs as task_jobs
from storage.confined_files import copy_output, open_directory, open_read, open_write


# List draft metadata after this execution via fixed directory descriptors, without opening file contents and limiting scan scale.
def _artifact_cursor(directory, name):
    return base64.urlsafe_b64encode(json.dumps([directory, name]).encode()).decode().rstrip('=')


def _cursor_position(cursor):
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 8192:
        raise ValueError('Invalid artifact cursor')
    try:
        directory, name = json.loads(base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True))
        if not isinstance(directory, str) or not isinstance(name, str):
            raise ValueError('string cursor required')
        path = Path(directory)
        if path.is_absolute() or '..' in path.parts or '/' in name or name in ('.', '..'):
            raise ValueError('relative cursor required')
    except (ValueError, TypeError, UnicodeError) as error:
        raise ValueError('Invalid artifact cursor') from error
    return path.parts, name


def _artifact_page(workspace_fd, workspace, started, call_id, *, cursor=None, limit=50):
    """Page a pinned task directory in stable order with bounded stat work."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('Artifact page limit must be 1..200')
    after = _cursor_position(cursor)
    artifacts, inspected, previous = [], 0, cursor
    for directory, folders, files, descriptor in os.fwalk('.', dir_fd=workspace_fd, follow_symlinks=False):
        folders.sort()
        for name in ['', *sorted(files)]:
            position = (Path(directory).parts, name)
            if after is not None and position <= after:
                continue
            if inspected >= 10000:
                return {'artifacts': artifacts, 'next_cursor': previous, 'has_more': True,
                        'artifact_scan_truncated': 'scan_limit'}
            inspected += 1
            previous = _artifact_cursor(directory, name)
            if not name or name.startswith(call_id):
                continue
            try:
                value = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(value.st_mode) and value.st_mtime >= started:
                relative = Path(directory) / name
                artifacts.append({'file': relative.as_posix(), 'source_path': str(workspace / relative),
                                  'bytes': value.st_size})
                if len(artifacts) >= limit:
                    return {'artifacts': artifacts, 'next_cursor': previous, 'has_more': True,
                            'artifact_scan_truncated': 'result_limit'}
    return {'artifacts': artifacts, 'next_cursor': None, 'has_more': False}


def _artifacts(workspace_fd, workspace, started, call_id):
    """Compatibility for internal callers that consume only the first page."""
    page = _artifact_page(workspace_fd, workspace, started, call_id)
    return page['artifacts'], page.get('artifact_scan_truncated')


# Flush and rewind the trusted output stream, then safely publish to the fixed workspace directory.
def _publish(workspace_fd, name, stream):
    stream.flush()
    stream.seek(0)
    copy_output(workspace_fd, stream, name)


# Validate code and timeouts, run isolated Python in the controlled session task directory, and collect output and draft metadata.
def _task_workspace_id(workspace_id, access, script_path):
    if workspace_id is not None and workspace_id != access.scope.workspace_id:
        return workspace_id
    if access.scene_assignment:
        return 'scene-preview'
    if isinstance(script_path, str):
        candidate = Path(script_path)
        if candidate.is_absolute():
            try:
                candidate = candidate.relative_to(access.root_path)
            except ValueError:
                return 'production'  # The normal script input check rejects this path.
        if (len(candidate.parts) >= 3 and candidate.parts[0] == 'tasks'
                and '..' not in candidate.parts
                and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', candidate.parts[1])):
            return candidate.parts[1]
    return 'production'


@contextmanager
def _prepare_task_code(workspace_id, code, timeout_seconds, *, script_path, environment_sources, timeout_limit, frozen_input=None, call_id=None):
    if (code is None) == (script_path is None):
        raise ValueError("Provide either inline code or script_path")
    if code is not None and (not isinstance(code, str) or not 1 <= len(code.encode('utf-8')) <= 1024 * 1024):
        raise ValueError("Inline code is limited to 1 MiB. Save large drafts and provide script_path.")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= timeout_limit:
        raise ValueError(f"timeout_seconds must be 1..{timeout_limit}")
    if not shutil.which("bwrap"):
        raise RuntimeError("Task-code sandbox requires bubblewrap (bwrap) on the backend service PATH")
    access = current_access()
    if access is None:
        raise PermissionError("Task code requires a verified conversation identity")
    workspace_id = _task_workspace_id(workspace_id, access, script_path)
    workspace = task_directory(workspace_id)
    conversation_root = Path(access.root_path).resolve()
    call_id = call_id or "code_" + uuid.uuid4().hex[:12]
    script = workspace / (call_id + ".py")
    # Keep code and process output private until execution ends. Task-controlled
    # names cannot replace interpreter input or cause us to read host secrets.
    with (open_directory(conversation_root) as conversation_fd,
          open_directory(conversation_fd, workspace.relative_to(conversation_root)) as workspace_fd,
          tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out,
          tempfile.TemporaryFile() as err):
        raw = frozen_input if frozen_input is not None else _task_source(
            conversation_fd, conversation_root, code, script_path)
        source.write(raw)
        _publish(workspace_fd, script.name, source)
        source.seek(0)
        command = python_command(workspace, script, workspace_fd=workspace_fd, script_fd=source.fileno(),
                                 conversation_root=conversation_root, conversation_fd=conversation_fd,
                                 environment_sources=environment_sources)
        yield _PreparedTaskCode(workspace_id, workspace, conversation_root, call_id, command,
                                conversation_fd, workspace_fd, source, out, err, _current_job_owner()[1])


def _task_source(conversation_fd, conversation_root, code, script_path):
    if (code is None) == (script_path is None):
        raise ValueError('Provide either inline code or script_path')
    if code is not None:
        if not isinstance(code, str) or not 1 <= len(code.encode('utf8')) <= 1024 * 1024:
            raise ValueError('Inline code is limited to 1 MiB. Save large drafts and provide script_path.')
        return code.encode('utf8')
    if not isinstance(script_path, str) or Path(script_path).suffix != '.py':
        raise ValueError('script_path must name a Python file in the conversation')
    path = Path(script_path)
    if path.is_absolute():
        path = path.relative_to(conversation_root)
    with open_read(conversation_fd, path) as draft:
        raw = draft.read(8 * 1024 * 1024 + 1)
    if not 0 < len(raw) <= 8 * 1024 * 1024:
        raise ValueError('Task script must be 1 byte to 8 MiB')
    return raw


@dataclass(frozen=True)
class _PreparedTaskCode:
    workspace_id: str
    workspace: Path
    conversation_root: Path
    call_id: str
    command: list[str]
    conversation_fd: int
    workspace_fd: int
    source: BinaryIO
    out: BinaryIO
    err: BinaryIO
    owner: tuple


def _run_task_code(prepared, timeout_seconds, *, artifact_root, on_started=None):
    workspace_id, workspace = prepared.workspace_id, prepared.workspace
    call_id, conversation_root = prepared.call_id, prepared.conversation_root
    workspace_fd, conversation_fd = prepared.workspace_fd, prepared.conversation_fd
    source, out, err = prepared.source, prepared.out, prepared.err
    started, timed_out = min(time.time(), os.fstat(source.fileno()).st_mtime), False
    elapsed_started = time.monotonic()
    limits = ('--as=' + str(1024**2 * int(os.environ.get('BENCHFORGE_TASK_CODE_MEMORY_MIB', '16384'))),
              '--fsize=' + str(1024**2 * int(os.environ.get('BENCHFORGE_TASK_CODE_FILE_MIB', '4096'))))
    limiter = shutil.which('prlimit', path='/usr/bin:/bin')
    if limiter is None:
        raise RuntimeError('Task-code execution requires the process resource limiter')
    process = subprocess.Popen([limiter, *limits, '--', *prepared.command], stdout=out, stderr=err,
        stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        start_new_session=True, pass_fds=(workspace_fd, source.fileno(), conversation_fd))
    if on_started is not None:
        try:
            on_started(process, started)
        except BaseException:
            terminate_process_tree(process)
            process.wait(timeout=10)
            raise
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_process_tree(process)
        process.wait(timeout=10)
    except BaseException:
        terminate_process_tree(process)
        raise
    _publish(workspace_fd, call_id + '.stdout', out)
    _publish(workspace_fd, call_id + '.stderr', err)
    out.seek(0)
    err.seek(0)
    page = _artifact_page(workspace_fd, workspace, started, call_id)
    result = {"workspace_id": workspace_id, "workspace_path": str(workspace), "call_id": call_id,
          "conversation_path": str(conversation_root),
          "returncode": process.returncode, "timed_out": timed_out,
          "elapsed_seconds": round(time.monotonic() - elapsed_started, 3),
          "stdout": out.read(12000).decode("utf8", errors="replace"),
          "stderr": err.read(6000).decode("utf8", errors="replace"),
          **page,
          "permissions": {"task_workspace": "read_write", "conversation_inputs": "read_only",
                          "service_source": "not_mounted",
                          "shared_assets": "authorized task copies only", "host_network": "unavailable; use production tools",
                          "gpu": "use production tools"},
          "artifact_scope": "task-authored intermediate data; never simulator or official GT"}
    scope, root, assignment = prepared.owner
    metadata = {'owner': [asdict(scope), root, assignment], 'started_at': started,
                'directory_identity': [os.fstat(workspace_fd).st_dev, os.fstat(workspace_fd).st_ino],
                'finished_at': time.time(), 'result': result}
    try:
        write_json(task_jobs.result_path(artifact_root, call_id), metadata)
    except OSError:
        _LOG.exception('Task-code result index unavailable (%s)', call_id)
        result['artifact_listing_unavailable'] = True
    try:
        with open_write(workspace_fd, call_id + '.receipt.json') as receipt:
            receipt.write(json.dumps(result, ensure_ascii=False, indent=2).encode('utf8'))
    except OSError:
        _LOG.exception('Task-code workspace receipt projection pending (%s)', call_id)
        result['receipt_projection_pending'] = True
    return result


def run_task_code(artifact_root, workspace_id, code=None, timeout_seconds=60, *, script_path=None,
                  environment_sources=None):
    with _prepare_task_code(workspace_id, code, timeout_seconds, script_path=script_path,
                            environment_sources=environment_sources, timeout_limit=300) as prepared:
        return _run_task_code(prepared, timeout_seconds, artifact_root=artifact_root)


BACKGROUND_TIMEOUT_LIMIT = 3600
_BACKGROUND_ACTIVE_LIMIT = 2
_BACKGROUND_RECORD_LIMIT = 256
_BACKGROUND_QUEUE_LIMIT = 256
_BACKGROUND_CONVERSATION_QUEUE_LIMIT = 16
_BACKGROUND_RETENTION_SECONDS = 86400
_background_lock = Lock()
_background_dispatchers = {}
_background_jobs = {}
_LOG = logging.getLogger(__name__)


def _prune_background_jobs(now):
    expired = [job_id for job_id, (_, _, reply) in _background_jobs.items()
               if (finished := reply.get('finished_at')) is not None
               and finished + _BACKGROUND_RETENTION_SECONDS <= now]
    for job_id in expired:
        del _background_jobs[job_id]
    completed = sorted((record[2]['finished_at'], job_id) for job_id, record in _background_jobs.items()
                       if 'finished_at' in record[2])
    for _, job_id in completed[:max(0, len(_background_jobs) - _BACKGROUND_RECORD_LIMIT)]:
        del _background_jobs[job_id]


def _current_job_owner():
    access = current_access()
    if access is None:
        raise PermissionError('Task code requires a verified conversation identity')
    scope = access.scope
    conversation = (scope.host_id, scope.session_id, scope.owner_id)
    owner = (scope, access.root_path, deepcopy(access.scene_assignment))
    return conversation, owner


def _background_record(root, job_id):
    return Path(root) / '.task-code-jobs' / (job_id + '.json')


_process_start = task_jobs.process_start


def _owner_document(owner):
    scope, root, assignment = owner
    return [asdict(scope), root, assignment]


def _persist_background(path, owner, reply):
    record = task_jobs.read_record(path) or {
        'owner': _owner_document(owner), 'process': task_jobs.process_identity(os.getpid())}
    if record['owner'] != _owner_document(owner):
        raise PermissionError('Task-code receipt owner changed')
    if record.get('cancel_requested'):
        if record['reply']['state'] == 'canceled' or task_jobs.execution_alive(record.get('execution')):
            return record['reply']
        reply = {**record['reply'], 'state': 'canceled', 'finished_at': time.time(),
                 'error': 'Production cancellation closed the task-code job.'}
    record['reply'] = deepcopy(reply)
    write_json(path, record)
    return reply


def _wake_background_queue(artifact_root):
    root = Path(artifact_root).resolve()
    with _background_lock:
        for wake in _background_dispatchers.get(root, ()):
            wake.set()


class TaskCodeCancelled(Exception):
    """A production stop superseded this background job."""


def cancel_background_tasks(artifact_root, family, *, before):
    """Mark owned queued jobs canceled, and stop only verified running process groups."""
    access = current_access()
    if access is None:
        raise PermissionError('Task-code cancellation requires a verified conversation')
    if not (Path(artifact_root) / '.task-code-jobs').is_dir():
        return {'task_code_cancelled': 0, 'task_code_pending_cancel': 0}
    active, count = [], 0
    with task_jobs.journal(artifact_root) as directory:
        for path, record in task_jobs.records(directory, now=time.time(), retention=_BACKGROUND_RETENTION_SECONDS):
            reply, owner = record['reply'], record['owner'][0]
            if (reply['state'] not in {'queued', 'running'} or reply['queued_at'] > before or
                    owner['host_id'] != access.scope.host_id or owner['owner_id'] != access.scope.owner_id or
                    family.get(owner['session_id']) != owner['workspace_id']):
                continue
            record['cancel_requested'] = True
            record.setdefault('cancel_requested_at', time.time())
            if reply['state'] == 'queued':
                reply.update(state='canceled', finished_at=time.time())
                count += 1
            else:
                active.append((path, record.get('execution')))
            write_json(path, record)
    for _, identity in active:
        task_jobs.stop_process(identity)
    with task_jobs.journal(artifact_root):
        for path, _ in active:
            record = task_jobs.read_record(path)
            if record and task_jobs.reconcile(path, record)['reply']['state'] == 'canceled':
                count += 1
        pending = sum(1 for path, _ in active if (record := task_jobs.read_record(path)) and record['reply']['state'] == 'running')
    _wake_background_queue(artifact_root)
    return {'task_code_cancelled': count, 'task_code_pending_cancel': pending}


def _finish_background_task(path, record, access, environment_sources, validate_access):
    reply = record['reply']
    job_id = reply['job_id']
    owner = (access.scope, access.root_path, access.scene_assignment)
    request = record['request']

    def started(process, at):
        with task_jobs.journal(path.parent.parent):
            running = task_jobs.read_record(path)
            if running is None or running['reply']['state'] != 'running':
                raise TaskCodeCancelled()
            running.update(execution=task_jobs.process_identity(process.pid), execution_started_at=at)
            write_json(path, running)
            if running.get('cancel_requested'):
                raise TaskCodeCancelled()

    try:
        if validate_access is not None:
            validate_access(access)
        with access_context(access), open_directory(access.root_path) as root_fd:
            root_info = os.fstat(root_fd)
            if record.get('root_identity') != [root_info.st_dev, root_info.st_ino]:
                raise PermissionError('The conversation directory was replaced while waiting')
            raw = path.with_suffix('.py').read_bytes()
            options = {'script_path': request['script_path'], 'environment_sources': environment_sources,
                       'timeout_limit': BACKGROUND_TIMEOUT_LIMIT, 'frozen_input': raw, 'call_id': reply['call_id']}
            with _prepare_task_code(request['workspace_id'], None if options['script_path'] else raw.decode('utf8'),
                                    reply['timeout_seconds'], **options) as prepared:
                if record['root_identity'] != [os.fstat(prepared.conversation_fd).st_dev,
                                               os.fstat(prepared.conversation_fd).st_ino]:
                    raise PermissionError('The task root changed before launch')
                result = _run_task_code(prepared, reply['timeout_seconds'], artifact_root=path.parent.parent,
                                        on_started=started)
        state = ('timed_out' if result['timed_out'] else 'succeeded' if result['returncode'] == 0 else 'failed')
        outcome = {'state': state, 'result': result}
    except TaskCodeCancelled:
        outcome = {'state': 'canceled'}
    except PermissionError:
        outcome = {'state': 'failed', 'error': 'Workspace authorization changed before queued execution.'}
    except Exception:
        _LOG.exception('Background task-code execution failed (%s)', job_id)
        outcome = {'state': 'failed', 'error': 'The isolated task could not complete.'}
    completed = {**reply, **outcome, 'finished_at': time.time()}
    try:
        with task_jobs.journal(path.parent.parent):
            completed = _persist_background(path, owner, completed)
    except OSError:
        _LOG.exception('Cannot persist completed task-code job %s', job_id)
    with _background_lock:
        if job_id in _background_jobs:
            _background_jobs[job_id][2].update(completed)
    _wake_background_queue(path.parent.parent)


def _conversation(owner):
    return tuple(owner[0][key] for key in ('host_id', 'session_id', 'owner_id'))


def _dispatch_background(artifact_root, environment_sources=None, *, owner_access=None, validate_access=None):
    from database.access import AccessScope

    with task_jobs.journal(artifact_root) as directory:
        jobs = task_jobs.records(directory, now=time.time(), retention=_BACKGROUND_RETENTION_SECONDS)
        active = [record for _, record in jobs if record['reply']['state'] == 'running']
        available = _BACKGROUND_ACTIVE_LIMIT - len(active)
        busy = {_conversation(record['owner']) for record in active}
        waiting = sorted(((path, record) for path, record in jobs if record['reply']['state'] == 'queued'),
                         key=lambda pair: (pair[1]['reply']['queued_at'], pair[0].name))
        for path, record in waiting:
            if available <= 0:
                break
            owner = record['owner']
            conversation = _conversation(owner)
            if conversation in busy:
                continue
            if owner_access is not None and owner != _owner_document(owner_access):
                # Inline dispatch honors FIFO. The service dispatcher can claim other owners.
                break
            scope, root, assignment = owner
            access = TrustedAccess(AccessScope(**scope), root, scene_assignment=assignment)
            reply = record['reply']
            reply.update(state='running', started_at=time.time())
            record['process'] = task_jobs.process_identity(os.getpid())
            write_json(path, record)
            job_id = reply['job_id']
            try:
                Thread(target=_finish_background_task, args=(path, record, access, environment_sources, validate_access),
                       name=job_id, daemon=False).start()
            except RuntimeError:
                reply['state'] = 'queued'
                reply.pop('started_at', None)
                record.pop('process', None)
                write_json(path, record)
                raise
            with _background_lock:
                if job_id in _background_jobs:
                    _background_jobs[job_id][2].update(reply)
            busy.add(conversation)
            available -= 1


def run_task_code_queue(artifact_root, environment_sources, engine, stop, *, dispatch_paused=None):
    """Re-adopt unclaimed jobs on startup and recheck the registered workspace at dispatch."""
    from storage.access_identity import resolve_access_scope

    def validate_access(access):
        scope = access.scope
        current = resolve_access_scope(engine, host_id=scope.host_id, session_id=scope.session_id,
                                       owner_id=scope.owner_id, policy_epoch=scope.policy_epoch,
                                       root_generation=scope.root_generation)
        if current != scope:
            raise PermissionError('Workspace access changed while waiting')

    root = Path(artifact_root).resolve()
    wake = Event()
    with _background_lock:
        _background_dispatchers.setdefault(root, set()).add(wake)
    try:
        while not stop.is_set():
            wake.clear()
            try:
                if dispatch_paused is None or not dispatch_paused():
                    _dispatch_background(root, environment_sources, validate_access=validate_access)
            except Exception:
                _LOG.exception('Cannot dispatch queued task code')
            # Also reconcile journal changes made by other backend processes.
            wake.wait(1)
    finally:
        with _background_lock:
            dispatchers = _background_dispatchers[root]
            dispatchers.remove(wake)
            if not dispatchers:
                del _background_dispatchers[root]


def _normalized_request(workspace_id, timeout_seconds, script_path, environment_sources):
    access = current_access()
    workspace_id = _task_workspace_id(workspace_id, access, script_path)
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= BACKGROUND_TIMEOUT_LIMIT:
        raise ValueError(f'timeout_seconds must be 1..{BACKGROUND_TIMEOUT_LIMIT}')
    path = Path(script_path) if isinstance(script_path, str) else None
    if path is not None and path.is_absolute():
        path = path.relative_to(Path(access.root_path).resolve())
    return {'workspace_id': workspace_id, 'timeout_seconds': timeout_seconds,
            'script_path': str(path) if path is not None else None,
            'environment_sources': environment_sources}


def submit_task_code(artifact_root, workspace_id, code=None, timeout_seconds=900, *, script_path=None,
                     environment_sources=None, request_key=None, service_queue=False):
    """Claim capacity and a frozen retry identity across backend generations."""
    conversation, owner = _current_job_owner()
    if request_key is not None and (not isinstance(request_key, str) or not 1 <= len(request_key) <= 200):
        raise ValueError('request_key must be a non-empty string up to 200 characters')
    request = _normalized_request(workspace_id, timeout_seconds, script_path, environment_sources)
    with open_directory(owner[1]) as descriptor:
        raw = _task_source(descriptor, Path(owner[1]).resolve(), code, script_path)
    # Validate the workspace label and capture the root identity before accepting.
    workspace = task_directory(request['workspace_id'])
    with open_directory(owner[1]) as descriptor:
        info = os.fstat(descriptor)
    root_identity = [info.st_dev, info.st_ino]
    job_id = 'task-code-' + uuid.uuid4().hex
    path = _background_record(artifact_root, job_id)
    with task_jobs.journal(artifact_root) as directory:
        jobs = task_jobs.records(directory, now=time.time(), retention=_BACKGROUND_RETENTION_SECONDS)
        if request_key is not None:
            for existing_path, record in jobs:
                if record['owner'] == _owner_document(owner) and record.get('request_key') == request_key:
                    if record.get('request') != request or existing_path.with_suffix('.py').read_bytes() != raw:
                        raise ValueError('request_key already belongs to different frozen task-code input')
                    return _status_reply(record['reply'])
        waiting = [record for _, record in jobs if record['reply']['state'] == 'queued']
        owner_waiting = sum(_conversation(record['owner']) == conversation for record in waiting)
        if len(waiting) >= _BACKGROUND_QUEUE_LIMIT or owner_waiting >= _BACKGROUND_CONVERSATION_QUEUE_LIMIT:
            raise ValueError('Task-code queue is full. Check the existing job IDs before submitting more.')
        reply = {'job_id': job_id, 'state': 'queued', 'timeout_seconds': timeout_seconds,
                 'queued_at': time.time(), 'call_id': 'code_' + uuid.uuid4().hex[:12],
                 'workspace_id': request['workspace_id'], 'workspace_path': str(workspace)}
        try:
            with path.with_suffix('.py').open('xb') as frozen:
                frozen.write(raw)
                frozen.flush()
                os.fsync(frozen.fileno())
            write_json(path, {'owner': _owner_document(owner), 'root_identity': root_identity,
                              'request_key': request_key, 'request': request, 'reply': reply})
        except BaseException:
            path.with_suffix('.py').unlink(missing_ok=True)
            raise
        with _background_lock:
            _prune_background_jobs(time.time())
            _background_jobs[job_id] = (conversation, owner, deepcopy(reply))
    if service_queue:
        _wake_background_queue(artifact_root)
    else:
        _dispatch_background(artifact_root, environment_sources, owner_access=owner)
    return task_code_status(job_id, artifact_root=artifact_root)


def _status_reply(reply):
    reply = deepcopy(reply)
    end = reply.get('finished_at', time.time())
    if 'queued_at' in reply:
        reply['queue_seconds'] = round(max(0., reply.get('started_at', end) - reply['queued_at']), 3)
    reply['elapsed_seconds'] = round(max(0., end - reply['started_at']), 3) if 'started_at' in reply else 0.0
    return reply


def task_code_status(job_id, *, artifact_root=None):
    """Read a durable job under its original verified owner and policy generation."""
    if not isinstance(job_id, str) or not re.fullmatch(r'task-code-[0-9a-f]{32}', job_id):
        raise ValueError('Invalid task-code job ID')
    _, owner = _current_job_owner()
    if artifact_root is not None:
        with task_jobs.journal(artifact_root):
            path = _background_record(artifact_root, job_id)
            persisted = task_jobs.read_record(path)
            if not persisted or persisted['owner'] != _owner_document(owner):
                raise ValueError('Task-code job is unavailable for this workspace')
            return _status_reply(task_jobs.reconcile(path, persisted)['reply'])
    with _background_lock:
        _prune_background_jobs(time.time())
        record = _background_jobs.get(job_id)
        if record is None or record[1] != owner:
            raise ValueError('Task-code job is unavailable for this workspace')
        return _status_reply(record[2])


def task_code_artifacts(artifact_root, call_id, *, cursor=None, limit=50):
    """Continue an output scan using the execution's private workspace identity."""
    if not isinstance(call_id, str) or not re.fullmatch(r'code_[0-9a-f]{12}', call_id):
        raise ValueError('Invalid task-code call ID')
    _, owner = _current_job_owner()
    saved = task_jobs.read_record(task_jobs.result_path(artifact_root, call_id))
    if not saved or saved['owner'] != _owner_document(owner):
        raise ValueError('Task-code artifacts are unavailable for this workspace')
    result = saved['result']
    workspace = Path(result['workspace_path'])
    with open_directory(owner[1], workspace) as descriptor:
        value = os.fstat(descriptor)
        if [value.st_dev, value.st_ino] != saved['directory_identity']:
            raise PermissionError('The task directory changed since execution')
        page = _artifact_page(descriptor, workspace, saved['started_at'], call_id, cursor=cursor, limit=limit)
    return {'call_id': call_id, 'workspace_id': result['workspace_id'], 'workspace_path': str(workspace), **page}


def task_code_request(artifact_root, value, environment_sources=None, *, service_queue=False):
    """Dispatch task-code operations through the same authorized workspace entry."""
    action = value.get('action', 'run')
    if action == 'screen':
        from server.candidate_screen import screen_candidates

        return screen_candidates(value)
    if action == 'status':
        if set(value) != {'action', 'job_id'}:
            raise ValueError('Status only accepts a task-code job ID')
        return task_code_status(value['job_id'], artifact_root=artifact_root)
    if action == 'artifacts':
        if not {'action', 'call_id'} <= set(value) or set(value) - {'action', 'call_id', 'cursor', 'limit'}:
            raise ValueError('Artifact listing accepts call_id, cursor and limit')
        return task_code_artifacts(artifact_root, value['call_id'], cursor=value.get('cursor'), limit=value.get('limit', 50))
    if action not in {'run', 'submit'}:
        raise ValueError('Unknown task-code action')
    if action == 'run' and 'request_key' in value:
        raise ValueError('Use action=submit for idempotent request_key execution')
    execute = submit_task_code if action == 'submit' else run_task_code
    options = {'request_key': value.get('request_key'), 'service_queue': service_queue} if action == 'submit' else {}
    return execute(artifact_root, value.get('workspace_id'), value.get('code'),
                   value.get('timeout_seconds', 900 if action == 'submit' else 60),
                   script_path=value.get('script_path'), environment_sources=environment_sources, **options)
