"""Move a retained Isaac scene worker to another local CoreX card."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from urllib.request import urlopen

from corex_worker import read_spec



def manager(*args):
    return subprocess.check_output(["sudo", "-n", "systemctl", *args], text=True).strip()


def health(port):
    with urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
        return json.load(response)


def output(spec):
    return Path(spec["argv"][spec["argv"].index("--output") + 1])


def prepare(args, old, replacement, release):
    if replacement.exists() or release.exists():
        raise ValueError("Use a new replacement specification")
    if old["gpu"] == args.gpu:
        raise ValueError("The target GPU is the source GPU")
    if old["argv"][1:4] != ["-m", "tianshu.worker", "scenes"]:
        raise ValueError("Expected a standard retained scene worker")
    if "--handoff-port" in old["argv"] or not 1024 < args.standby_port < 65536:
        raise ValueError("Expected an unused standby port and original specification")
    spec = {**old, "gpu": args.gpu, "pci": args.pci}
    spec["env"] = {
        **old["env"],
        "ISAACSIM_GPU_UUID": args.uuid,
        "TIANSHU_CAMERA_LIBRARY": str(args.renderer.resolve(strict=True)),
    }
    spec["argv"] = [*old["argv"], "--handoff-port", str(args.standby_port),
                    "--handoff-release", str(release)]
    with os.fdopen(os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(spec, f)
    return spec


def switch(args, old, replacement, release):
    spec = read_spec(replacement)
    if output(old) != output(spec) or old["port"] != spec["port"]:
        raise ValueError("A replacement must retain the service port and scene state")
    if release.exists():
        raise ValueError("This replacement has already been activated")
    unit = args.source_unit
    if manager("show", unit, "-p", "ActiveState", "--value") != "active":
        raise ValueError("Source worker is not active")
    pid = manager("show", unit, "-p", "MainPID", "--value")
    cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    if b"tianshu.worker" not in cmd or os.fsencode(output(old)) not in cmd:
        raise ValueError("Source unit does not own the specified scene queue")
    standby = int(spec["argv"][spec["argv"].index("--handoff-port") + 1])
    status = health(standby)
    if status.get("status") != "ready" or status.get("physical_gpu") != spec["gpu"]:
        raise ValueError("Target card has not passed the standby render")
    source = health(int(old["port"]))
    if source.get("active_job") != args.running_job:
        raise ValueError("Source queue changed before cutover")
    jobs = output(old) / "jobs"
    record_path = jobs / args.running_job / "job.json"
    request = json.loads((record_path.parent / "request.json").read_text())
    manager("stop", unit)
    try:
        record = json.loads(record_path.read_text())
        manifest = jobs / ".planned-restart.json"
        if manifest.exists():
            raise ValueError("An earlier planned restart has not been consumed")
        if request["operation"] == "scene.capture" and record["state"] == "running":
            temp = manifest.with_suffix(".tmp")
            temp.write_text(json.dumps([args.running_job]))
            temp.replace(manifest)
        release.touch(exist_ok=False)
    except BaseException:
        manager("start", unit)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("replacement", type=Path)
    parser.add_argument("--release", required=True, type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    stage = actions.add_parser("prepare")
    stage.add_argument("--gpu", type=int, required=True)
    stage.add_argument("--pci", required=True)
    stage.add_argument("--uuid", required=True)
    stage.add_argument("--renderer", required=True, type=Path)
    stage.add_argument("--standby-port", type=int, required=True)
    activate = actions.add_parser("switch")
    activate.add_argument("--source-unit", required=True)
    activate.add_argument("--running-job", required=True)
    args = parser.parse_args()
    old = read_spec(args.original)
    replacement = args.replacement.resolve()
    release = args.release.resolve()
    if args.action == "prepare":
        prepare(args, old, replacement, release)
    else:
        switch(args, old, replacement, release)


if __name__ == "__main__":
    main()
