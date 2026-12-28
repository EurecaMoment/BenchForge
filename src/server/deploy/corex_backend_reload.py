"""Roll a BenchForge HTTP process across its existing loopback listener.

Run under the deployment operator's root privilege. The successor executes as
the same account with the same environment and imports the current checkout.
The old scheduler detaches existing native-job receipts on SIGINT.
"""
import argparse
import ctypes
from http.client import HTTPConnection, HTTPException
import json
import os
import platform
from pathlib import Path
import pwd
import select
import signal
import socket
import subprocess
import tempfile
import time

from service_access.configuration_generation import (
    configuration_family, database_environment, generation_for_file,
)
from service_access.runtime_config import apply_runtime_environment, load_service_config
from service_access.service_config import PATH_ENVIRONMENT, read_json, resolve_service_config_file


def same_configuration(actual, requested):
    return configuration_family(actual)[1] == configuration_family(requested)[1]


def successor_configuration(path, inherited):
    """Resolve current configuration/authentication in the successor's environment."""
    environment = {os.fsdecode(key): os.fsdecode(value) for key, value in inherited.items()}
    snapshot = generation_for_file(path)
    source = read_json(path)
    if snapshot is not None:
        environment.update(database_environment(snapshot))
        for field, variable in PATH_ENVIRONMENT.items():
            if field in source:
                environment[variable] = str(source[field])
        if 'execution_mode' in source:
            environment['BENCHFORGE_EXECUTION_MODE'] = source['execution_mode']
        for variable in ('BENCHFORGE_MODEL_URL', 'BENCHFORGE_MODEL_ID',
                         'BENCHFORGE_MODEL_API_KEY_ENV', 'BENCHFORGE_MODEL_REASONING_EFFORT'):
            environment.pop(variable, None)
    elif 'isaac_cpu_python' in source:
        environment['BENCHFORGE_ISAAC_CPU_PYTHON'] = str(source['isaac_cpu_python'])
    original = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(environment)
        config = load_service_config(path)
        apply_runtime_environment(config)
        environment = dict(os.environ)
    finally:
        os.environ.clear()
        os.environ.update(original)
    return config, environment


def runtime_ready(address, config, pid, *, timeout=1):
    """An old listener, foreign service or another generation is not this successor."""
    connection = HTTPConnection(*address, timeout=timeout)
    try:
        connection.request('GET', '/runtime', headers={'Authorization': 'Bearer ' + config['operator_token']})
        response = connection.getresponse()
        if response.status != 200:
            return False
        raw = response.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return False
        value = json.loads(raw)
        return (isinstance(value, dict) and value.get('status') == 'ready'
                and value.get('pid') == pid
                and value.get('configuration_generation') == config.get('configuration_generation'))
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()


def wait_successor(successor, logfile, offset, address, config, timeout):
    ready = f'BenchForge HTTP ready on {address[0]}:{address[1]} pid={successor.pid}'.encode()
    deadline = time.monotonic() + timeout
    logged = False
    with logfile.open('rb') as log:
        log.seek(offset)
        while time.monotonic() < deadline and successor.poll() is None:
            logged = logged or any(ready == line.strip() for line in log)
            if logged and runtime_ready(address, config, successor.pid,
                                        timeout=max(.01, min(1, deadline - time.monotonic()))):
                return
            time.sleep(.25)
    raise RuntimeError('Successor did not report authenticated readiness for its PID and configuration generation')


def _stop_successor(successor):
    if successor.poll() is None:
        successor.terminate()
        try:
            successor.wait(timeout=5)
        except subprocess.TimeoutExpired:
            successor.kill()
            successor.wait(timeout=5)


