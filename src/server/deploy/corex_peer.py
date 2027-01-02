"""Add a narrowly scoped loopback peer tunnel without recycling existing SSH tunnels."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import socket
import tempfile


PEER = "182.18.83.243"


def authorize(public_key, ports, *, revoke=False):
    if socket.gethostname().split(".", 1)[0] != "gpu1":
        raise ValueError("Peer authorization belongs on gpu1")
    key = public_key.read_text().strip()
    algorithm, blob = key.split()[:2]
    marker = f" {algorithm} {blob}"
    auth = Path.home() / ".ssh" / "authorized_keys"
    registry = Path(__file__).resolve().parents[3] / ".benchforge/run/corex-workers/gpu1"
    with (registry / ".peer-authorization.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = auth.read_text().splitlines(keepends=True)
        matches = [i for i, line in enumerate(lines) if marker in line]
        if len(matches) != 1:
            raise ValueError("Expected exactly one existing fleet credential")
        i = matches[0]
        options, suffix = lines[i].split(marker, maxsplit=1)
        expected = {"from=\"182.18.83.242\"", "restrict", "port-forwarding", "command=\"/bin/false\""}
        existing = set(options.split(","))
        if not expected <= existing or any(
            option not in expected and not re.fullmatch(r'permitopen="127\.0\.0\.1:\d+"', option)
            for option in existing
        ):
            raise ValueError("Existing credential does not match the restricted fleet configuration")
        destinations = [f'permitopen="127.0.0.1:{port}"' for port in ports]
        if revoke:
            updated = [option for option in options.split(",") if option not in destinations]
        else:
            updated = [options, *(option for option in destinations if option not in existing)]
        if ",".join(updated) == options:
            return
        lines[i] = ",".join(updated) + marker + suffix
        fd, name = tempfile.mkstemp(prefix=".benchforge-keys.", dir=auth.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.writelines(lines)
            os.chmod(name, auth.stat().st_mode & 0o777)
            os.replace(name, auth)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def unit(ports):
    if socket.gethostname().split(".", 1)[0] != "gpu2":
        raise ValueError("Peer forward unit belongs on gpu2")
    forwards = " ".join(f"-L 127.0.0.1:{port + 1000}:127.0.0.1:{port}" for port in ports)
    print(f"""[Unit]
Description=BenchForge additional CoreX loopback peer tunnel
After=network.target
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/ssh -NT -o BatchMode=yes -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=%h/.ssh/benchforge_gpu_known_hosts -o StrictHostKeyChecking=yes -o ConnectTimeout=7 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -i %h/.ssh/benchforge_gpu_242_to_243 {forwards} hujianwei@{PEER}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target""")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("authorize", "revoke", "unit"))
    parser.add_argument("ports", nargs="+", type=int)
    parser.add_argument("--public-key", type=Path)
    options = parser.parse_args()
    if not all(1024 <= port <= 64535 for port in options.ports) or len(set(options.ports)) != len(options.ports):
        parser.error("Expected distinct unprivileged peer ports")
    if options.action in ("authorize", "revoke"):
        if not options.public_key:
            parser.error("The existing fleet public key is required")
        authorize(options.public_key, options.ports, revoke=options.action == "revoke")
    else:
        unit(options.ports)
