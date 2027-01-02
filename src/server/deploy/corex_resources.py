"""Read the current two-host CoreX telemetry and identify unallocated capacity."""

from dataclasses import dataclass
import json
from pathlib import Path
import time


HOSTS = {"gpu2": "242", "gpu1": "243"}
CARD_COUNT = 16
SAMPLE_EXPIRY = 20
IDLE_MEMORY_MIB = 32


def drain_marker(registry, host, port):
    return registry / host / f"drain-model-{port}"


def trellis_output_root(fleet, host, gpu):
    if gpu == 15:
        instance = "service-api-242" if host == "242" else "service-api"
        return fleet.parents[1] / "work" / "model-trellis" / instance
    return fleet / host / f"trellis-{gpu}" / "outputs"


def pending_isaac(registry, host, port):
    return registry / host / f"pending-isaac-{port}"


def paused_loan(registry, host, port):
    return registry / host / f"pause-loan-{port}"


def requested_isaac(registry, host, port):
    return registry / host / f"request-isaac-{port}"


def recent_isaac_request(registry, host, port):
    try:
        age = time.time() - requested_isaac(registry, host, port).stat().st_mtime
        return -2 <= age <= 180
    except OSError:
        return False


@dataclass(frozen=True)
class Snapshot:
    timestamp: float
    cards: dict[int, tuple[int, int]]
    unavailable: set[int]


def recent_snapshots(path: Path, now: float) -> list[Snapshot]:
    """Read the tail of the append-only sampler stream, including recent failures."""
    try:
        with path.open("rb") as stream:
            end = stream.seek(0, 2)
            start = max(0, end - 16384)
            stream.seek(start)
            if start:
                stream.readline()
            lines = stream.read().splitlines(keepends=True)
    except OSError:
        return []
    snapshots = []
    for line in reversed(lines):
        if not line.endswith(b"\n"):
            continue
        try:
            sample = json.loads(line)
            timestamp = float(sample["t"])
            if not -2 <= now - timestamp <= SAMPLE_EXPIRY:
                break
            cards = {index: (memory, utilization) for index, memory, utilization in sample["cards"]}
            unavailable = set(sample.get("unavailable", ()))
            if (len(cards) != len(sample["cards"]) or cards.keys() & unavailable
                    or cards.keys() | unavailable != set(range(CARD_COUNT))
                    or any(type(value) is not int for measurements in cards.values() for value in measurements)
                    or any(memory < 0 or not 0 <= utilization <= 100 for memory, utilization in cards.values())):
                break
            if snapshots and timestamp >= snapshots[-1].timestamp:
                break
            snapshots.append(Snapshot(timestamp, cards, unavailable))
        except (KeyError, TypeError, ValueError):
            break
        if len(snapshots) == 3:
            break
    return snapshots


def fleet_snapshots(root: Path | None, registry: Path | None = None) -> dict[str, list[Snapshot]]:
    if root is None:
        return {}
    now = time.time()
    results = {}
    for host, label in HOSTS.items():
        snapshots = recent_snapshots(root / f"resources-{label}.jsonl", now)
        if registry is not None:
            quarantined = {gpu for gpu in range(CARD_COUNT)
                           if (registry / host / f"quarantine-gpu-{gpu}").is_file()}
            snapshots = [Snapshot(sample.timestamp,
                                  {gpu: value for gpu, value in sample.cards.items() if gpu not in quarantined},
                                  sample.unavailable | quarantined)
                         for sample in snapshots]
        results[host] = snapshots
    return results


def idle_cards(snapshots, assigned=()):
    """Return candidates for a local live check; existing service assignments are excluded."""
    protected = set(assigned)
    return [
        (host, index)
        for host, history in snapshots.items()
        if len(history) == 3 and history[0].timestamp - history[-1].timestamp >= 8
        for index in range(CARD_COUNT)
        if (host, index) not in protected
        and all(index in snap.cards and snap.cards[index][0] <= IDLE_MEMORY_MIB and snap.cards[index][1] == 0
                for snap in history)
    ]
