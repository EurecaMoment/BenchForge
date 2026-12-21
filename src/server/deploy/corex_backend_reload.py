"""Roll a BenchForge HTTP process across its existing loopback listener.

Run under the deployment operator's root privilege. The successor executes as
the same account with the same environment and imports the current checkout.
The old scheduler detaches existing native-job receipts on SIGINT.
"""
import argparse
import ctypes
import json
import os
import platform
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import time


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


def reload(pidfile, config, timeout):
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
                    and Path(child_args[4]).resolve() == config):
                matches.append((int(child), candidate, child_args))
        if len(matches) != 1:
            raise ValueError('Expected one configured backend under the serve launcher')
        pid, process, args = matches[0]
    if len(args) < 5 or args[1:3] != ['-m', 'server.http_api'] or Path(args[4]).resolve() != config:
        raise ValueError('PID file does not identify the configured BenchForge backend')
    owner = pwd.getpwuid(process.stat().st_uid)
    if owner.pw_uid == 0:
        raise ValueError('Backend must belong to an unprivileged service account')
    settings = json.loads(config.read_text())
    address = (settings['service_host'], settings['port'])
    if address[0] != '127.0.0.1':
        raise ValueError('Expected loopback BenchForge listener')
    environment = dict(item.split(b'=', 1) for item in (process / 'environ').read_bytes().split(b'\0') if b'=' in item)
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
                    [args[0], '-m', 'server.http_api', '--config', str(config),
                     '--listen-fd', str(duplicate)], cwd=process.joinpath('cwd').resolve(),
                    env=environment, user=owner.pw_uid, group=owner.pw_gid,
                    extra_groups=os.getgrouplist(owner.pw_name, owner.pw_gid),
                    stdout=log, stderr=log, start_new_session=True, pass_fds=(duplicate,))
            ready = f'BenchForge HTTP ready on {address[0]}:{address[1]}'.encode()
            deadline = time.monotonic() + timeout
            with logfile.open('rb') as log:
                log.seek(offset)
                while time.monotonic() < deadline and successor.poll() is None:
                    if any(ready in line for line in log):
                        break
                    time.sleep(.25)
                else:
                    successor.terminate()
                    raise RuntimeError('Successor did not report readiness')
            temporary = pidfile.with_suffix('.next')
            temporary.write_text(str(successor.pid) + '\n')
            os.chown(temporary, owner.pw_uid, owner.pw_gid)
            temporary.replace(pidfile)
            send_pidfd_signal(pidfd, signal.SIGINT)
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
