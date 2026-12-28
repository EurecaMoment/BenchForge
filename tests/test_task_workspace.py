"""Keep user-installed sandbox discovery separate from the task environment."""
import os
import sys
from pathlib import Path
import json
import shutil
import subprocess
from threading import Event
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from server.task_workspace import run_task_code, submit_task_code, task_code_status
from service_access.access_scope import TrustedAccess, access_context
from database.access import AccessScope


class TaskWorkspaceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix' and shutil.which('bwrap'), 'Live bubblewrap requires Linux runner')
    def test_first_build_sdk_imports_only_mounted_helpers(self):
        import importlib.util
        for module in ('numpy', 'PIL', 'trimesh'):
            if importlib.util.find_spec(module) is None:
                self.skipTest(f'{module} absent from test interpreter')
        code = """
import importlib.util
from pathlib import Path
import sys
from benchforge_scene_builder import requires_detailed_surface
from benchforge_scene_render import linear_exposure_scale
from benchforge_scene_coverage import boundary_issues

assert sys.flags.isolated and '/run' not in sys.path and str(Path.cwd()) not in sys.path
assert sys.argv == ['/run/benchforge-task.py']
assert importlib.util.find_spec('capabilities') is None
Path('benchforge_shadow.py').touch()
assert importlib.util.find_spec('benchforge_shadow') is None
assert requires_detailed_surface({'label': 'fern'})
for prefix in ('(', chr(65288)):
    assert not requires_detailed_surface({'label': 'stand ' + prefix + 'fern)'})
portal = {'id': 'p', 'position': [0, 0, 0], 'size': [0, 1, 1]}
issues = boundary_issues({'portals': [portal]})
assert issues[0]['code'] == 'invalid_portal_geometry'
assert issues[0]['field'] == '/portals/0/size'
"""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))
            with access_context(access):
                result = run_task_code(root, 'scene-preview', code)
            self.assertEqual(result['returncode'], 0, result['stderr'])

    # Verify that isolated commands separately mount session read-only inputs and task writable output namespaces.
    def test_command_preserves_conversation_input_and_task_output_namespaces(self):
        from capabilities.scene_authoring.task_resources import python_command

        with TemporaryDirectory() as temporary, patch('shutil.which', return_value='/usr/bin/bwrap'):
            root = Path(temporary).resolve()
            task = root / 'tasks/sample/work'
            script = task / 'code.py'
            command = python_command(task, script, workspace_fd=10, script_fd=11,
                                     conversation_root=root, conversation_fd=12)
            self.assertEqual(command[command.index('--ro-bind-fd') + 1:command.index('--ro-bind-fd') + 3],
                             ['12', str(root)])
            self.assertEqual(command[command.index('--bind-fd') + 1:command.index('--bind-fd') + 3],
                             ['10', str(task)])
            self.assertEqual(command[command.index('--chdir') + 1], str(task))
            self.assertEqual(command[command.index('BENCHFORGE_WORKSPACE_ROOT') + 1], str(root))
            self.assertEqual(command[command.index('BENCHFORGE_TASK_OUTPUT_DIR') + 1], str(task))
            with self.assertRaises(PermissionError):
                python_command(root.parent / 'other', root.parent / 'other/code.py',
                               workspace_fd=10, script_fd=11, conversation_root=root, conversation_fd=12)

    # Verify that launching the executor from user installation locations does not leak service environment variables.
    @unittest.skipUnless(os.name == 'posix', 'Task-code execution requires Linux descriptors')
    def test_user_installed_runner_does_not_leak_service_environment(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            bindir = root / "bin"
            bindir.mkdir()
            executable = bindir / ("bwrap.exe" if os.name == "nt" else "bwrap")
            executable.touch()
            executable.chmod(0o755)
            artifacts = root / "artifacts"
            artifacts.mkdir()
            process = Mock(returncode=0)
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(root))
            with (
                patch.dict(os.environ, {"PATH": str(bindir), "SERVICE_SECRET": "fixture"}),
                patch("server.task_workspace.subprocess.Popen", return_value=process) as popen,
                access_context(access),
            ):
                result = run_task_code(artifacts, "sandbox-check", "print('ok')")
            args, kwargs = popen.call_args
            sandbox = args[0].index('--') + 1
            self.assertEqual(Path(args[0][sandbox]), executable)
            self.assertIn('--as=' + str(16 * 1024**3), args[0][:sandbox])
            self.assertIn("--unshare-all", args[0])
            self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
            self.assertEqual(result["returncode"], 0)
            self.assertNotIn('/harness', args[0])
            self.assertNotIn('/assets', args[0])
            self.assertNotIn('--ro-bind / /', ' '.join(args[0]))
            self.assertEqual(len(kwargs['pass_fds']), 3)
            self.assertEqual(args[0][args[0].index('--bind-fd') + 1], str(kwargs['pass_fds'][0]))
            self.assertEqual(args[0][args[0].index('--ro-bind-data') + 1], str(kwargs['pass_fds'][1]))
            self.assertEqual(args[0][args[0].index('--ro-bind-fd') + 1], str(kwargs['pass_fds'][2]))
            self.assertEqual(args[0][args[0].index('--ro-bind-fd') + 2], str(root))
            self.assertIn('/run/benchforge-task.py', args[0])

    # Verify that links in standard output, errors, and receipts cannot rewrite external targets.
    @unittest.skipUnless(os.name == 'posix', 'Task-code execution requires Linux descriptors')
    def test_output_and_receipt_symlinks_never_touch_external_targets(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            victim = root / 'private.txt'
            victim.write_text('service-secret')
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))

            # Create external links for each output during simulated execution to reproduce task artifact replacement races.
            def execute(command, **kwargs):
                task = workspace / 'tasks/sample/work'
                script = next(task.glob('code_*.py'))
                for suffix in ('.stdout', '.stderr', '.receipt.json'):
                    script.with_suffix(suffix).symlink_to(victim)
                kwargs['stdout'].write(b'expected output')
                return Mock(returncode=0)

            with (access_context(access), patch('shutil.which', return_value='/usr/bin/bwrap'),
                  patch('server.task_workspace.subprocess.Popen', side_effect=execute)):
                result = run_task_code(root, 'sample', 'print(1)')
            self.assertEqual(victim.read_text(), 'service-secret')
            self.assertEqual(result['stdout'], 'expected output')
            self.assertNotIn('service-secret', json.dumps(result))
            task = Path(result['workspace_path'])
            self.assertFalse((task / (result['call_id'] + '.receipt.json')).is_symlink())

    # Verify that replacing the task directory during runtime does not redirect mounts or artifact publication.
    @unittest.skipUnless(os.name == 'posix', 'Task-code execution requires Linux descriptors')
    def test_directory_replacement_does_not_redirect_output_or_mount(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            outside = root / 'outside'
            outside.mkdir()
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))

            # Rename the task directory and replace it with an external link to simulate directory replacement during execution.
            def execute(command, **kwargs):
                task = workspace / 'tasks/sample/work'
                original = task.with_name('original')
                task.rename(original)
                task.symlink_to(outside, target_is_directory=True)
                pinned = kwargs['pass_fds'][0]
                self.assertEqual(os.fstat(pinned).st_ino, original.stat().st_ino)
                self.assertEqual(command[command.index('--bind-fd') + 1], str(pinned))
                kwargs['stdout'].write(b'pinned output')
                return Mock(returncode=0)

            with (access_context(access), patch('shutil.which', return_value='/usr/bin/bwrap'),
                  patch('server.task_workspace.subprocess.Popen', side_effect=execute)):
                result = run_task_code(root, 'sample', 'print(1)')
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(result['stdout'], 'pinned output')
            self.assertTrue((workspace / 'tasks/sample/original' / (result['call_id'] + '.receipt.json')).is_file())

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('bwrap'), 'Linux task runtime required')
    def test_native_workers_and_nested_scripts_share_the_sandbox_cpu_budget(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))
            before = os.sched_getaffinity(0)
            code = '''
import os, subprocess, sys
pool = os.sched_getaffinity(0)
assert len(pool) == int(os.environ['OMP_NUM_THREADS'])
assert int(os.environ['OPENBLAS_NUM_THREADS']) <= min(len(pool), 2)
child = 'import os; print(sorted(os.sched_getaffinity(0)))'
assert subprocess.check_output([sys.executable, '-I', '-c', child], text=True).strip() == str(sorted(pool))
print(len(pool))
'''
            with access_context(access):
                result = run_task_code(root, 'worker-budget', code)
            self.assertEqual(result['returncode'], 0, result['stderr'])
            self.assertEqual(int(result['stdout']), min(12, len(before)))
            self.assertEqual(os.sched_getaffinity(0), before)

    # Verify real isolated runs can still import NumPy while rejecting reads of service-private files.
    @unittest.skipUnless(os.name == 'posix' and shutil.which('bwrap'), 'Live bubblewrap requires Linux runner')
    def test_real_runtime_keeps_numpy_and_denies_service_files(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest('NumPy is absent from the test interpreter')
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            secret = root / 'service-secret.txt'
            secret.write_text('private')
            access = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))
            code = ("import numpy as np\nfrom pathlib import Path\n"
                    f"assert not Path({str(secret)!r}).exists()\n"
                    "np.save('array.npy', np.arange(4))\nprint(int(np.arange(4).sum()))\n")
            with access_context(access):
                result = run_task_code(root, 'numpy-check', code)
            self.assertEqual(result['returncode'], 0, result['stderr'])
            self.assertEqual(result['stdout'].strip(), '6')
            self.assertTrue(any(row['file'] == 'array.npy' for row in result['artifacts']))

    # Verify that real runs can read current session inputs and return paths reusable by subsequent owned tools.
    @unittest.skipUnless(os.name == 'posix' and shutil.which('bwrap'), 'Live bubblewrap requires Linux runner')
    def test_real_runtime_reads_conversation_inputs_and_returns_reusable_paths(self):
        from capabilities.asset_generation.generation import GenerationTools
        from capabilities.scene_authoring.program_submission import read_program_document

        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = root / 'session-a'
            workspace.mkdir()
            sibling = workspace / 'tasks/prepare/work'
            sibling.mkdir(parents=True)
            source = sibling / 'mesh.obj'
            source.write_text('v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n')
            other = root / 'session-b'
            other.mkdir()
            (other / 'secret.json').write_text('{"private":true}')
            service = root / 'service.py'
            service.write_text('private_service_code = True')
            access = TrustedAccess(AccessScope('host', 'session-a', 'workspace-a', 'owner', 1, 1), str(workspace))
            code = ("from pathlib import Path\nimport json\n"
                    f"source = Path({str(source)!r})\n"
                    "assert source.read_text().startswith('v 0 0 0')\n"
                    "try:\n    source.write_text('changed')\n"
                    "except OSError:\n    pass\n"
                    "else:\n    raise AssertionError('conversation input was writable')\n"
                    f"assert not Path({str(other / 'secret.json')!r}).exists()\n"
                    f"assert not Path({str(service)!r}).exists()\n"
                    "Path('scene.json').write_text(json.dumps({'objects':[]}))\n"
                    "Path('mesh.obj').write_bytes(source.read_bytes())\n")
            with access_context(access):
                result = run_task_code(root / 'private', 'consume', code)
                self.assertEqual(result['returncode'], 0, result['stderr'])
                files = {row['file']: row['source_path'] for row in result['artifacts']}
                submitted = read_program_document(root / 'private', files['scene.json'])
                self.assertEqual(submitted['program'], {'objects': []})
                imported = GenerationTools(root / 'private').source_path(files['mesh.obj'])
                self.assertEqual(imported.read_bytes(), source.read_bytes())
                self.assertEqual(result['conversation_path'], str(workspace))
            for file in (root / 'private').rglob('*'):
                if file.is_file():
                    file.chmod(0o600)

    # Verify that task code execution requires host-verified identity.
    def test_task_code_requires_host_identity(self):
        with patch('server.task_workspace.shutil.which', return_value='/usr/bin/bwrap'):
            with self.assertRaises(PermissionError):
                run_task_code('/tmp', 'sample', 'print(1)')

    # Verify that failure occurs before writing scripts or starting tasks if the isolated executor is missing.
    def test_missing_runner_fails_before_writing_or_starting_task(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.dict(os.environ, {"PATH": str(root)}),
                patch("server.task_workspace.subprocess.Popen") as popen,
            ):
                with self.assertRaisesRegex(RuntimeError, "requires bubblewrap"):
                    run_task_code(root, "sandbox-check", "print('ok')")
            popen.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])


