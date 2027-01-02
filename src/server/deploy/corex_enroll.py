"""Validate and register preinstalled CoreX standby units on their physical host."""
import argparse
import fcntl
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen

if __package__:
    from .corex_autoscale import MODEL_PORTS, read_standbys
    from .corex_capacity import active_card_assignments, authorized_worker, device_properties
    from .corex_resources import HOSTS, drain_marker, pending_isaac, trellis_output_root
    from .corex_routes import add_standby_routes, read_inventory
    from .corex_worker import read_spec
    from .model_pool import physical_workers
else:
    from corex_autoscale import MODEL_PORTS, read_standbys
    from corex_capacity import active_card_assignments, authorized_worker, device_properties
    from corex_resources import HOSTS, drain_marker, pending_isaac, trellis_output_root
    from corex_routes import add_standby_routes, read_inventory
    from corex_worker import read_spec
    from model_pool import physical_workers


def local_port(host, port):
    # The coordinator uses the same local port on gpu2; the fleet tunnel adds 1000 on gpu1.
    local = port if host == "gpu2" else port - 1000
    if not 1 <= local <= 65535:
        raise ValueError("The route does not map to a local listening port")
    return local


def installed_spec(unit, path, folder, gpu, allowed_states):
    path = path.resolve(strict=True)
    spec = read_spec(path)
    if path.parent != folder.resolve() or spec["gpu"] != gpu:
        raise ValueError(f"{unit} must refer to a local specification for GPU {gpu}")
    state = authorized_worker(unit, path, spec)
    if state not in allowed_states:
        raise ValueError(f"{unit} is {state}, expected {' or '.join(sorted(allowed_states))}")
    return spec


def listening_port(spec):
    argv = spec["argv"]
    if "port" in spec:
        return int(spec["port"])
    if "--port" in argv:
        return int(argv[argv.index("--port") + 1])
    return None


def validate_routes(registry, standbys, selected):
    inventory = registry / "gpu2/isaac-scheduler.json"
    isaac_routes = add_standby_routes(read_inventory(inventory), standbys)
    isaac_ports = {port for row in isaac_routes for port in (row["port"], row.get("scene_port"))}
    keys = {(label, family): "" for label in HOSTS.values() for family in MODEL_PORTS}
    model_routes = {w.port: (w.family, w.host, w.gpu)
                    for workers in physical_workers(keys).values() for w in workers}
    if selected.family == "isaac" and selected.scene_port is None:
        raise ValueError("Isaac enrollment requires an explicit renderer health port")
    for worker in standbys:
        identity = worker.family, HOSTS[worker.host], worker.gpu
        if worker.family in MODEL_PORTS:
            if worker.port in isaac_ports or model_routes.get(worker.port, identity) != identity:
                raise ValueError(f"Model standby port {worker.port} is assigned to another route")
            model_routes[worker.port] = identity
        elif worker.port in model_routes or worker.scene_port in model_routes:
            raise ValueError("An Isaac standby port overlaps a model route")
    for worker in standbys:
        if worker.donor is not None and model_routes.get(worker.donor.port) != (
                worker.donor.family, HOSTS[worker.host], worker.gpu):
            raise ValueError("Model donor must use the model-pool route for the same card")
    return next((row for row in isaac_routes if row["port"] == selected.port), None)


