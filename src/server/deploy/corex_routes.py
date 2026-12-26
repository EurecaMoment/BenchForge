"""Validate the fixed and enrolled Isaac gateway addresses."""
import json
import re

if __package__:
    from .corex_resources import CARD_COUNT, HOSTS
else:
    from corex_resources import CARD_COUNT, HOSTS


def read_inventory(path):
    return validate_inventory(json.loads(path.read_text()))


def validate_inventory(entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= len(HOSTS) * CARD_COUNT:
        raise ValueError("Expected one to 32 configured Isaac gateways")
    names, ports = set(), set()
    for entry in entries:
        name, host, port, gpu = (entry[field] for field in ("name", "host", "port", "gpu"))
        scene_port = entry.get("scene_port")
        session_state = entry.get("session_state")
        if (session_state is not None and (not isinstance(session_state, str)
                or not re.fullmatch(r"gpu-\d{1,2}(?:-[A-Za-z0-9_-]+)?", session_state))):
            raise ValueError("Invalid retained scene state directory")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                or host not in HOSTS or type(gpu) is not int or not 0 <= gpu < CARD_COUNT
                or type(port) is not int or not 1 <= port <= 65535
                or scene_port is not None and (type(scene_port) is not int or not 1 <= scene_port <= 65535)
                or name in names):
            raise ValueError("Invalid or duplicate Isaac gateway entry")
        names.add(name)
        endpoints = [port] if scene_port is None else [port, scene_port]
        if len(set(endpoints)) != len(endpoints) or not ports.isdisjoint(endpoints):
            raise ValueError("The Isaac gateway and renderer ports must be unique")
        ports.update(endpoints)
    return entries


def add_standby_routes(entries, standbys):
    definitions = list(entries)
    ports = {entry["port"]: entry for entry in definitions}
    for worker in standbys:
        if worker.family != "isaac":
            continue
        current = ports.get(worker.port)
        if current is not None:
            if ((current["host"], current["gpu"]) != (worker.host, worker.gpu)
                    or worker.scene_port is not None and current.get("scene_port") != worker.scene_port):
                raise ValueError("An Isaac standby cannot reuse a different fleet route")
            continue
        if worker.scene_port is None:
            raise ValueError("A new Isaac standby route requires a renderer health port")
        entry = {"name": f"corex-{worker.host}-{worker.gpu}-{worker.port}", "host": worker.host,
                 "port": worker.port, "gpu": worker.gpu, "scene_port": worker.scene_port}
        definitions.append(entry)
        ports[worker.port] = entry
    return validate_inventory(definitions)
