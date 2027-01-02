"""Rolling reload commits only an authenticated successor from the same deployment."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import unittest

if sys.platform != 'linux':
    raise unittest.SkipTest('Backend pidfd reload is Linux-only')

from server.deploy import corex_backend_reload as rollout
from service_access.configuration_generation import committed_generation
from tests import test_configuration_generation as generation_fixture
import deployment_config as settings


class BackendReloadIdentityTests(TestCase):
    def setUp(self):
        self.fixture = generation_fixture.ConfigurationGenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_same_configuration_family_accepts_retained_member_and_legacy_alias(self):
        fixture = self.fixture
        previous = settings.configuration_snapshot(fixture.generated, fixture.server)
        fixture.revise()
        fixture.sync()
        current = settings.configuration_snapshot(fixture.generated, fixture.server)
        self.assertTrue(rollout.same_configuration(previous['server'], fixture.server))
        self.assertTrue(rollout.same_configuration(previous['server'], current['server']))
        other = fixture.root / 'other/server.json'
        self.assertFalse(rollout.same_configuration(previous['server'], other))
        self.assertFalse(rollout.same_configuration(previous['client'], current['server']))

    def test_successor_uses_target_generation_environment_models_and_current_auth_loader(self):
        fixture = self.fixture
        fixture.revise()
        fixture.sync()
        snapshot = committed_generation(fixture.generated)
        target = snapshot['files']['server']
        inherited = {b'BENCHFORGE_DATABASE_URL': b'postgresql+psycopg://old:old@localhost:1/old',
                     b'BENCHFORGE_MODEL_ID': b'stale-model', b'KEEP_PRIVATE': b'fixture'}
        outside = os.environ.copy()
        config, environment = rollout.successor_configuration(target, inherited)
        self.assertEqual(dict(os.environ), outside)
        self.assertEqual(config['model_id'], 'second-model')
        self.assertEqual(config['configuration_generation'], snapshot['generation'])
        self.assertEqual(environment['BENCHFORGE_CONFIGURATION_GENERATION'], snapshot['generation'])
        self.assertEqual(environment['KEEP_PRIVATE'], 'fixture')
        self.assertNotIn('old:old', environment['BENCHFORGE_DATABASE_URL'])

    def test_legacy_token_environment_is_resolved_without_global_environment_changes(self):
        legacy = self.fixture.root / 'legacy.json'
        interpreter = self.fixture.root / 'isaac/bin/python'
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)
        settings.write(legacy, {'execution_mode': 'exploration', 'service_host': '127.0.0.1',
                                'port': 3333, 'operator_token_env': 'FIXTURE_OPERATOR_TOKEN',
                                'isaac_cpu_python': 'isaac/bin/python'})
        outside = os.environ.copy()
        config, environment = rollout.successor_configuration(legacy, {
            b'FIXTURE_OPERATOR_TOKEN': b'fixture-token',
            b'BENCHFORGE_ISAAC_CPU_PYTHON': b'/usr/bin/python3.10',
        })
        self.assertEqual(config['operator_token'], 'fixture-token')
        self.assertEqual(environment['FIXTURE_OPERATOR_TOKEN'], 'fixture-token')
        expected = str(interpreter)
        self.assertEqual(config['isaac_cpu_python'], expected)
        self.assertEqual(environment['BENCHFORGE_ISAAC_CPU_PYTHON'], expected)
        self.assertEqual(dict(os.environ), outside)

    def test_runtime_ready_requires_authenticated_successor_pid_and_generation(self):
        response = Mock(status=200)
        connection = Mock()
        connection.getresponse.return_value = response
        config = {'operator_token': 'fixture-token', 'configuration_generation': 'new'}
        payloads = [({'status': 'ready', 'pid': 11, 'configuration_generation': 'new'}, False),
                    ({'status': 'ready', 'pid': 22, 'configuration_generation': 'old'}, False),
                    ({'status': 'ready', 'pid': 22, 'configuration_generation': 'new'}, True)]
        with patch.object(rollout, 'HTTPConnection', return_value=connection):
            for payload, expected in payloads:
                response.read.return_value = json.dumps(payload).encode()
                self.assertEqual(rollout.runtime_ready(('127.0.0.1', 3333), config, 22), expected)
        self.assertEqual(connection.request.call_args.kwargs['headers'], {'Authorization': 'Bearer fixture-token'})

    def test_old_ready_logs_do_not_satisfy_the_new_successor(self):
        logfile = self.fixture.root / 'server.log'
        line = 'BenchForge HTTP ready on 127.0.0.1:3333 pid=22\n'
        logfile.write_text(line)
        successor = Mock(pid=22)
        successor.poll.return_value = None
        with patch.object(rollout.time, 'sleep'), patch.object(rollout, 'runtime_ready') as healthy:
            with self.assertRaisesRegex(RuntimeError, 'authenticated readiness'):
                rollout.wait_successor(successor, logfile, len(line.encode()), ('127.0.0.1', 3333), {}, .01)
            healthy.assert_not_called()
        with logfile.open('a') as stream:
            stream.write('BenchForge HTTP ready on 127.0.0.1:3333 pid=220\n')
            stream.write(line)
        with patch.object(rollout.time, 'sleep'), patch.object(rollout, 'runtime_ready', side_effect=[False, True]) as healthy:
            rollout.wait_successor(successor, logfile, len(line.encode()), ('127.0.0.1', 3333), {}, 1)
            self.assertEqual(healthy.call_count, 2)

    def exercise_reload(self, *, fail=False):
        fixture = self.fixture
        server = settings.configuration_snapshot(fixture.generated, fixture.server)['server']
        proc = fixture.root / 'proc'
        process = proc / '101'
        process.mkdir(parents=True)
        (process / 'cmdline').write_bytes(b'python\0-m\0server.http_api\0--config\0' + os.fsencode(server) + b'\0')
        (process / 'environ').write_bytes(b'FIXTURE=environment\0')
        logfile = fixture.root / 'backend.log'
        logfile.write_text('old log\n')
        pidfile = fixture.root / 'backend.pid'
        pidfile.write_text('101\n')
        successor = Mock(pid=202)
        successor.poll.return_value = None
        listener = Mock()
        listener.getsockname.return_value = ('127.0.0.1', 3333)
        listener.getsockopt.return_value = 1
        timeline = []
        def wait(*_args):
            if fail:
                raise RuntimeError('injected failed successor')
            timeline.append('ready')
        real_path = Path
        def path(value):
            return proc if str(value) == '/proc' else real_path(value)
        library = Mock()
        library.syscall.return_value = 42
        owner = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name='fixture')
        with ExitStack() as stack:
            for name, value in (
                ('Path', path), ('open_pidfd', Mock(return_value=99)),
                ('successor_configuration', Mock(return_value=({'service_host': '127.0.0.1', 'port': 3333}, {}))),
                ('wait_successor', wait), ('_commit_pidfile', Mock(side_effect=lambda *_: timeline.append('commit'))),
                ('send_pidfd_signal', Mock(side_effect=lambda *_: timeline.append('retire_old'))),
                ('wait_retired', Mock(side_effect=lambda *_: timeline.append('exit_confirmed'))),
            ):
                stack.enter_context(patch.object(rollout, name, value))
            stack.enter_context(patch.object(rollout.pwd, 'getpwuid', return_value=owner))
            stack.enter_context(patch.object(rollout.os, 'getgrouplist', return_value=[1001]))
            stack.enter_context(patch.object(rollout.os, 'readlink', return_value=str(logfile)))
            stack.enter_context(patch.object(rollout.os, 'close'))
            stack.enter_context(patch.object(rollout.ctypes, 'CDLL', return_value=library))
            context = stack.enter_context(patch.object(rollout.socket, 'socket'))
            context.return_value.__enter__.return_value = listener
            spawn = stack.enter_context(patch.object(rollout.subprocess, 'Popen', return_value=successor))
            if fail:
                with self.assertRaisesRegex(RuntimeError, 'failed successor'):
                    rollout.reload(pidfile, fixture.server, 1)
                self.assertEqual(pidfile.read_text(), '101\n')
                self.assertEqual(timeline, [])
                successor.terminate.assert_called_once()
            else:
                rollout.reload(pidfile, fixture.server, 1)
                self.assertEqual(timeline, ['ready', 'commit', 'retire_old', 'exit_confirmed'])
                successor.terminate.assert_not_called()
            self.assertEqual(spawn.call_args.args[0][4], str(server))

    def test_failed_successor_preserves_the_old_process_and_pid_record(self):
        self.exercise_reload(fail=True)

    def test_successor_is_verified_before_pid_commit_and_old_process_retirement(self):
        self.exercise_reload()

    def test_retirement_requires_a_pidfd_exit_event(self):
        with patch.object(rollout.select, 'poll') as factory:
            poller = factory.return_value
            for events in ([], [(42, rollout.select.POLLNVAL)]):
                poller.poll.return_value = events
                with self.assertRaisesRegex(RuntimeError, 'no exit confirmation'):
                    rollout.wait_retired(42, 101, 2)
            poller.poll.return_value = [(42, rollout.select.POLLIN)]
            rollout.wait_retired(42, 101, 2)
            poller.register.assert_called_with(42, rollout.select.POLLIN)
            poller.poll.assert_called_with(2000)