def validate_units(worker, registry, isaac_route, fleet=None):
    folder = registry / worker.host
    if (folder / f"quarantine-gpu-{worker.gpu}").exists():
        raise ValueError(f"GPU {worker.gpu} is quarantined")
    target = installed_spec(worker.unit, worker.spec, folder, worker.gpu, {"inactive"})
    specs = [target]
    for unit, path in worker.companions:
        specs.append(installed_spec(unit, path, folder, worker.gpu, {"inactive"}))
    pci, memory, utilization, processes = device_properties(worker.gpu)
    if any(spec["pci"].lower()[-12:] != pci.lower()[-12:] for spec in specs):
        raise ValueError("The standby specifications do not match the live PCI device")
    listen = local_port(worker.host, worker.port)
    if worker.family == "isaac":
        gate = any(int(spec["env"].get("ISAACSIM_GRPC_PORT", 0)) == listen for spec in specs)
        scene = isaac_route.get("scene_port")
        renderer = scene is None or any(
            local_port(worker.host, scene) in (listening_port(spec), int(spec["env"].get("TIANSHU_SCENE_PORT", 0)))
            for spec in specs)
        if not gate or not renderer:
            raise ValueError("The Isaac services do not declare the fleet gateway and renderer ports")
    elif listening_port(target) != listen:
        raise ValueError("The model service does not declare the fleet listening port")

    excluded = ()
    if worker.donor is not None:
        gate_marker = str(pending_isaac(registry, worker.host, worker.port).resolve())
        if (target.get("gpu_access", True) or not worker.companions
                or int(target["env"].get("ISAACSIM_GRPC_PORT", 0)) != listen
                or target["env"].get("BENCHFORGE_ISAAC_DRAIN") != gate_marker
                or any(not spec.get("gpu_access", True) for spec in specs[1:])):
            raise ValueError("A loan requires a CPU-only draining Isaac gateway and separate compute units")
        donor = worker.donor
        spec = installed_spec(donor.unit, donor.spec, folder, worker.gpu, {"active"})
        marker = str(drain_marker(registry, worker.host, donor.port).resolve())
        if (spec["pci"].lower()[-12:] != pci.lower()[-12:] or spec["port"] != local_port(worker.host, donor.port)
                or spec["env"].get("BENCHFORGE_MODEL_DRAIN") != marker):
            raise ValueError("The donor specification must declare the same PCI device, model route and drain marker")
        if donor.family == "da":
            if not spec["env"].get("DA3_API_KEY"):
                raise ValueError("DA3 donor requires a native health and job API")
            excluded = (donor.unit,)
            return {"memory_mib": memory, "gpu_utilization": utilization, "compute_processes": processes,
                    "assigned_to_another_service": worker.gpu in active_card_assignments(excluding=excluded)}
        request = Request(f"http://127.0.0.1:{spec['port']}/ready",
                          headers={"Authorization": "Bearer " + spec["env"]["FASTTRELLIS2_API_KEY"]})
        with urlopen(request, timeout=3) as response:
            status = json.load(response)["benchforge_drain"]
        output = trellis_output_root(fleet, HOSTS[worker.host], worker.gpu).resolve() if fleet else None
        if (not isinstance(status, dict) or status.get("marker") != marker
                or status.get("draining") is not False
                or (output is not None and status.get("output_root") != str(output))):
            raise ValueError("The running TRELLIS donor has no matching available drain endpoint")
        excluded = (donor.unit,)
    return {"memory_mib": memory, "gpu_utilization": utilization, "compute_processes": processes,
            "assigned_to_another_service": worker.gpu in active_card_assignments(excluding=excluded)}


def enroll(registry, host, record, *, apply=False, fleet=None):
    folder = registry / host
    manifest = folder / "autoscale.json"
    with (registry / ".autoscale-enrollment.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = json.loads(manifest.read_text()) if manifest.is_file() else []
        if not isinstance(record, dict) or not isinstance(records, list):
            raise ValueError("Expected a standby object and a list in the existing manifest")
        if record in records:
            return {"host": host, "gpu": record["gpu"], "port": record["port"], "status": "already_enrolled"}
        standbys = read_standbys(registry, enrollment=(host, [*records, record]))
        worker = next(w for w in standbys if w.host == host and w.port == record["port"])
        isaac_route = validate_routes(registry, standbys, worker)
        status = validate_units(worker, registry, isaac_route, fleet)
        if apply:
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump([*records, record], stream, indent=2)
                    stream.write("\n")
                    stream.close()
                    temporary.replace(manifest)
                finally:
                    temporary.unlink(missing_ok=True)
        return {"host": host, "gpu": worker.gpu, "port": worker.port,
                "status": "enrolled" if apply else "validated", **status}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", help="JSON standby record file, or - for standard input")
    parser.add_argument("--apply", action="store_true", help="Publish the validated registration")
    parser.add_argument("--fleet", type=Path, help="The shared gpu-fleet runtime directory for a donor loan")
    args = parser.parse_args()
    host = socket.gethostname().split(".", 1)[0]
    if host not in HOSTS:
        parser.error("Run on the physical Tianshu host")
    registry = Path(__file__).resolve().parents[3] / ".benchforge/run/corex-workers"
    try:
        record = json.load(sys.stdin) if args.record == "-" else json.loads(Path(args.record).read_text())
        if "donor" in record and args.fleet is None:
            parser.error("--fleet is required when enrolling a donor loan")
        print(json.dumps(enroll(registry, host, record, apply=args.apply, fleet=args.fleet)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
