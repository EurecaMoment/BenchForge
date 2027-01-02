"""Launch a BenchForge worker in a system service restricted to one CoreX device.

A private JSON specification contains argv, cwd, env, gpu and pci from deployment.
Render the unit with unit SPEC ACCOUNT, then use the system manager to install it.
"""
import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import pwd
import stat
import sys


def systemd_arg(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def read_spec(path):
    spec = json.loads(path.read_text())
    if type(spec['gpu']) is not int or spec['gpu'] < 0:
        raise ValueError("Expected a physical GPU index")
    if type(spec.get('gpu_access', True)) is not bool:
        raise ValueError("GPU access must be explicitly enabled or disabled")
    if not spec['argv'] or not Path(spec['cwd']).is_absolute():
        raise ValueError("Expected an executable command and absolute working directory")
    return spec


def render(path, account, spec):
    owner = pwd.getpwnam(account)
    if not owner.pw_uid or path.stat().st_uid != owner.pw_uid or path.stat().st_mode & 0o077:
        raise ValueError("Worker settings must be private and owned by the service user")
    if any(c in str(path) for c in '\r\n') or any(c in account for c in '\r\n'):
        raise ValueError("Invalid unit settings")
    command = ' '.join(systemd_arg(str(arg)) for arg in (sys.executable, '-IB', Path(__file__).resolve(), 'run', path))
    device_rules = (
        f"\nDeviceAllow=/dev/iluvatar{spec['gpu']} rw\nDeviceAllow=/dev/itrctl rw\nDeviceAllow=/dev/itrlink rw"
        if spec.get('gpu_access', True) else ""
    )
    print(f"""[Unit]
Description=BenchForge CoreX worker assigned to physical GPU {spec['gpu']}
After=network.target remote-fs.target
RequiresMountsFor={systemd_arg(str(path.parent))}

[Service]
Type=exec
User={owner.pw_name}
DevicePolicy=closed{device_rules}
ExecStart={command}
Restart=on-failure
RestartSec=5
TimeoutStopSec=90
UMask=0077

[Install]
WantedBy=multi-user.target""")


def verify_devices(gpu):
    target = Path(f'/dev/iluvatar{gpu}')
    if not stat.S_ISCHR(target.stat().st_mode):
        raise RuntimeError(f"Missing CoreX device {target}")
    for node in target.parent.glob('iluvatar[0-9]*'):
        try:
            fd = os.open(node, os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError as error:
            if node != target and error.errno in {errno.EPERM, errno.EACCES}:
                continue
            raise
        os.close(fd)
        if node != target:
            raise RuntimeError(f"Device policy allows a sibling GPU: {node}")


def cpu_environment(spec):
    env = {**spec['env'], 'CUDA_VISIBLE_DEVICES': ''}
    if spec['argv'][1:3] == ['-m', 'a100sim.rpc.server']:
        # A trajectory can pin four native receipts per sample until the
        # evidence is consumed. Match the dedicated gateway's retention
        # capacity for old and new loan specs, respecting explicit limits.
        env.setdefault('A100SIM_GRPC_RETAINED_JOBS', '16384')
    return env


def run(path, spec):
    if not spec.get('gpu_access', True):
        os.chdir(spec['cwd'])
        os.execvpe(spec['argv'][0], spec['argv'], cpu_environment(spec))
    verify_devices(spec['gpu'])
    # Replace the launcher environment before loading vendor libraries. The ELF
    # loader reads LD_LIBRARY_PATH at exec time, including for a later dlopen.
    env = {**spec['env'], 'CUDA_DEVICE_ORDER': 'PCI_BUS_ID', 'CUDA_VISIBLE_DEVICES': '0',
           'BENCHFORGE_COREX_PCI': spec['pci'], 'BENCHFORGE_COREX_PHYSICAL_GPU': str(spec['gpu']), 'TIANSHU_DEVICE_ORDINAL': '0'}
    if 'ISAACSIM_GPU_INDEX' in env:
        env['ISAACSIM_GPU_INDEX'] = str(spec['gpu'])
        env['ISAACSIM_GPU_PCI'] = spec['pci']
    os.chdir(spec['cwd'])
    os.execve(sys.executable, [sys.executable, '-IB', str(Path(__file__).resolve()), 'exec', str(path)], env)


def exec_worker(spec):
    lib = ctypes.CDLL('libcuda.so.1')
    count = ctypes.c_int()
    bus = ctypes.create_string_buffer(64)
    if lib.cuInit(0) or lib.cuDeviceGetCount(ctypes.byref(count)) or count.value != 1:
        raise RuntimeError('CoreX did not enumerate exactly one visible device')
    if lib.cuDeviceGetPCIBusId(bus, len(bus), 0) or bus.value.decode().lower()[-12:] != spec['pci'].lower()[-12:]:
        raise RuntimeError('Logical GPU 0 does not match the physical PCI address in the deployment')
    os.execvpe(spec['argv'][0], spec['argv'], os.environ)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['unit', 'run', 'exec'])
    parser.add_argument('spec', type=Path)
    parser.add_argument('account', nargs='?')
    args = parser.parse_args()
    args.spec = args.spec.resolve()
    settings = read_spec(args.spec)
    if args.action == 'unit':
        render(args.spec, args.account, settings)
    elif args.action == 'run':
        run(args.spec, settings)
    else:
        exec_worker(settings)
