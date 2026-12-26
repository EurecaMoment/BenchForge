"""Activate a preinstalled CoreX worker only on a locally verified idle device."""

import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess

if __package__:
    from .corex_resources import CARD_COUNT, IDLE_MEMORY_MIB, HOSTS, fleet_snapshots, idle_cards
    from .corex_worker import read_spec
else:
    from corex_resources import CARD_COUNT, IDLE_MEMORY_MIB, HOSTS, fleet_snapshots, idle_cards
    from corex_worker import read_spec


def system(*args):
    return subprocess.check_output(["systemctl", *args], text=True, timeout=10).strip()


def unit_properties(unit):
    keys = ("LoadState", "ActiveState", "FragmentPath", "ExecStart", "User", "DevicePolicy", "DeviceAllow")
    options = [f"--property={key}" for key in keys]
    properties = {}
    for line in system("show", unit, *options).splitlines():
        key, value = line.split("=", 1)
        properties[key] = f"{properties.get(key, '')} {value}".strip() if key == "DeviceAllow" else value
    return properties


def device_properties(gpu):
    env = {**os.environ, "LD_LIBRARY_PATH": "/usr/local/corex/lib64"}
    command = ["/usr/local/corex/bin/ixsmi", "--format=csv,noheader,nounits", "-i", str(gpu)]

    def query(field):
        output = subprocess.check_output([*command, field], text=True, env=env, timeout=8)
        return list(csv.reader(output.splitlines(), skipinitialspace=True))

    row, = query("--query-gpu=index,uuid,pci.bus_id,memory.used,utilization.gpu")
    index, uuid, pci, memory, utilization = row
    processes = query("--query-compute-apps=gpu_uuid")
    if int(index) != gpu or any(process != [uuid] for process in processes):
        raise ValueError("CoreX returned an unexpected device or compute process record")
    return pci, int(memory), int(utilization), len(processes)


def authorized_worker(unit, spec_path, spec):
    if not re.fullmatch(r"benchforge-corex-[a-z0-9-]+\.service", unit):
        raise ValueError("Expected an installed BenchForge CoreX unit")
    properties = unit_properties(unit)
    uid = os.getuid()
    launcher = Path(__file__).with_name("corex_worker.py").resolve()
    command = f"argv[]=/usr/bin/python3 -IB {launcher} run {spec_path} ;"
    owner = spec_path.stat()
    expected = set()
    if spec.get("gpu_access", True):
        expected.update((f"/dev/iluvatar{spec['gpu']}", "/dev/itrctl", "/dev/itrlink"))
    if (uid == 0 or properties["LoadState"] != "loaded"
            or properties["User"] != pwd.getpwuid(uid).pw_name
            or properties["DevicePolicy"] != "closed"
            or set(properties.get("DeviceAllow", "").split()[::2]) != expected
            or command not in properties["ExecStart"]
            or owner.st_uid != uid or owner.st_mode & 0o077):
        raise ValueError("The installed unit does not authorize this private single-card worker specification")
    fragment = Path(properties["FragmentPath"]).stat()
    if fragment.st_uid != 0 or fragment.st_mode & 0o022:
        raise ValueError("The system unit must be installed and owned by root")
    return properties["ActiveState"]


def active_card_assignments(*, excluding=()):
    records = system("list-units", "--type=service", "--state=active,activating,deactivating",
                     "--no-legend", "--plain", "--full")
    # The telemetry sampler needs device access to measure cards across the host.
    units = [line.split()[0] for line in records.splitlines() if line.strip()]
    observers = {"benchforge-corex-telemetry.service", *excluding}
    units = [unit for unit in units if unit not in observers]
    if not units:
        return set()
    rules = system("show", *units, "--property=DeviceAllow", "--value")
    return {int(gpu) for gpu in re.findall(r"/dev/iluvatar(\d+)(?=\s|$)", rules)}


def worker_capacity(unit, spec_path, resources, *, start=False, companions=(), expected_gpu=None):
    host = socket.gethostname().split(".", 1)[0]
    if host not in HOSTS:
        raise ValueError("This launcher needs to run on the assigned Tianshu node")
    path = spec_path.resolve(strict=True)
    spec = read_spec(path)
    gpu = spec["gpu"]
    if expected_gpu is not None and gpu != expected_gpu:
        raise ValueError("The capacity registration does not match the physical GPU in the specification")
    if gpu >= CARD_COUNT:
        raise ValueError("The worker specification is outside the two-host physical inventory")
    if not start:
        return inspect_worker(unit, path, spec, resources, host)
    registry = Path(__file__).resolve().parents[3] / ".benchforge/run/corex-workers" / host
    if path.parent != registry:
        raise ValueError("Starting a worker requires a specification from the local deployment registry")
    with (registry / f".capacity-gpu-{gpu}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = inspect_worker(unit, path, spec, resources, host)
        if report["status"] == "eligible":
            units = [unit]
            for companion_unit, companion_path in companions:
                companion_path = Path(companion_path).resolve(strict=True)
                companion_spec = read_spec(companion_path)
                if (companion_path.parent != registry or companion_spec["gpu"] != gpu
                        or companion_spec["pci"].lower()[-12:] != spec["pci"].lower()[-12:]
                        or companion_unit in units
                        or authorized_worker(companion_unit, companion_path, companion_spec) != "inactive"):
                    raise ValueError("A companion must be an inactive authorized unit for the same physical card")
                units.append(companion_unit)
            subprocess.run(["sudo", "-n", "systemctl", "start", *units], check=True, timeout=30)
            report["status"] = "started"
            report["units"] = units
        return report


def inspect_worker(unit, path, spec, resources, host):
    gpu = spec["gpu"]
    report = {"host": host, "gpu": gpu, "unit": unit}
    state = authorized_worker(unit, path, spec)
    if state != "inactive":
        return {**report, "status": "already_active" if state == "active" else "unit_unavailable"}
    if gpu in active_card_assignments():
        return {**report, "status": "assigned"}
    registry = path.parent.parent if path.parent.name == host else None
    if registry is not None and (registry / host / f"quarantine-gpu-{gpu}").is_file():
        return {**report, "status": "quarantined"}
    if (host, gpu) not in idle_cards(fleet_snapshots(resources, registry)):
        return {**report, "status": "idle_period_unverified"}
    pci, memory, utilization, compute_processes = device_properties(gpu)
    if pci.lower()[-12:] != spec["pci"].lower()[-12:]:
        raise ValueError("The device PCI does not match the authorized specification")
    eligible = memory <= IDLE_MEMORY_MIB and utilization == 0 and compute_processes == 0
    return {**report, "status": "eligible" if eligible else "occupied",
            "memory_mib": memory, "utilization": utilization, "compute_processes": compute_processes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    parser.add_argument("spec", type=Path)
    parser.add_argument("--resources", required=True, type=Path)
    parser.add_argument("--start", action="store_true", help="Start the existing, authorized unit after the live idle checks")
    parser.add_argument("--companion", nargs=2, metavar=("UNIT", "SPEC"), action="append", default=[],
                        help="Start another authorized unit on the same physical GPU in the same admission")
    options = parser.parse_args()
    result = worker_capacity(options.unit, options.spec, options.resources,
                             start=options.start, companions=options.companion)
    print(json.dumps(result))
    if options.start and result["status"] not in ("started", "already_active"):
        raise SystemExit(1)