def _commit_pidfile(pidfile, pid, owner):
    descriptor, temporary_name = tempfile.mkstemp(prefix=pidfile.name + '.', suffix='.next', dir=pidfile.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(str(pid) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, owner.pw_uid, owner.pw_gid)
        temporary.replace(pidfile)
    finally:
        temporary.unlink(missing_ok=True)


def open_pidfd(pid):
    # Keep rolling reload available when this Python build omits os.pidfd_open.
    if hasattr(os, 'pidfd_open'):
        return os.pidfd_open(pid, 0)
    syscall_numbers = {'x86_64': 434, 'aarch64': 434}
    number = syscall_numbers.get(platform.machine())
    if number is None:
        raise RuntimeError(f'pidfd_open is unsupported on {platform.machine()}')
    library = ctypes.CDLL(None, use_errno=True)
    library.syscall.restype = ctypes.c_long
    descriptor = library.syscall(number, pid, 0)
    if descriptor < 0:
        raise OSError(ctypes.get_errno(), 'Cannot open a process descriptor')
    return int(descriptor)


def send_pidfd_signal(pidfd, signal_number):
    if hasattr(signal, 'pidfd_send_signal'):
        return signal.pidfd_send_signal(pidfd, signal_number)
    syscall_numbers = {'x86_64': 424, 'aarch64': 424}
    number = syscall_numbers.get(platform.machine())
    if number is None:
        raise RuntimeError(f'pidfd_send_signal is unsupported on {platform.machine()}')
    library = ctypes.CDLL(None, use_errno=True)
    library.syscall.restype = ctypes.c_long
    result = library.syscall(number, pidfd, signal_number, 0, 0)
    if result < 0:
        raise OSError(ctypes.get_errno(), 'Cannot signal the process descriptor')
    return result


def wait_retired(pidfd, pid, timeout):
    """Check exit on the original process handle, even if its numeric PID is recycled."""
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    events = poller.poll(max(1, int(timeout * 1000)))
    if not events or not (events[0][1] & select.POLLIN):
        raise RuntimeError(f'Backend handoff incomplete. Previous process {pid} has no exit confirmation')


def reload(pidfile, config, timeout):
    target_config = resolve_service_config_file(config)
    pid = int(pidfile.read_text().strip())
    process = Path('/proc') / str(pid)
    args = [os.fsdecode(arg) for arg in (process / 'cmdline').read_bytes().split(b'\0') if arg]
    if len(args) == 3 and Path(args[1]).name == 'benchforge_app.py' and args[2] == 'serve':
        children = (process / 'task' / str(pid) / 'children').read_text().split()
        matches = []
        for child in children:
            candidate = Path('/proc') / child
            try:
                child_args = [os.fsdecode(arg) for arg in (candidate / 'cmdline').read_bytes().split(b'\0') if arg]
            except FileNotFoundError:
                continue
            if (len(child_args) >= 5 and child_args[1:3] == ['-m', 'server.http_api']
                    and child_args[3] == '--config' and same_configuration(child_args[4], config)):
                matches.append((int(child), candidate, child_args))
        if len(matches) != 1:
            raise ValueError('Expected one configured backend under the serve launcher')
        pid, process, args = matches[0]
    if (len(args) < 5 or args[1:3] != ['-m', 'server.http_api'] or args[3] != '--config'
            or not same_configuration(args[4], config)):
        raise ValueError('PID file does not identify the configured BenchForge backend')
    owner = pwd.getpwuid(process.stat().st_uid)
    if owner.pw_uid == 0:
        raise ValueError('Backend must belong to an unprivileged service account')
    inherited = dict(item.split(b'=', 1) for item in (process / 'environ').read_bytes().split(b'\0') if b'=' in item)
    settings, environment = successor_configuration(target_config, inherited)
    address = (settings['service_host'], settings['port'])
    if address[0] != '127.0.0.1':
        raise ValueError('Expected loopback BenchForge listener')
    pidfd = open_pidfd(pid)
    try:
        library = ctypes.CDLL(None, use_errno=True)
        descriptor = int(args[args.index('--listen-fd') + 1]) if '--listen-fd' in args else 4
        duplicate = library.syscall(438, pidfd, descriptor, 0)
        if duplicate < 0:
            raise OSError(ctypes.get_errno(), 'Cannot retain the old loopback listener')
        with socket.socket(fileno=duplicate) as listener:
            if listener.getsockname() != address or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                raise ValueError('Unexpected inherited socket')
            logfile = Path(os.readlink(process / 'fd/1'))
            with logfile.open('ab', buffering=0) as log:
                offset = logfile.stat().st_size
                successor = subprocess.Popen(
                    [args[0], '-m', 'server.http_api', '--config', str(target_config),
                     '--listen-fd', str(duplicate)], cwd=process.joinpath('cwd').resolve(),
                    env=environment, user=owner.pw_uid, group=owner.pw_gid,
                    extra_groups=os.getgrouplist(owner.pw_name, owner.pw_gid),
                    stdout=log, stderr=log, start_new_session=True, pass_fds=(duplicate,))
            try:
                wait_successor(successor, logfile, offset, address, settings, timeout)
                if successor.poll() is not None:
                    raise RuntimeError('Successor exited before the PID handoff')
                _commit_pidfile(pidfile, successor.pid, owner)
            except BaseException:
                _stop_successor(successor)
                raise
            # After the PID commit, retain the successor even if retirement times out.
            send_pidfd_signal(pidfd, signal.SIGINT)
            wait_retired(pidfd, pid, timeout)
            if successor.poll() is not None:
                raise RuntimeError('Successor exited while the old backend retired')
            print(f'BenchForge ready: {pid} -> {successor.pid}', flush=True)
    finally:
        os.close(pidfd)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pidfile', type=Path)
    parser.add_argument('config', type=Path)
    parser.add_argument('--timeout', type=float, default=60)
    arguments = parser.parse_args()
    reload(arguments.pidfile.resolve(), arguments.config.resolve(), arguments.timeout)
