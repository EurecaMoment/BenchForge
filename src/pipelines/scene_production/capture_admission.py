"""Adjust new capture admissions from queued work and live Isaac capacity."""
import time
from shutil import disk_usage
from pathlib import Path


def available_memory_fraction():
    """Use the tightest host or cgroup memory limit visible to this scheduler."""
    fractions = []
    try:
        rows = Path('/proc/meminfo').read_text().splitlines()
        mem = {k: int(v.split()[0]) for k, v in (line.split(':', 1) for line in rows)}
        fractions.append(mem['MemAvailable'] / mem['MemTotal'])
        root = Path('/sys/fs/cgroup')
        groups = Path('/proc/self/cgroup').read_text().splitlines()
        group = next((line[3:] for line in groups if line.startswith('0::')), None)
        if group is not None:
            scope = root / group.lstrip('/')
            while scope.is_relative_to(root):
                maximum = scope / 'memory.max'
                if maximum.exists() and (limit := maximum.read_text().strip()) != 'max':
                    used = int((scope / 'memory.current').read_text())
                    fractions.append(max(0, 1 - used / max(1, int(limit))))
                scope = scope.parent
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        pass
    return min(fractions) if fractions else None


class CaptureAdmission:
    """One execution and one preparation slot per ready worker, bounded by policy."""

    def __init__(self, probe, maximum, *, clock=time.monotonic, memory=available_memory_fraction,
                 artifact_root=None, artifact_free_reserve=0):
        self.probe = probe
        self.maximum = maximum
        self.clock = clock
        self.memory = memory
        self.artifact_root = artifact_root
        self.artifact_free_reserve = artifact_free_reserve
        self.free_artifact_bytes = None
        self.next_probe = 0
        self.next_increase = 0
        self.workers = []
        self.free_memory = None
        self.target = 0
        self.status = {'mode': 'adaptive', 'reason': 'starting', 'target': 0}

    def limit(self, active, waiting):
        now = self.clock()
        if now >= self.next_probe:
            self.workers = self.probe()
            self.free_memory = self.memory()
            if self.artifact_root is not None:
                self.free_artifact_bytes = disk_usage(self.artifact_root).free
            self.sample_time = time.time()
            self.next_probe = now + 10

        ready = [w for w in self.workers if w['ready']]
        queued = sum(w['queued'] for w in ready)
        # An RPC that has left the gateway queue may still wait behind the
        # running render on the same scene worker.
        backed_up = sum(w['queued'] > 0 or w['running'] > 1 for w in ready)
        capacity = 2 * len(ready) - backed_up
        desired = min(self.maximum, active + waiting, capacity)
        reason = 'demand'
        if self.free_artifact_bytes is not None and self.free_artifact_bytes < max(1, self.artifact_free_reserve):
            desired, reason = 0, 'artifact_storage_pressure'
        elif not ready:
            reason = 'no_ready_worker'
        elif self.free_memory is not None and self.free_memory <= 0.10:
            desired, reason = 0, 'memory_pressure'
        elif self.free_memory is not None and self.free_memory <= 0.20:
            desired, reason = min(desired, active, len(ready)), 'memory_guard'
        elif backed_up == len(ready):
            desired, reason = min(desired, active), 'downstream_backlog'
        elif capacity < active + waiting:
            reason = 'worker_capacity'
        elif self.maximum < active + waiting:
            reason = 'configured_limit'

        if desired <= self.target:
            self.target = desired
        elif now >= self.next_increase:
            # Fill idle workers immediately. Admit overlapping preparation gradually.
            idle = sum(not w['busy'] and not w['queued'] for w in ready)
            self.target = min(desired, max(self.target, active) + max(1, idle))
            self.next_increase = now + 20
        self.status = {
            'mode': 'adaptive', 'target': self.target, 'maximum': self.maximum,
            'active': active, 'waiting': waiting, 'ready_workers': len(ready),
            'gateway_queued': queued, 'workers_with_backlog': backed_up, 'available_memory_fraction': self.free_memory,
            'reason': reason, 'workers': self.workers, 'sample_time': self.sample_time,
            'free_artifact_bytes': self.free_artifact_bytes,
            'minimum_artifact_free_bytes': self.artifact_free_reserve,
        }
        return self.target
