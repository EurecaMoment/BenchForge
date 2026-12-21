"""Stage a reversible TRELLIS-to-Isaac loan on either Tianshu host."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
from urllib.request import Request, urlopen

if __package__:
    from .corex_autoscale import read_standbys
    from .corex_capacity import active_card_assignments, authorized_worker
    from .corex_enroll import validate_routes
    from .corex_resources import HOSTS, drain_marker, paused_loan, pending_isaac, trellis_output_root
    from .corex_transfer import trellis_ready, trellis_status
    from .corex_worker import read_spec
    from .model_pool import physical_workers
else:
    from corex_autoscale import read_standbys
    from corex_capacity import active_card_assignments, authorized_worker
    from corex_enroll import validate_routes
    from corex_resources import HOSTS, drain_marker, paused_loan, pending_isaac, trellis_output_root
    from corex_transfer import trellis_ready, trellis_status
    from corex_worker import read_spec
    from model_pool import physical_workers


ROLES = ("gateway", "generic", "scenes", "preview")
PROTOTYPE = "isaac-fleet-15"
PROTOTYPE_PORTS = dict(zip(ROLES, (8046, 18410, 18411, 18412)))


@dataclass(frozen=True)
class Loan:
    host: str
    gpu: int

    @property
    def offset(self):
        return 1000 if self.host == "gpu1" else 0

    @property
    def donor_port(self):
        keys = {(host, family): "" for host in HOSTS.values() for family in ("trellis", "sam", "da", "flux")}
        for worker in physical_workers(keys)["trellis"]:
            if (worker.host, worker.gpu) == (HOSTS[self.host], self.gpu):
                return worker.port - self.offset
        raise ValueError(f"{self.host} GPU {self.gpu} has no TRELLIS pool route")

    @property
    def ports(self):
        scene = 18800 + 3 * self.gpu
        return dict(zip(ROLES, (18600 + self.gpu, scene + 1, scene, scene + 2)))

    @property
    def donor_name(self):
        return f"trellis-{self.donor_port}"

    @property
    def legacy_unit(self):
        return f"benchforge-gpu@trellis-{self.gpu}.service"

    def isaac_name(self, role):
        return f"isaac-loan-gpu{self.gpu}-{role}"

    def state(self, repo):
        return repo / f"third_party/IsaacSim4A100/state/tianshu/{self.host}/gpu-{self.gpu}"

    def record(self):
        return {
            "family": "isaac", "gpu": self.gpu, "port": self.ports["gateway"] + self.offset,
            "scene_port": self.ports["scenes"] + self.offset,
            **name_and_spec(self.isaac_name("gateway")),
            "companions": [name_and_spec(self.isaac_name(role)) for role in ROLES[1:]],
            "donor": {**name_and_spec(self.donor_name), "port": self.donor_port + self.offset},
        }


def command(*args, env=None):
    return subprocess.check_output(args, text=True, timeout=10, env=env).strip()


def ixsmi(loan, query):
    return command("/usr/local/corex/bin/ixsmi", query, "--format=csv,noheader,nounits", "-i", str(loan.gpu),
                   env={**os.environ, "LD_LIBRARY_PATH": "/usr/local/corex/lib64"})


def hardware(loan):
    gpu, uuid, pci = (item.strip() for item in ixsmi(loan, "--query-gpu=index,uuid,pci.bus_id").split(","))
    if gpu != str(loan.gpu) or not re.fullmatch(r"GPU-[a-f0-9-]+", uuid) or not re.fullmatch(
        r"[a-f0-9]{8}:[a-f0-9]{2}:[a-f0-9]{2}\.[0-7]", pci.lower()
    ):
        raise ValueError("Unexpected CoreX hardware identity")
    return uuid, pci.lower()


def unit_process(pid, group):
    proc = Path("/proc") / str(pid)
    groups = [line.split(":", 2)[-1] for line in (proc / "cgroup").read_text().splitlines()]
    if proc.stat().st_uid != os.getuid() or not any(
        path == group or path.startswith(group + "/") for path in groups
    ):
        raise ValueError(f"Process {pid} does not belong to the TRELLIS unit")
    return proc


def verify_donor_processes(loan, uuid, unit, *, system):
    manager = ("systemctl",) if system else ("systemctl", "--user")
    pid = int(command(*manager, "show", unit, "-p", "MainPID", "--value"))
    group = command(*manager, "show", unit, "-p", "ControlGroup", "--value")
    if pid <= 1 or not group.startswith("/"):
        raise ValueError(f"{unit} does not have a running main process")
    proc = unit_process(pid, group)
    listener = command("ss", "-Hlnpt", f"sport = :{loan.donor_port}")
    if f"pid={pid}," not in listener or f"127.0.0.1:{loan.donor_port} " not in listener:
        raise ValueError("The expected TRELLIS unit does not own the loopback listener")
    for line in ixsmi(loan, "--query-compute-apps=gpu_uuid,pid").splitlines():
        process_uuid, compute_pid = (item.strip() for item in line.split(","))
        if process_uuid != uuid or not compute_pid.isdecimal() or int(compute_pid) <= 1:
            raise ValueError("Unexpected CoreX compute process record")
        unit_process(int(compute_pid), group)
    return proc


def legacy_donor_spec(repo, registry, fleet, loan, uuid, pci):
    proc = verify_donor_processes(loan, uuid, loan.legacy_unit, system=False)
    argv = [os.fsdecode(item) for item in (proc / "cmdline").read_bytes().split(b"\0") if item]
    vendor = repo / "third_party/FastTrellis2/fasttrellis2/runtime/trellis_service.py"
    config_path = fleet / HOSTS[loan.host] / f"trellis-{loan.gpu}/config.json"
    if (argv[1:] != ["-u", str(fleet / "trellis_entry.py"), str(vendor), "--config", str(config_path)]
            or (proc / "cwd").resolve() != repo):
        raise ValueError("The legacy TRELLIS unit does not run the expected checkout and configuration")
    config = json.loads(config_path.read_text())
    output = trellis_output_root(fleet, HOSTS[loan.host], loan.gpu).resolve(strict=True)
    if (config.get("port") != loan.donor_port or config.get("host") != "127.0.0.1"
            or Path(config["api_output_dir"]).resolve(strict=True) != output):
        raise ValueError("Legacy TRELLIS storage and port do not match the fleet route")
    environment = dict(os.fsdecode(item).split("=", 1)
                       for item in (proc / "environ").read_bytes().split(b"\0") if b"=" in item)
    preserved = {
        "HOME", "LANG", "LOGNAME", "PATH", "SHELL", "USER", "XDG_DATA_DIRS", "XDG_RUNTIME_DIR",
        "ATTN_BACKEND", "SPARSE_ATTN_BACKEND", "SPARSE_CONV_BACKEND", "OMP_NUM_THREADS", "OMP_WAIT_POLICY",
        "GOMP_SPINCOUNT", "LD_LIBRARY_PATH", "IMAGEIO_FFMPEG_EXE", "TRITON_CACHE_DIR",
        "FLEX_GEMM_AUTOTUNE_CACHE_PATH", "TRANSFORMERS_OFFLINE", "COREX_HOME", "CUDA_HOME",
    }
    prefixes = ("FASTTRELLIS2_", "HF_", "PYTHON")
    runtime = {key: value for key, value in environment.items() if key in preserved or key.startswith(prefixes)}
    if not runtime.get("FASTTRELLIS2_API_KEY") or not runtime.get("LD_LIBRARY_PATH"):
        raise ValueError("The live TRELLIS process is missing its credentials or CoreX library path")
    runtime["BENCHFORGE_MODEL_DRAIN"] = str(drain_marker(registry, loan.host, loan.donor_port + loan.offset))
    return {"gpu": loan.gpu, "pci": pci, "port": loan.donor_port, "cwd": str(repo),
            "argv": [*argv, "--gpu", "0"], "env": runtime}


def existing_donor(registry, fleet, loan, uuid, pci):
    item = loan.record()["donor"]
    spec_path = (registry / loan.host / item["spec"]).resolve(strict=True)
    spec = read_spec(spec_path)
    marker = str(drain_marker(registry, loan.host, item["port"]))
    if (spec_path.parent != registry / loan.host or spec["gpu"] != loan.gpu
            or spec["pci"].lower()[-12:] != pci[-12:] or spec["port"] != loan.donor_port):
        raise ValueError("The system TRELLIS spec does not match the physical card and fleet route")
    if authorized_worker(item["unit"], spec_path, spec) != "active":
        raise ValueError("The registered system TRELLIS donor is inactive")
    if loan.gpu in active_card_assignments(excluding=(item["unit"],)):
        raise ValueError("Another system unit owns this GPU")
    verify_donor_processes(loan, uuid, item["unit"], system=True)
    report = trellis_status(spec).get("benchforge_drain")
    output = trellis_output_root(fleet, HOSTS[loan.host], loan.gpu).resolve(strict=True)
    if (spec["env"].get("BENCHFORGE_MODEL_DRAIN") != marker or not isinstance(report, dict)
            or report.get("marker") != marker or report.get("output_root") != str(output)
            or report.get("draining") is not False):
        raise ValueError("System TRELLIS does not expose the expected drain and receipt storage")
    return spec


def isaac_specs(repo, registry, loan, uuid, pci):
    isaac = repo / "third_party/IsaacSim4A100"
    old_state = str(isaac / "state/tianshu/gpu1/gpu-15")
    new_state = str(loan.state(repo))
    ports = loan.ports
    replacements = {old_state: new_state, **{f":{old}": f":{ports[role]}"
                    for role, old in PROTOTYPE_PORTS.items()}}
    interpolate = re.compile("|".join(re.escape(old) for old in replacements))

    def migrate(value):
        return interpolate.sub(lambda match: replacements[match[0]], value)

    specs = {}
    for role in ROLES:
        prototype = read_spec(registry / "gpu1" / f"{PROTOTYPE}-{role}.json")
        if prototype["cwd"] != str(isaac) or prototype["env"].get("A100SIM_STATE_ROOT") != old_state:
            raise ValueError("Isaac prototype does not match the retained fleet deployment")
        argv = [migrate(arg) for arg in prototype["argv"]]
        if role != "gateway":
            index = argv.index("--port") + 1
            if argv[index] != str(PROTOTYPE_PORTS[role]):
                raise ValueError(f"Unexpected port in the Isaac {role} prototype")
            argv[index] = str(ports[role])
        env = {key: migrate(value) for key, value in prototype["env"].items()}
        env.update(ISAAC_GPU=str(loan.gpu), ISAACSIM_GPU_UUID=uuid, ISAACSIM_GPU_PCI=pci,
                   ISAACSIM_GPU_INDEX=str(loan.gpu), ISAACSIM_GRPC_PORT=str(ports["gateway"]),
                   ISAACSIM_PORT=str(ports["generic"]), TIANSHU_SCENE_PORT=str(ports["scenes"]))
        env.pop("BENCHFORGE_ISAAC_DRAIN", None)
        if role == "gateway":
            env["BENCHFORGE_ISAAC_DRAIN"] = str(pending_isaac(registry, loan.host, ports["gateway"] + loan.offset))
        specs[loan.isaac_name(role)] = {**prototype, "gpu": loan.gpu, "pci": pci,
                                      "gpu_access": role != "gateway", "argv": argv,
                                      "env": env, "port": ports[role]}
    return specs


def write_private(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent) as output:
        output.write(content)
        output.flush()
        os.link(output.name, path)


def name_and_spec(name):
    return {"unit": f"benchforge-corex-{name}.service", "spec": f"{name}.json"}


def stage(repo, registry, fleet, loan, *, apply):
    local = registry / loan.host
    if (local / f"quarantine-gpu-{loan.gpu}").is_file():
        raise ValueError(f"GPU {loan.gpu} is quarantined")
    state = loan.state(repo)
    if state.exists() or state.is_symlink():
        raise ValueError(f"The designated Isaac state already exists: {state}")
    for port in loan.ports.values():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
    uuid, pci = hardware(loan)
    donor_path = local / f"{loan.donor_name}.json"
    system_donor = donor_path.exists() or donor_path.is_symlink()
    if system_donor:
        donor = existing_donor(registry, fleet, loan, uuid, pci)
        pci = donor["pci"]
    else:
        if loan.gpu in active_card_assignments():
            raise ValueError("Another system unit owns this GPU")
        donor = legacy_donor_spec(repo, registry, fleet, loan, uuid, pci)
    current = trellis_status(donor)
    if current.get("state") != "ready":
        raise ValueError("The existing TRELLIS service must be healthy")
    specs = isaac_specs(repo, registry, loan, uuid, pci)
    if not system_donor:
        specs[loan.donor_name] = donor

    record = loan.record()
    manifest = local / "autoscale.json"
    records = json.loads(manifest.read_text()) if manifest.is_file() else []
    standbys = read_standbys(registry, enrollment=(loan.host, [*records, record]))
    selected = next(worker for worker in standbys if worker.host == loan.host and worker.port == record["port"])
    validate_routes(registry, standbys, selected)
    enrollment = local / f"loan-gpu{loan.gpu}.json"
    staged = [local / (name + ".json") for name in specs]
    if any(path.exists() or path.is_symlink() for path in (*staged, enrollment)):
        raise FileExistsError(f"A GPU {loan.gpu} loan specification is already staged")
    if apply:
        scenes = state / "scenes"
        scenes.mkdir(parents=True)
        written = []
        try:
            fleet_config = scenes / ".fleet-root"
            write_private(fleet_config, str(state.parents[1].resolve()) + "\n")
            written.append(fleet_config)
            for path, spec in zip(staged, specs.values()):
                write_private(path, json.dumps(spec, indent=2) + "\n")
                written.append(path)
            write_private(enrollment, json.dumps(record, indent=2) + "\n")
        except BaseException:
            for path in written:
                path.unlink()
            scenes.rmdir()
            state.rmdir()
            raise
    return {"host": loan.host, "gpu": loan.gpu, "pci": pci, "uuid": uuid,
            "legacy": None if system_donor else loan.legacy_unit,
            "trellis_state": current["state"], "trellis_queue": current.get("queue"),
            "trellis_active_requests": current.get("active_requests"), "enrollment": str(enrollment),
            "specifications": [str(path) for path in staged], "record": record, "staged": apply,
            "peer_ports": [loan.ports[role] for role in ("gateway", "scenes")] if loan.offset else []}


def check_donor(registry, fleet, loan, action):
    item = loan.record()["donor"]
    spec = read_spec(registry / loan.host / item["spec"])
    if action == "legacy-idle":
        current = trellis_status(spec)
        if (command("systemctl", "--user", "is-active", loan.legacy_unit) != "active"
                or current.get("state") != "ready" or any(
                    type(current.get(key)) is not int or current[key] != 0 for key in ("queue", "active_requests")
                )):
            raise ValueError("Legacy TRELLIS is not idle")
        if not drain_marker(registry, loan.host, item["port"]).is_file():
            raise ValueError("The model pool drain marker must precede legacy shutdown")
    else:
        output = trellis_output_root(fleet, HOSTS[loan.host], loan.gpu).resolve(strict=True)
        if command("systemctl", "is-active", item["unit"]) != "active" or not trellis_ready(spec, output):
            raise ValueError("System TRELLIS is not ready against its existing receipt directory")
    return {"host": loan.host, "gpu": loan.gpu, "port": loan.donor_port, "status": action}


def check_pool(fleet, loan):
    credentials = json.loads((fleet / "242/credentials/trellis.json").read_text())
    request = Request("http://127.0.0.1:19301/pool", headers={
        "Authorization": "Bearer " + credentials["FASTTRELLIS2_API_KEY"],
    })
    with urlopen(request, timeout=5) as response:
        rows = json.load(response)
    port = loan.donor_port + loan.offset
    match = [row for row in rows if (row.get("host"), row.get("gpu"), row.get("port"))
             == (HOSTS[loan.host], loan.gpu, port)]
    if (len(match) != 1 or match[0].get("draining") is not True
            or match[0].get("history_available") is not True or match[0].get("inflight") != 0):
        raise ValueError(f"{loan.host} GPU {loan.gpu} is not drained with receipt reads enabled on the coordinator")
    return {"host": loan.host, "gpu": loan.gpu, "port": port, "status": "pool-gated"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "legacy-idle", "donor-ready", "pool-gated", "pause", "resume"))
    parser.add_argument("--fleet", required=True, type=Path)
    parser.add_argument("--host", choices=HOSTS, help="Physical host alias for the loan")
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--apply", action="store_true", help="Write the staged runtime specs and enrollment record")
    args = parser.parse_args()
    local = socket.gethostname().split(".", 1)[0]
    host = args.host or ("gpu1" if args.action == "pool-gated" else local)
    required = "gpu2" if args.action == "pool-gated" else host
    if host not in HOSTS or local != required or os.getuid() == 0:
        parser.error(f"Run as the deployment account on {required}")
    if args.apply and args.action != "stage":
        parser.error("--apply is only used with stage")
    repo = Path(__file__).resolve().parents[3]
    registry = repo / ".benchforge/run/corex-workers"
    loan = Loan(host, args.gpu)
    try:
        fleet = args.fleet.resolve(strict=True)
        loan.donor_port
        if args.action == "stage":
            value = stage(repo, registry, fleet, loan, apply=args.apply)
        elif args.action == "pool-gated":
            value = check_pool(fleet, loan)
        elif args.action in {"pause", "resume"}:
            marker = paused_loan(registry, host, loan.record()["port"])
            if args.action == "pause":
                marker.touch()
            else:
                marker.unlink(missing_ok=True)
            value = {"host": host, "gpu": loan.gpu, "status": args.action, "marker": str(marker)}
        else:
            value = check_donor(registry, fleet, loan, args.action)
        print(json.dumps(value))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
