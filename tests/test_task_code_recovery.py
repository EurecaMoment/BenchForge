"""Task-code retries and output scans retain identity across backend generations."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from unittest.mock import Mock, patch

import pytest

from database.access import AccessScope
from server import task_code_jobs as jobs
from server import task_workspace as task
from service_access.access_scope import TrustedAccess, access_context
from storage.confined_files import open_directory
from storage.json_io import write_json


def access(root, session='original', generation=1):
    return TrustedAccess(AccessScope('host', session, session, 'owner', generation, 1), str(root))


def finished(root, job):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        reply = task.task_code_status(job, artifact_root=root)
        if reply['state'] not in ('queued', 'running'):
            return reply
        time.sleep(.01)
    raise AssertionError('Background fixture did not finish')


def test_retry_after_cache_loss_returns_original_frozen_job(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    proceed = Event()
    entered = Event()
    original_popen = subprocess.Popen

    def execute(command, **options):
        entered.set()
        assert proceed.wait(3)
        options['stdout'].write(b'original result')
        return Mock(returncode=0)

    with (access_context(access(workspace)), patch('shutil.which', return_value='/usr/bin/bwrap'),
          patch('server.task_workspace.subprocess.Popen', side_effect=execute) as launch):
        try:
            original = task.submit_task_code(private, 'sample', 'print(1)', request_key='stable')
            assert entered.wait(3)
            with patch('subprocess.Popen', original_popen):
                other = subprocess.run([
                    sys.executable, '-c',
                    'import json,sys; from server.task_workspace import submit_task_code; '
                    'from service_access.access_scope import TrustedAccess,access_context; '
                    'from database.access import AccessScope; '
                    'a=TrustedAccess(AccessScope("host","original","original","owner",1,1),sys.argv[1]); '
                    '\nwith access_context(a): print(json.dumps(submit_task_code(sys.argv[2],"sample","print(1)",request_key="stable")))',
                    str(workspace), str(private),
                ], check=True, capture_output=True, text=True, timeout=10)
            replay = json.loads(other.stdout)
            assert replay['job_id'] == original['job_id']
            with pytest.raises(ValueError, match='different frozen'):
                task.submit_task_code(private, 'sample', 'print(2)', request_key='stable')
        finally:
            proceed.set()
        done = finished(private, original['job_id'])
        assert done['result']['stdout'] == 'original result'
        assert task.submit_task_code(private, 'sample', 'print(1)', request_key='stable')['job_id'] == original['job_id']
        assert launch.call_count == 1


def test_shared_capacity_includes_other_process_records_and_keeps_reads_available(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    identity = jobs.process_identity(os.getpid())
    with jobs.journal(private) as directory:
        for index in range(task._BACKGROUND_ACTIVE_LIMIT):
            owner = task._owner_document((access(workspace, str(index)).scope, str(workspace), None))
            write_json(directory / ('task-code-' + f'{index:032x}' + '.json'), {
                'owner': owner, 'process': identity,
                'reply': {'job_id': 'task-code-' + f'{index:032x}', 'state': 'running',
                          'started_at': time.time(), 'timeout_seconds': 30},
            })
    with access_context(access(workspace, 'third')):
        with patch('server.task_workspace.subprocess.Popen') as launch:
            queued = task.submit_task_code(private, 'sample', 'pass')
            assert queued['state'] == 'queued'
        launch.assert_not_called()


@pytest.mark.parametrize('executor', ['retired-process', None])
def test_executor_recovers_private_outcome_and_never_replays(tmp_path, executor):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    owner = access(workspace)
    job_id, call_id = 'task-code-' + 'a' * 32, 'code_' + 'b' * 12
    stamp = time.time()
    reply = {'job_id': job_id, 'call_id': call_id, 'state': 'running', 'started_at': stamp, 'timeout_seconds': 30}
    document_owner = [asdict(owner.scope), str(workspace), None]
    with jobs.journal(private) as directory:
        write_json(directory / (job_id + '.json'), {
            'owner': document_owner, 'process': [os.getpid(), executor or jobs.process_start(os.getpid())], 'reply': reply})
        write_json(jobs.result_path(private, call_id), {
            'owner': document_owner, 'finished_at': stamp + .1,
            'result': {'returncode': 0, 'timed_out': False, 'stdout': 'accepted result'},
        })
    with access_context(owner), patch('server.task_workspace.subprocess.Popen') as launch:
        recovered = task.task_code_status(job_id, artifact_root=private)
        assert recovered['state'] == 'succeeded'
        assert recovered['result']['stdout'] == 'accepted result'
    launch.assert_not_called()
    with access_context(access(workspace, generation=2)), pytest.raises(ValueError, match='unavailable'):
        task.task_code_status(job_id, artifact_root=private)


def test_live_child_keeps_slot_and_missing_outcome_is_explicitly_interrupted(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    owner = access(workspace)
    job_id = 'task-code-' + 'c' * 32
    record = {
        'owner': [asdict(owner.scope), str(workspace), None],
        'process': [os.getpid(), 'retired'], 'execution': jobs.process_identity(os.getpid()),
        'reply': {'job_id': job_id, 'state': 'running', 'started_at': time.time(), 'timeout_seconds': 30},
    }
    with jobs.journal(private) as directory:
        path = directory / (job_id + '.json')
        write_json(path, record)
    with access_context(owner):
        assert task.task_code_status(job_id, artifact_root=private)['state'] == 'running'
        record['execution'] = [os.getpid(), 'retired-child']
        write_json(path, record)
        result = task.task_code_status(job_id, artifact_root=private)
        assert result['state'] == 'interrupted'
        assert 'new request_key' in result['error']


def test_artifacts_page_past_scan_budget_and_result_limit_without_duplicates(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    old = workspace / 'old'
    old.mkdir()
    for index in range(10005):
        file = old / f'old-{index:05}'
        file.write_bytes(b'')
        os.utime(file, (0, 0))
    for index in range(113):
        (workspace / f'z-new-{index:03}').write_bytes(b'new')
    cursor, found, pages = None, [], 0
    with open_directory(workspace) as descriptor:
        while True:
            page = task._artifact_page(descriptor, workspace, 1, 'code_fixture', cursor=cursor, limit=31)
            found.extend(row['file'] for row in page['artifacts'])
            pages += 1
            if not page['has_more']:
                break
            assert page['next_cursor'] != cursor
            cursor = page['next_cursor']
    assert pages > 4
    assert len(found) == len(set(found)) == 113


def test_artifact_entry_uses_private_owner_and_pinned_directory_identity(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    owner = access(workspace)

    def execute(command, **options):
        task_folder = workspace / 'tasks/sample/work'
        for index in range(53):
            (task_folder / f'output-{index:02}').write_bytes(b'draft')
        return Mock(returncode=0)

    with (access_context(owner), patch('shutil.which', return_value='/usr/bin/bwrap'),
          patch('server.task_workspace.subprocess.Popen', side_effect=execute)):
        result = task.run_task_code(private, 'sample', 'pass')
        assert len(result['artifacts']) == 50
        page = task.task_code_request(private, {'action': 'artifacts', 'call_id': result['call_id'],
                                               'cursor': result['next_cursor']})
        assert len(page['artifacts']) == 3
        assert page['has_more'] is False
        folder = Path(result['workspace_path'])
        folder.rename(folder.with_name('prior'))
        folder.mkdir()
        with pytest.raises(PermissionError, match='changed'):
            task.task_code_artifacts(private, result['call_id'])
    with access_context(access(workspace, session='foreign')), pytest.raises(ValueError, match='unavailable'):
        task.task_code_artifacts(private, result['call_id'])


def test_concurrent_processes_share_the_global_admission_limit(tmp_path):
    import select

    release = tmp_path / 'release'
    private = tmp_path / 'private'
    program = r'''
import json,sys,time
from pathlib import Path
from threading import Event
from unittest.mock import Mock,patch
from database.access import AccessScope
from server.task_workspace import submit_task_code
from service_access.access_scope import TrustedAccess,access_context
root,private,start,release,session=sys.argv[1:]
a=TrustedAccess(AccessScope('host',session,session,'owner',1,1),root)
def wait_for_marker(marker):
    deadline=time.monotonic()+45
    while not Path(marker).exists():
        if time.monotonic()>=deadline:
            raise TimeoutError(marker)
        time.sleep(.01)

entered = Event()
def execute(*args,**kwargs):
    entered.set()
    wait_for_marker(release)
    return Mock(returncode=0)

wait_for_marker(start)
with access_context(a),patch('shutil.which',return_value='/usr/bin/bwrap'),patch('server.task_workspace.subprocess.Popen',side_effect=execute):
    try:
        reply=submit_task_code(private,'sample','pass',request_key='stable')
    except ValueError as error:
        reply={'error':str(error)}
    # Keep the launcher patched until the worker actually holds its slot.
    if reply.get('state') == 'running' and not entered.wait(5):
        raise TimeoutError('Worker did not enter the test executor')
    print(json.dumps(reply),flush=True)
    wait_for_marker(release)
'''
    clients = []
    starts = []
    try:
        for index in range(3):
            workspace = tmp_path / f'conversation-{index}'
            workspace.mkdir()
            start = tmp_path / f'start-{index}'
            starts.append(start)
            clients.append(subprocess.Popen([sys.executable, '-c', program, str(workspace), str(private),
                                             str(start), str(release), f'parallel-{index}'],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        replies = []
        # Admit clients in order while keeping every admitted executor active.
        for start, client in zip(starts, clients, strict=True):
            start.touch()
            assert select.select([client.stdout], [], [], 10)[0], 'Missing task submission receipt'
            line = client.stdout.readline()
            assert line, client.stderr.read()
            replies.append(json.loads(line))
        assert all('job_id' in reply for reply in replies), replies
        # Check the active count in a single journal snapshot.
        with jobs.journal(private) as directory:
            states = [jobs.read_record(directory / (reply['job_id'] + '.json'))['reply']['state']
                      for reply in replies]
        assert states.count('running') == task._BACKGROUND_ACTIVE_LIMIT, states
        assert states.count('queued') == 1, states
    finally:
        release.touch()
        for start in starts:
            start.touch()
        for client in clients:
            _, errors = client.communicate(timeout=15)
            assert client.returncode == 0, errors


def test_expired_orphan_cleanup_targets_only_its_identical_process_group(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    owner = access(workspace)
    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'], start_new_session=True)
    untouched = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'], start_new_session=True)
    try:
        job_id = 'task-code-' + 'd' * 32
        record = {
            'owner': [asdict(owner.scope), str(workspace), None],
            'process': [os.getpid(), 'retired'], 'execution': jobs.process_identity(child.pid),
            'reply': {'job_id': job_id, 'state': 'running', 'started_at': time.time() - 3, 'timeout_seconds': 1},
        }
        with jobs.journal(private) as directory:
            write_json(directory / (job_id + '.json'), record)
        with access_context(owner):
            reply = task.task_code_status(job_id, artifact_root=private)
        assert reply['state'] == 'interrupted'
        assert child.wait(timeout=2) < 0
        assert untouched.poll() is None
    finally:
        for process in (child, untouched):
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=2)


def test_queued_source_is_frozen_and_adopted_after_restarting_dispatcher(tmp_path):
    from threading import Thread

    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    owner = access(workspace)
    draft = workspace / 'draft.py'
    draft.write_text('print(42)')
    with access_context(owner):
        queued = task.submit_task_code(private, 'sample', script_path='draft.py',
                                       request_key='same', service_queue=True)
        assert queued['state'] == 'queued'
        draft.write_text('print(99)')
    dispatched = []

    def execute(command, **options):
        dispatched.append(os.pread(options['pass_fds'][1], 20, 0))
        options['stdout'].write(b'42')
        return Mock(returncode=0)

    stop = Event()
    with (patch.dict('server.task_workspace._background_jobs', clear=True),
          patch('storage.access_identity.resolve_access_scope', return_value=owner.scope),
          patch('shutil.which', return_value='/usr/bin/bwrap'),
          patch('server.task_workspace.subprocess.Popen', side_effect=execute)):
        scheduler = Thread(target=task.run_task_code_queue, args=(private, None, Mock(), stop))
        scheduler.start()
        try:
            with access_context(owner):
                result = finished(private, queued['job_id'])
        finally:
            stop.set()
            scheduler.join(5)
    assert dispatched == [b'print(42)']
    assert result['state'] == 'succeeded'
    assert result['result']['stdout'] == '42'
    assert result['started_at'] >= result['queued_at']


def test_service_queue_wakes_on_submission_and_slot_release(tmp_path, monkeypatch):
    from threading import Thread

    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    owner = access(workspace)
    private = tmp_path / 'private'
    stop, waiting, release = Event(), Event(), Event()
    first, second = Event(), Event()

    class WaitForSignal(Event):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait()

    wake = WaitForSignal()
    monkeypatch.setattr(task, 'Event', lambda: wake)
    monkeypatch.setattr('storage.access_identity.resolve_access_scope', lambda *a, **kw: owner.scope)

    def execute(*args, **options):
        if not first.is_set():
            first.set()
            assert release.wait(5)
        else:
            second.set()
        return {'timed_out': False, 'returncode': 0}

    monkeypatch.setattr(task, '_run_task_code', execute)
    scheduler = Thread(target=task.run_task_code_queue, args=(private, None, Mock(), stop))
    scheduler.start()
    try:
        assert waiting.wait(5)
        with access_context(owner):
            waiting.clear()
            earlier = task.submit_task_code(private, 'sample', 'print(1)', service_queue=True)
            assert first.wait(5)
            assert waiting.wait(5)
            waiting.clear()
            later = task.submit_task_code(private, 'sample', 'print(2)', service_queue=True)
            assert waiting.wait(5)
            assert not second.is_set()
            release.set()
            assert second.wait(5)
            assert finished(private, earlier['job_id'])['state'] == 'succeeded'
            assert finished(private, later['job_id'])['state'] == 'succeeded'
    finally:
        release.set()
        stop.set()
        wake.set()
        scheduler.join(5)
    assert not scheduler.is_alive()


def test_cancel_during_start_registers_child_before_cleanup_and_reaps_it(tmp_path):
    workspace = tmp_path / 'conversation'
    workspace.mkdir()
    private = tmp_path / 'private'
    created, resume, reaped = Event(), Event(), Event()
    launch = subprocess.Popen
    children = []

    def execute(command, **options):
        child = launch([sys.executable, '-c', 'import time; time.sleep(20)'], **options)
        children.append(child)
        created.set()
        assert resume.wait(5)
        return child

    def cleanup(process):
        assert jobs.read_record(path)['execution'] == jobs.process_identity(process.pid)
        process.terminate()
        reaped.set()

    with (access_context(access(workspace)), patch('shutil.which', return_value='/usr/bin/bwrap'),
          patch('server.task_workspace.subprocess.Popen', side_effect=execute),
          patch('server.task_workspace.terminate_process_tree', side_effect=cleanup)):
        try:
            active = task.submit_task_code(private, 'launch', 'pass')
            path = task._background_record(private, active['job_id'])
            assert created.wait(3)
            counts = task.cancel_background_tasks(private, {'original': 'original'}, before=time.time())
            assert counts == {'task_code_cancelled': 0, 'task_code_pending_cancel': 1}
            assert jobs.read_record(path)['reply']['state'] == 'running'
            resume.set()
            assert reaped.wait(3)
            assert finished(private, active['job_id'])['state'] == 'canceled'
            deadline = time.monotonic() + 2
            while children[0].returncode is None and time.monotonic() < deadline:
                time.sleep(.01)
            assert children[0].returncode is not None
        finally:
            resume.set()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)


def test_cancel_recovery_keeps_live_execution_pending_and_retries(tmp_path):
    owner = (access(tmp_path).scope, str(tmp_path), None)
    path = tmp_path / 'job.json'
    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(20)'], start_new_session=True)
    try:
        identity = jobs.process_identity(child.pid)
        record = {'owner': task._owner_document(owner), 'process': [os.getpid(), 'retired'],
                  'execution': identity, 'cancel_requested': True, 'reply': {'state': 'running'}}
        write_json(path, record)
        with patch('server.task_code_jobs.os.killpg', side_effect=PermissionError):
            assert task._persist_background(path, owner, {'state': 'failed'})['state'] == 'running'
            assert jobs.reconcile(path, record)['reply']['state'] == 'running'
        assert child.poll() is None
        jobs.reconcile(path, record)
        assert child.wait(timeout=2) < 0
        assert jobs.reconcile(path, record)['reply']['state'] == 'canceled'
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=2)


def test_cancel_confirms_stubborn_group_member_exit_after_leader_ends():
    code = """
import os, signal, time
if not os.fork():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print(os.getpid(), flush=True)
time.sleep(20)
"""
    leader = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, start_new_session=True)
    try:
        member = jobs.process_identity(int(leader.stdout.readline()))
        identity = jobs.process_identity(leader.pid)
        with patch('server.task_code_jobs.os.killpg') as signal_group:
            assert jobs.stop_process([leader.pid, 'retired', identity[2]])
            assert jobs.stop_process([leader.pid, identity[1], 'previous boot'])
            signal_group.assert_not_called()
        assert leader.poll() is None
        assert jobs.stop_process(identity)
        assert leader.wait(timeout=2) < 0
        assert not jobs.process_alive(member)
    finally:
        if leader.poll() is None:
            leader.kill()
        leader.wait(timeout=2)
        leader.stdout.close()
