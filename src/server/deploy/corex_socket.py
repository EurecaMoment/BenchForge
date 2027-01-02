"""Render a systemd socket and stream relay for a relocated loopback worker."""
import argparse


def render(service, listen_port, worker_port, *, user_units=False):
    if listen_port == worker_port or not all(0 < p < 65536 for p in (listen_port, worker_port)):
        raise ValueError("Expected different, valid loopback ports")
    service_prefix = "benchforge-gpu-isaac-" if user_units else "benchforge-corex-"
    if not service.startswith(service_prefix) or not service.endswith(".service") or not all(
        c.isalnum() or c in "-." for c in service
    ):
        raise ValueError("Expected a BenchForge system service name")
    socket = f"""[Socket]
ListenStream=127.0.0.1:{listen_port}
NoDelay=true

[Install]
WantedBy=sockets.target
"""
    identity = "" if user_units else "DynamicUser=yes\n"
    proxy = f"""[Unit]
After={service}
Requires={service}

[Service]
ExecStart=/lib/systemd/systemd-socket-proxyd 127.0.0.1:{worker_port}
{identity}NoNewPrivileges=yes
"""
    return socket, proxy


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("socket", "service"))
    parser.add_argument("worker")
    parser.add_argument("listen", type=int)
    parser.add_argument("upstream", type=int)
    parser.add_argument("--user-units", action="store_true")
    args = parser.parse_args()
    units = render(args.worker, args.listen, args.upstream, user_units=args.user_units)
    print(units[args.kind == "service"], end="")