class BackgroundTaskWorkspaceTests(unittest.TestCase):
    def _finished(self, job_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            reply = task_code_status(job_id)
            if reply['state'] not in ('queued', 'running'):
                return reply
            time.sleep(.01)
        self.fail('Background task did not reach a terminal state')

    @unittest.skipUnless(os.name == 'posix', 'Task-code execution requires Linux descriptors')
    def test_background_contract_stays_scoped_and_freezes_script(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            draft = root / 'draft.py'
            draft.write_bytes(b'print(42)')
            access = TrustedAccess(AccessScope('host', 'background-scope', 'workspace', 'owner', 1, 1),
                                   str(root), scene_assignment={'design_id': 'room'})
            foreign = TrustedAccess(AccessScope('host', 'other-conversation', 'workspace', 'owner', 1, 1), str(root))
            stale = TrustedAccess(AccessScope('host', 'background-scope', 'workspace', 'owner', 2, 1),
                                  str(root), scene_assignment=access.scene_assignment)
            proceed = Event()

            def execute(command, **options):
                if not proceed.wait(3):
                    raise RuntimeError('Fixture did not release the sandbox process')
                self.assertEqual(os.pread(options['pass_fds'][1], 20, 0), b'print(42)')
                self.assertEqual(options['env'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
                self.assertIn('--unshare-all', command)
                self.assertEqual(command[command.index('--chdir') + 1], str(root / 'tasks/scene-preview/work'))
                options['stdout'].write(b'42\n')
                return Mock(returncode=0)

            with (access_context(access), patch('shutil.which', return_value='/usr/bin/bwrap'),
                  patch('server.task_workspace.subprocess.Popen', side_effect=execute)):
                try:
                    started = submit_task_code(root, None, timeout_seconds=900, script_path='draft.py')
                    self.assertEqual(started['state'], 'running')
                    self.assertEqual(started['timeout_seconds'], 900)
                    queued = submit_task_code(root, None, 'print(9)')
                    self.assertEqual(queued['state'], 'queued')
                    for identity in (foreign, stale):
                        with access_context(identity), self.assertRaisesRegex(ValueError, 'unavailable'):
                            task_code_status(started['job_id'])
                    draft.write_bytes(b'print(99)')
                finally:
                    proceed.set()
                reply = self._finished(started['job_id'])
            self.assertEqual(reply['state'], 'succeeded')
            self.assertEqual(reply['result']['stdout'], '42\n')
            self.assertEqual(reply['result']['workspace_id'], 'scene-preview')
            with patch.dict('server.task_workspace._background_jobs', clear=True):
                with access_context(access):
                    recovered = task_code_status(started['job_id'], artifact_root=root)
                self.assertEqual(recovered['result'], reply['result'])
                with access_context(foreign), self.assertRaisesRegex(ValueError, 'unavailable'):
                    task_code_status(started['job_id'], artifact_root=root)


    @unittest.skipUnless(os.name == 'posix', 'Task-code execution requires Linux descriptors')
    def test_background_timeout_is_terminal_and_keeps_output_receipt(self):
        with TemporaryDirectory() as root:
            access = TrustedAccess(AccessScope('host', 'background-timeout', 'workspace', 'owner', 1, 1), root)
            process = Mock(returncode=-15)
            process.wait.side_effect = [subprocess.TimeoutExpired('bwrap', 1), -15]
            with (access_context(access), patch('shutil.which', return_value='/usr/bin/bwrap'),
                  patch('server.task_workspace.subprocess.Popen', return_value=process),
                  patch('server.task_workspace.terminate_process_tree') as terminate):
                with self.assertRaisesRegex(ValueError, '1..3600'):
                    submit_task_code(root, None, 'pass', timeout_seconds=3601)
                started = submit_task_code(root, None, 'pass', timeout_seconds=1)
                reply = self._finished(started['job_id'])
            self.assertEqual(reply['state'], 'timed_out')
            self.assertTrue(reply['result']['timed_out'])
            result = reply['result']
            self.assertTrue((Path(result['workspace_path']) / (result['call_id'] + '.receipt.json')).is_file())
            terminate.assert_called_once_with(process)

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bwrap'), 'Live bubblewrap requires Linux runner')
    def test_cancel_background_stops_running_job_and_closes_only_its_queued_work(self):
        from server.task_workspace import cancel_background_tasks
        from server import task_code_jobs

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            parent = TrustedAccess(AccessScope('host', 'parent', 'parent-ws', 'owner', 1, 1), str(workspace))
            child = TrustedAccess(AccessScope('host', 'child', 'child-ws', 'owner', 1, 1), str(workspace))
            other = TrustedAccess(AccessScope('host', 'other', 'other-ws', 'owner', 1, 1), str(workspace))
            with access_context(child):
                active = submit_task_code(root, 'cancel-running', 'import time; time.sleep(25)')
                queued = submit_task_code(root, 'cancel-queued', 'print("not launched")')
            with access_context(other):
                independent = submit_task_code(root, 'independent', 'print("ok")')
                self.assertEqual(self._finished(independent['job_id'])['state'], 'succeeded')
            path = root / '.task-code-jobs' / (active['job_id'] + '.json')
            for _ in range(150):
                execution = task_code_jobs.read_record(path).get('execution')
                if task_code_jobs.process_alive(execution):
                    break
                time.sleep(.01)
            else:
                self.fail('Sandbox process never became available for cancellation')
            family = {'parent': 'parent-ws', 'child': 'child-ws'}
            cutoff = time.time()
            with access_context(parent):
                result = cancel_background_tasks(root, family, before=cutoff)
                self.assertEqual(result, {'task_code_cancelled': 2, 'task_code_pending_cancel': 0})
                self.assertEqual(cancel_background_tasks(root, family, before=cutoff)['task_code_cancelled'], 0)
            with access_context(child):
                for row in (active, queued):
                    self.assertEqual(task_code_status(row['job_id'], artifact_root=root)['state'], 'canceled')
            self.assertFalse(task_code_jobs.process_alive(execution))

    @unittest.skipUnless(os.name == 'posix' and shutil.which('bwrap'), 'Live bubblewrap requires Linux runner')
    def test_real_background_job_returns_draft_and_stdout(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            access = TrustedAccess(AccessScope('host', 'background-real', 'workspace', 'owner', 1, 1),
                                   str(workspace))
            code = "from pathlib import Path\nPath('draft.txt').write_text('draft')\nprint(21 * 2)"
            with access_context(access):
                started = submit_task_code(root, 'model-output', code, timeout_seconds=301)
                reply = self._finished(started['job_id'])
            self.assertEqual(reply['state'], 'succeeded', reply.get('result', {}).get('stderr'))
            self.assertEqual(reply['result']['stdout'].strip(), '42')
            artifact, = reply['result']['artifacts']
            self.assertEqual(Path(artifact['source_path']).read_text(), 'draft')
