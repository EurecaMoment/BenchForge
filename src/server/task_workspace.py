"""Execute task Python in its Host-owned conversation workspace."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
import json
import logging
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from threading import Lock, Thread
from typing import BinaryIO
import time
import uuid

from service_access.task_paths import task_directory
from service_access.access_scope import current_access
from service_access.processes import terminate_process_tree
from service_access.task_runtime import python_command
from storage.confined_files import copy_output, open_directory, open_read, open_write


# 通过固定目录描述符列举本次执行后的草稿元数据，不打开文件内容并限制扫描规模。
def _artifacts(workspace_fd, workspace, started, call_id):
    """List draft metadata through the pinned directory without opening contents."""
    artifacts = []
    inspected = 0
    for directory, folders, files, descriptor in os.fwalk('.', dir_fd=workspace_fd, follow_symlinks=False):
        inspected += len(folders) + len(files)
        if inspected > 10000:
            break
        for name in files:
            if name.startswith(call_id):
                continue
            try:
                value = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(value.st_mode) and value.st_mtime >= started:
                relative = Path(directory) / name
                artifacts.append({'file': relative.as_posix(), 'source_path': str(workspace / relative),
                                  'bytes': value.st_size})
                if len(artifacts) >= 50:
                    return artifacts
    return artifacts


# 刷新并回卷可信输出流，再安全发布到固定工作区目录。
def _publish(workspace_fd, name, stream):
    stream.flush()
    stream.seek(0)
    copy_output(workspace_fd, stream, name)


# 校验代码及超时，在受控会话任务目录运行隔离 Python 并收集输出和草稿元数据。
@contextmanager
def _prepare_task_code(workspace_id, code, timeout_seconds, *, script_path, environment_sources, timeout_limit):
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
    if workspace_id is None or workspace_id == access.scope.workspace_id:
        workspace_id = 'scene-preview' if access.scene_assignment else 'production'
    workspace = task_directory(workspace_id)
    conversation_root = Path(access.root_path).resolve()
    call_id = "code_" + uuid.uuid4().hex[:12]
    script = workspace / (call_id + ".py")
    # Keep code and process output private until execution ends. Task-controlled
    # names cannot replace interpreter input or cause us to read host secrets.
    with (open_directory(conversation_root) as conversation_fd,
          open_directory(conversation_fd, workspace.relative_to(conversation_root)) as workspace_fd,
          tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out,
          tempfile.TemporaryFile() as err):
        if script_path is not None:
            if not isinstance(script_path, str) or Path(script_path).suffix != '.py':
                raise ValueError('script_path must name a Python file in the conversation')
            with open_read(conversation_fd, Path(script_path) if not Path(script_path).is_absolute()
                           else Path(script_path).relative_to(conversation_root)) as draft:
                raw = draft.read(8 * 1024 * 1024 + 1)
            if not 0 < len(raw) <= 8 * 1024 * 1024:
                raise ValueError('Task script must be 1 byte to 8 MiB')
            source.write(raw)
        else:
            source.write(code.encode('utf8'))
        _publish(workspace_fd, script.name, source)
        source.seek(0)
        command = python_command(workspace, script, workspace_fd=workspace_fd, script_fd=source.fileno(),
                                 conversation_root=conversation_root, conversation_fd=conversation_fd,
                                 environment_sources=environment_sources)
        yield _PreparedTaskCode(workspace_id, workspace, conversation_root, call_id, command,
                                conversation_fd, workspace_fd, source, out, err)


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


def _run_task_code(prepared, timeout_seconds):
    workspace_id, workspace = prepared.workspace_id, prepared.workspace
    call_id, conversation_root = prepared.call_id, prepared.conversation_root
    workspace_fd, conversation_fd = prepared.workspace_fd, prepared.conversation_fd
    source, out, err = prepared.source, prepared.out, prepared.err
    started, timed_out = time.time(), False
    elapsed_started = time.monotonic()
    process = subprocess.Popen(prepared.command, stdout=out, stderr=err,
        stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        start_new_session=True, pass_fds=(workspace_fd, source.fileno(), conversation_fd))
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_process_tree(process)
        process.wait(timeout=10)
    _publish(workspace_fd, call_id + '.stdout', out)
    _publish(workspace_fd, call_id + '.stderr', err)
    out.seek(0)
    err.seek(0)
    result = {"workspace_id": workspace_id, "workspace_path": str(workspace), "call_id": call_id,
          "conversation_path": str(conversation_root),
          "returncode": process.returncode, "timed_out": timed_out,
          "elapsed_seconds": round(time.monotonic() - elapsed_started, 3),
          "stdout": out.read(12000).decode("utf8", errors="replace"),
          "stderr": err.read(6000).decode("utf8", errors="replace"),
          "artifacts": _artifacts(workspace_fd, workspace, started, call_id),
          "permissions": {"task_workspace": "read_write", "conversation_inputs": "read_only",
                          "service_source": "not_mounted",
                          "shared_assets": "authorized task copies only", "host_network": "unavailable; use production tools",
                          "gpu": "use production tools"},
          "artifact_scope": "task-authored intermediate data; never simulator or official GT"}
    with open_write(workspace_fd, call_id + '.receipt.json') as receipt:
        receipt.write(json.dumps(result, ensure_ascii=False, indent=2).encode('utf8'))
    return result


def run_task_code(artifact_root, workspace_id, code=None, timeout_seconds=60, *, script_path=None,
                  environment_sources=None):
    with _prepare_task_code(workspace_id, code, timeout_seconds, script_path=script_path,
                            environment_sources=environment_sources, timeout_limit=300) as prepared:
        return _run_task_code(prepared, timeout_seconds)


BACKGROUND_TIMEOUT_LIMIT = 3600
_BACKGROUND_ACTIVE_LIMIT = 2
_BACKGROUND_RECORD_LIMIT = 256
_BACKGROUND_RETENTION_SECONDS = 86400
_background_lock = Lock()
_background_jobs = {}
_LOG = logging.getLogger(__name__)


def _prune_background_jobs(now):
    expired = [job_id for job_id, (_, _, reply) in _background_jobs.items()
               if (finished := reply.get('finished_at')) is not None
               and finished + _BACKGROUND_RETENTION_SECONDS <= now]
    for job_id in expired:
        del _background_jobs[job_id]


def _current_job_owner():
    access = current_access()
    if access is None:
        raise PermissionError('Task code requires a verified conversation identity')
    scope = access.scope
    conversation = (scope.host_id, scope.session_id, scope.owner_id)
    owner = (scope, access.root_path, deepcopy(access.scene_assignment))
    return conversation, owner


def _finish_background_task(job_id, resources, prepared, timeout_seconds):
    try:
        with resources:
            result = _run_task_code(prepared, timeout_seconds)
        state = ('timed_out' if result['timed_out'] else 'succeeded' if result['returncode'] == 0 else 'failed')
        outcome = {'state': state, 'result': result}
    except Exception:
        _LOG.exception('Background task-code execution failed (%s)', job_id)
        outcome = {'state': 'failed', 'error': 'The isolated task could not complete.'}
    with _background_lock:
        _background_jobs[job_id][2].update(outcome, finished_at=time.time())


def submit_task_code(artifact_root, workspace_id, code=None, timeout_seconds=900, *, script_path=None,
                     environment_sources=None):
    """Start one bounded sandbox job and keep its receipt outside task-controlled files."""
    conversation, owner = _current_job_owner()
    job_id = 'task-code-' + uuid.uuid4().hex
    now = time.time()
    reply = {'job_id': job_id, 'state': 'running', 'timeout_seconds': timeout_seconds, 'started_at': now}
    with _background_lock:
        _prune_background_jobs(now)
        active = [key for key, _, job in _background_jobs.values() if 'finished_at' not in job]
        if conversation in active or len(active) >= _BACKGROUND_ACTIVE_LIMIT:
            raise ValueError('Background task-code capacity is in use. Check the running job before submitting again.')
        if len(_background_jobs) >= _BACKGROUND_RECORD_LIMIT:
            finished = ((record[2]['finished_at'], identifier) for identifier, record in _background_jobs.items()
                        if 'finished_at' in record[2])
            _, oldest = min(finished)
            del _background_jobs[oldest]
        _background_jobs[job_id] = (conversation, owner, reply)

    resources = ExitStack()
    try:
        prepared = resources.enter_context(_prepare_task_code(
            workspace_id, code, timeout_seconds, script_path=script_path,
            environment_sources=environment_sources, timeout_limit=BACKGROUND_TIMEOUT_LIMIT))
        worker = Thread(target=_finish_background_task, args=(job_id, resources, prepared, timeout_seconds),
                        name=job_id, daemon=True)
        worker.start()
    except BaseException:
        resources.close()
        with _background_lock:
            del _background_jobs[job_id]
        raise
    return task_code_status(job_id)


def task_code_status(job_id):
    """Read an active or recently finished task under the same verified access scope."""
    if not isinstance(job_id, str) or not re.fullmatch(r'task-code-[0-9a-f]{32}', job_id):
        raise ValueError('Invalid task-code job ID')
    _, owner = _current_job_owner()
    with _background_lock:
        _prune_background_jobs(time.time())
        record = _background_jobs.get(job_id)
        if record is None or record[1] != owner:
            raise ValueError('Task-code job is unavailable for this workspace')
        reply = deepcopy(record[2])
    end = reply.get('finished_at', time.time())
    reply['elapsed_seconds'] = round(max(0., end - reply['started_at']), 3)
    return reply



def task_code_request(artifact_root, value, environment_sources=None):
    """Dispatch all task-code modes through the same authorized workspace entry."""
    action = value.get('action', 'run')
    if action == 'status':
        if set(value) != {'action', 'job_id'}:
            raise ValueError('Status only accepts a task-code job ID')
        return task_code_status(value['job_id'])
    if action not in {'run', 'submit'}:
        raise ValueError('Unknown task-code action')
    execute = submit_task_code if action == 'submit' else run_task_code
    return execute(artifact_root, value.get('workspace_id'), value.get('code'),
                   value.get('timeout_seconds', 900 if action == 'submit' else 60),
                   script_path=value.get('script_path'), environment_sources=environment_sources)
