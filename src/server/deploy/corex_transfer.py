"""Transfer a registered TRELLIS worker's card to an Isaac standby."""
import fcntl
import json
import socket
import subprocess
import time
from urllib.request import Request, urlopen

if __package__:
    from .corex_capacity import active_card_assignments, authorized_worker, inspect_worker
    from .corex_resources import HOSTS, drain_marker, pending_isaac, trellis_output_root
    from .corex_worker import read_spec
else:
    from corex_capacity import active_card_assignments, authorized_worker, inspect_worker
    from corex_resources import HOSTS, drain_marker, pending_isaac, trellis_output_root
    from corex_worker import read_spec



def until(check, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(2)
    return False


def trellis_status(spec):
    request = Request(f"http://127.0.0.1:{spec['port']}/ready", headers={
        "Authorization": "Bearer " + spec["env"]["FASTTRELLIS2_API_KEY"],
    })
    try:
        with urlopen(request, timeout=3) as response:
            status = json.load(response)
    except (OSError, ValueError, TypeError, KeyError):
        return {}
    return status if isinstance(status, dict) else {}


def trellis_ready(spec, output_root):
    status = trellis_status(spec)
    report = status.get("benchforge_drain")
    return (status.get("state") == "ready" and isinstance(report, dict)
            and report.get("output_root") == str(output_root))


def trellis_drained(spec, output_root):
    status = trellis_status(spec).get("benchforge_drain")
    return (isinstance(status, dict) and status.get("draining") is True
            and status.get("marker") == spec["env"]["BENCHFORGE_MODEL_DRAIN"]
            and status.get("output_root") == str(output_root)
            and all(type(status.get(key)) is int and status[key] == 0
                    for key in ("active_requests", "durable_jobs", "native_jobs")))


def donor_status(spec, family, path):
    if family == 'trellis':
        return trellis_status(spec)
    request = Request(f"http://127.0.0.1:{spec['port']}{path}", headers={
        "Authorization": "Bearer " + spec["env"]["DA3_API_KEY"],
    })
    try:
        with urlopen(request, timeout=3) as response:
            result = json.load(response)
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def donor_ready(spec, family, output_root):
    if family == 'trellis':
        return trellis_ready(spec, output_root)
    return donor_status(spec, family, '/health').get('ready') is True


def donor_drained(spec, family, output_root, marker):
    if family == 'trellis':
        return trellis_drained(spec, output_root)
    status = donor_status(spec, family, '/health')
    jobs = donor_status(spec, family, '/v1/jobs').get('data')
    return (marker.is_file() and all(type(status.get(key)) is int and status[key] == 0
            for key in ('active_requests', 'queued', 'gpu_batches_in_progress'))
            and isinstance(jobs, list)
            and all(job.get('status') in ('completed', 'failed', 'cancelled') for job in jobs))


def isaac_drained(report, marker):
    return (isinstance(report, dict) and report.get("marker") == str(marker.resolve())
            and report.get("draining") is True
            and all(type(report.get(key)) is int and report[key] == 0
                    for key in ("active_submissions", "pending_jobs")))


def change_units(action, units):
    subprocess.run(["sudo", "-n", "/usr/bin/systemctl", action, *units], check=True, timeout=30)


def handoff(worker, registry, resources, route_live, still_needed, gateway_drained):
    """Move one explicitly enrolled card after native admission has drained."""
    if worker.host != socket.gethostname().split(".", 1)[0]:
        raise ValueError("A card transfer must run on its physical host")
    local = registry / worker.host
    donor = worker.donor
    model_gate = drain_marker(registry, worker.host, donor.port)
    isaac_gate = pending_isaac(registry, worker.host, worker.port)
    output_root = trellis_output_root(resources.parent / 'gpu-fleet', HOSTS[worker.host], worker.gpu).resolve()
    # Only one host may release a TRELLIS replica at a time.
    with ((registry / ".trellis-donor.lock").open("a") as fleet_lock,
          (local / f".capacity-gpu-{worker.gpu}.lock").open("a") as card_lock):
        fcntl.flock(fleet_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(card_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        donor_path = donor.spec.resolve(strict=True)
        donor_spec = read_spec(donor_path)
        if (donor_path.parent != local.resolve() or donor_spec["gpu"] != worker.gpu
                or donor_spec["env"].get("BENCHFORGE_MODEL_DRAIN") != str(model_gate.resolve())
                or type(donor_spec.get("port")) is not int or not 1 <= donor_spec["port"] <= 65535
                or not donor_spec["env"].get("FASTTRELLIS2_API_KEY" if donor.family == "trellis" else "DA3_API_KEY")):
            raise ValueError("Donor registration does not match an authoritative local TRELLIS drain")
        if authorized_worker(donor.unit, donor_path, donor_spec) != "active":
            return False
        if worker.gpu in active_card_assignments(excluding=(donor.unit,)):
            return False
        gateway, gateway_state, compute = recipient_group(worker, local, donor_spec, isaac_gate)
        if any(state != "inactive" for _, _, _, state in compute):
            return False
        unit, path, spec, _ = compute[0]
        units = [entry[0] for entry in compute]
        if (local / f"quarantine-gpu-{worker.gpu}").is_file() or not still_needed():
            return False
        # The model gate lives as long as Isaac owns the card. The Isaac gate
        # blocks fresh placements while startup and rollback can still fail.
        parked = gateway_state == "active"
        if model_gate.exists() or parked != isaac_gate.is_file():
            return False
        if not parked:
            isaac_gate.touch(exist_ok=False)
        stopped = attempted = gateway_attempted = committed = False
        try:
            if not parked:
                gateway_attempted = True
                change_units("start", [gateway])
            if not until(gateway_drained, 30):
                return False
            model_gate.touch(exist_ok=False)
            if not until(lambda: donor_drained(donor_spec, donor.family, output_root, model_gate), 20) or not still_needed():
                return False
            if worker.gpu in active_card_assignments(excluding=(donor.unit,)):
                return False
            stopped = True
            change_units("stop", [donor.unit])
            if not until(lambda: inspect_worker(unit, path, spec, resources, worker.host)["status"] == "eligible", 30):
                return False
            if not still_needed():
                return False
            attempted = True
            change_units("start", units)
            if not until(route_live, 45):
                return False
            committed = True
            return True
        finally:
            if not committed:
                if attempted:
                    change_units("stop", units)
                if stopped:
                    # Restore only after target units have released the card.
                    if not until(lambda: inspect_worker(donor.unit, donor_path, donor_spec, resources, worker.host)
                                 ["status"] in {"eligible", "already_active"}, 30):
                        raise RuntimeError("The donor card did not clear during rollback")
                    change_units("start", [donor.unit])
                    if not until(lambda: donor_ready(donor_spec, donor.family, output_root), 90):
                        raise RuntimeError("TRELLIS did not become ready during handoff rollback")
                model_gate.unlink(missing_ok=True)
                if gateway_attempted:
                    change_units("stop", [gateway])
            if committed or not parked:
                isaac_gate.unlink(missing_ok=True)


def recipient_group(worker, local, donor_spec, isaac_gate):
    validated = []
    for unit, path in [(worker.unit, worker.spec), *worker.companions]:
        path = path.resolve(strict=True)
        spec = read_spec(path)
        if (path.parent != local.resolve() or spec["gpu"] != worker.gpu
                or spec["pci"].lower()[-12:] != donor_spec["pci"].lower()[-12:] or unit == worker.donor.unit):
            raise ValueError("Isaac group specifications must match the donor device")
        validated.append((unit, path, spec, authorized_worker(unit, path, spec)))
    gateway, _, spec, gateway_state = validated[0]
    compute = validated[1:]
    if (spec.get("gpu_access", True) or spec["env"].get("BENCHFORGE_ISAAC_DRAIN") != str(isaac_gate.resolve())
            or gateway_state not in {"active", "inactive"} or not compute
            or any(not item[2].get("gpu_access", True) for item in compute)
            or len({item[0] for item in validated}) != len(validated)):
        raise ValueError("An Isaac loan requires a CPU-only gateway and separate CoreX compute units")
    return gateway, gateway_state, compute


def give_back(worker, registry, resources, route_live, gateway_drained, renderer_drained, model_ready, *, allow_start=lambda: True):
    """Release the card while keeping the original Isaac gateway live for historic reads."""
    if worker.host != socket.gethostname().split(".", 1)[0]:
        raise ValueError("A card transfer must run on its physical host")
    local = registry / worker.host
    donor = worker.donor
    model_gate = drain_marker(registry, worker.host, donor.port)
    isaac_gate = pending_isaac(registry, worker.host, worker.port)
    with ((registry / ".trellis-donor.lock").open("a") as fleet_lock,
          (local / f".capacity-gpu-{worker.gpu}.lock").open("a") as card_lock):
        fcntl.flock(fleet_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(card_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not model_gate.is_file() or not allow_start():
            return False
        donor_path = donor.spec.resolve(strict=True)
        donor_spec = read_spec(donor_path)
        if (donor_path.parent != local.resolve() or donor_spec["gpu"] != worker.gpu
                or donor_spec["env"].get("BENCHFORGE_MODEL_DRAIN") != str(model_gate.resolve())):
            raise ValueError("The original TRELLIS unit must match the active loan")
        _, gateway_state, compute = recipient_group(worker, local, donor_spec, isaac_gate)
        if gateway_state != "active":
            return False
        donor_state = authorized_worker(donor.unit, donor_path, donor_spec)
        if donor_state not in {"inactive", "active"}:
            return False
        active_units = [unit for unit, _, _, state in compute if state == "active"]
        if any(state not in {"inactive", "active"} for _, _, _, state in compute):
            return False
        if donor_state == "active" and active_units:
            raise RuntimeError("Both compute unit groups are active on the loaned card")
        units = [unit for unit, _, _, _ in compute]
        if worker.gpu in active_card_assignments(excluding=(*units, donor.unit)):
            return False

        was_parked = isaac_gate.is_file()
        isaac_gate.touch(exist_ok=True)
        if not until(lambda: gateway_drained() and (not active_units or renderer_drained()), 25):
            if not was_parked:
                isaac_gate.unlink(missing_ok=True)
            return False

        stopping = starting = False
        try:
            if active_units:
                stopping = True
                change_units("stop", active_units)
            if donor_state == "inactive":
                if not until(lambda: inspect_worker(donor.unit, donor_path, donor_spec, resources, worker.host)
                             ["status"] == "eligible", 35):
                    return False
                starting = True
                change_units("start", [donor.unit])
            if not until(model_ready, 90):
                return False
            model_gate.unlink()
            return True
        finally:
            if model_gate.is_file() and stopping:
                if starting:
                    change_units("stop", [donor.unit])
                unit, path, spec, _ = compute[0]
                if not until(lambda: inspect_worker(unit, path, spec, resources, worker.host)
                             ["status"] in {"eligible", "already_active"}, 35):
                    raise RuntimeError("The card did not clear during return rollback")
                change_units("start", units)
                if until(route_live, 45):
                    isaac_gate.unlink(missing_ok=True)
