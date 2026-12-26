"""BenchForge's loopback model gateway with GPU-aware admission and durable affinity."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
import hmac
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import itertools
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from threading import Condition, Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

if __package__:
    from .sam_failover import SEGMENT_PATH, SEGMENT_REVISION, SEGMENT_STREAM, handle_segmentation
    from .corex_autoscale import MODEL_KEYS as KEYS, MODEL_PORTS as PORTS, read_standbys, shared_device_load
    from .corex_resources import HOSTS, drain_marker, fleet_snapshots, trellis_output_root
else:
    from sam_failover import SEGMENT_PATH, SEGMENT_REVISION, SEGMENT_STREAM, handle_segmentation
    from corex_autoscale import MODEL_KEYS as KEYS, MODEL_PORTS as PORTS, read_standbys, shared_device_load
    from corex_resources import HOSTS, drain_marker, fleet_snapshots, trellis_output_root

PROBES = {'trellis': '/ready', 'sam': '/metrics', 'da': '/health', 'flux': '/health'}
PATHS = {
    'trellis': re.compile(r'/v1/(?:objects/(?:generations|texturings)|files)/([^/]+)(?:/(?:content|cancel))?'),
    'sam': re.compile(r'/v1/(?:interactive/sessions|videos)/([^/]+)(?:/.*)?'),
    'da': re.compile(r'/v1/(?:files|jobs|results)/([^/]+)(?:/(?:content|cancel))?'),
    'flux': re.compile(r'/v1/files/([^/]+)'),
}
LOG = logging.getLogger(__name__)
SAM_STALL_SECONDS = 120
DA_BODY_LIMIT = 36 * 1024 * 1024
TRELLIS_BODY_LIMIT = 16 * 1024 * 1024
TRELLIS_RECEIPTS = re.compile(
    r'/v1/(?:objects/(?:generations|texturings)/(objgen_[0-9a-f]{32})(/cancel)?'
    r'|files/(file_[0-9a-f]{32})(/content)?)'
)


@lru_cache(maxsize=1)
def trellis_api():
    root = Path(__file__).resolve().parents[3] / 'third_party' / 'FastTrellis2'
    sys.path.insert(0, str(root))
    try:
        return import_module('fasttrellis2.runtime.openai_api')
    finally:
        sys.path.remove(str(root))


@dataclass
class Worker:
    host: str
    gpu: int
    port: int
    family: str
    key: str
    ready: bool = False
    backlog: int = 0
    capacity: int = 1
    inflight: int = 0
    reserved: int = 0
    admissions: int = 0
    last: int = 0
    drain_report: dict | None = None
    texture_sizes: tuple[int, ...] = ()
    profiles: tuple[str, ...] = ()
    smd_profile_ready: bool = False
    sam_progress: tuple[int, ...] | None = None
    sam_progress_at: float | None = None
    sam_stalled: bool = False
    sam_segment_revision: str | None = None

    @property
    def device(self):
        return self.host, self.gpu

    @property
    def demand(self):
        return max(self.backlog, self.inflight) + self.reserved


def physical_workers(keys):
    workers = {family: [] for family in PORTS}
    for host, offset in [('242', 0), ('243', 1000)]:
        fixed = {'sam': (15 if host == '242' else 10, 8044), 'da': (11, 8045), 'flux': (2, 8036)}
        for family, (gpu, port) in fixed.items():
            workers[family].append(Worker(host, gpu, port + offset, family, keys[host, family]))
        for gpu in sorted(set(range(16)) - {2, 4, 10, 11}):
            port = (3956 if gpu == 15 else 19400 + gpu) + offset
            workers['trellis'].append(Worker(host, gpu, port, 'trellis', keys[host, 'trellis']))
    return workers


def work_status(family, data):
    def count(key, default=0):
        value = data.get(key, default)
        return value if type(value) is int and value >= 0 else default

    if family == 'trellis':
        return data.get('state') == 'ready', max(count('queue'), count('active_requests')), count('generation_capacity', count('max_requests', 64))
    if family == 'sam':
        backlog = max(count('active_images'), count('queue_images'), count('active_segment_batches')) + count('active_gpu_requests')
        return data.get('ready') is True, backlog, count('capacity_images', 256)
    if family == 'da':
        backlog = max(count('active_requests'), count('queued'), count('gpu_batches_in_progress'))
        return data.get('ready') is True, backlog, count('max_num_seqs', 1)
    backlog = max(count('active_requests'), count('queued'), count('inflight_images'))
    return data.get('ready') is True, backlog, count('max_concurrent_requests', 1)


def observe_sam_progress(worker, ready, backlog, counters, now):
    """Exclude stagnant image work from new placement, preserving session affinity."""
    if not ready or counters is None:
        return
    if backlog == 0 or counters != worker.sam_progress or worker.sam_progress_at is None:
        worker.sam_progress_at = now if backlog else None
        worker.sam_stalled = False
    elif now - worker.sam_progress_at >= SAM_STALL_SECONDS:
        worker.sam_stalled = True
    worker.sam_progress = counters


def read_worker(worker):
    conn = HTTPConnection('127.0.0.1', worker.port, timeout=3)
    try:
        conn.request('GET', PROBES[worker.family], headers={'Authorization': 'Bearer ' + worker.key})
        response = conn.getresponse()
        data = json.loads(response.read())
        ready, backlog, capacity = work_status(worker.family, data)
        textures = data.get('generation_texture_sizes', [])
        sizes = tuple(size for size in (1024, 2048, 4096) if size in textures) if isinstance(textures, list) else ()
        raw_profiles = data.get('profiles', [])
        profiles = tuple(profile for profile in raw_profiles if isinstance(profile, str)) if isinstance(raw_profiles, list) else ()
        if data.get('default_shape_provider') == 'hunyuan3d2_turbo' and 'hunyuan3d2_turbo' in data.get('shape_providers', []):
            if data.get('native_generation_override') is not True:
                profiles = tuple(profile for profile in profiles if not profile.startswith('native'))
            profiles += ('hunyuan3d2_turbo',)
        manifest = data.get('smd_adapter_manifest')
        stages = manifest.get('stages', {}) if isinstance(manifest, dict) else {}
        smd_ready = (
            data.get('smd_adapter_ready') is True
            and manifest.get('loaded') is True
            and all(
                isinstance(stages.get(stage), dict)
                and stages[stage].get('loaded') is True
                and type(stages[stage].get('merged_lora_tensor_pairs')) is int
                and stages[stage]['merged_lora_tensor_pairs'] > 0
                for stage in ('shape', 'texture')
            )
        )
        counters = None
        sam_revision = None
        if worker.family == 'sam':
            values = tuple(data.get(field, 0) for field in
                           ('completed_images', 'failed_images', 'completed_segment_prompts'))
            if all(type(value) is int and value >= 0 for value in values):
                pending = max(data.get(field, 0) for field in
                              ('active_images', 'queue_images', 'active_segment_batches'))
                counters = values, pending
            sam_revision = data.get('segment_revision')
        return (response.status == 200 and ready, backlog, max(1, capacity),
                data.get('benchforge_drain'), sizes, profiles, smd_ready, counters, sam_revision)
    except (OSError, ValueError, TypeError, AttributeError, HTTPException):
        return False, 0, 1, None, (), (), False, None, None
    finally:
        conn.close()


class Pool:
    def __init__(self, workers, database, resources, registry, *, fleet=None, keys=None,
                 max_wait=20, queue_limit=64):
        self.workers = workers
        self.db = sqlite3.connect(database, isolation_level=None, check_same_thread=False, timeout=10)
        self.db.execute('CREATE TABLE IF NOT EXISTS affinity('
                        'family TEXT, resource TEXT, port INTEGER, PRIMARY KEY(family, resource))')
        self.resources = resources
        self.registry = registry
        self.keys = keys
        self.fleet = fleet
        self.snapshots = {}
        self.host_names = {label: host for host, label in HOSTS.items()}
        self.isaac_demand = {}
        self.ready = Condition()
        self.order = itertools.count(1)
        self.waiting = {family: deque() for family in workers}
        self.max_wait = max_wait
        self.queue_limit = queue_limit

    def remember(self, worker, resources):
        with self.ready:
            self.db.executemany('INSERT OR IGNORE INTO affinity VALUES(?,?,?)',
                                [(worker.family, resource, worker.port) for resource in set(resources)])

    def owners(self, family, resources):
        with self.ready:
            found = set()
            for resource in resources:
                row = self.db.execute('SELECT port FROM affinity WHERE family=? AND resource=?',
                                      (family, resource)).fetchone()
                if row:
                    found.add(row[0])
            return found

    def measurements(self, worker):
        history = self.snapshots.get(self.host_names[worker.host], ())
        return history[0].cards.get(worker.gpu) if history else None

    def draining(self, worker):
        return self.registry is not None and drain_marker(
            self.registry, self.host_names[worker.host], worker.port).is_file()

    def history_available(self, worker):
        if worker.family != 'trellis' or self.fleet is None or self.registry is None:
            return False
        host = self.host_names[worker.host]
        marker = drain_marker(self.registry, host, worker.port).resolve()
        root = trellis_output_root(self.fleet, worker.host, worker.gpu).resolve()
        if not root.is_dir():
            return False
        if marker.is_file():
            return True
        report = worker.drain_report
        return (isinstance(report, dict) and report.get('marker') == str(marker)
                and report.get('output_root') == str(root))

    def placeable(self, worker):
        return (worker.ready and not worker.sam_stalled and not self.draining(worker)
                and self.measurements(worker) is not None)

    def supports(self, worker, *, texture_size=None, profile=None, route_host=None, segment_resume=False):
        if segment_resume and worker.sam_segment_revision != SEGMENT_REVISION:
            return False
        if texture_size is not None and texture_size not in worker.texture_sizes:
            return False
        if route_host is not None and worker.host != route_host:
            return False
        if profile is None:
            return True
        if worker.family != 'trellis' or profile not in worker.profiles:
            return False
        if profile == 'smd1024':
            return worker.smd_profile_ready
        return profile == 'hunyuan3d2_turbo' or profile.startswith('native')

    def choose(self, family, *, capacity, texture_size=None, profile=None, route_host=None, exclude_ports=(),
               segment_resume=False):
        candidates = [worker for worker in self.workers[family]
                      if worker.port not in exclude_ports and self.placeable(worker)
                      and (not capacity or worker.demand < worker.capacity)
                      and self.supports(
                          worker, texture_size=texture_size, profile=profile, route_host=route_host, segment_resume=segment_resume)]
        if not candidates:
            return None
        loads = {}
        for worker in itertools.chain.from_iterable(self.workers.values()):
            loads[worker.device] = loads.get(worker.device, 0) + worker.demand
        def score(worker):
            device = self.host_names[worker.host], worker.gpu
            demand = loads[worker.device] + self.isaac_demand.get(device, 0)
            memory, utilization = self.measurements(worker)
            return demand, worker.demand, utilization, memory, worker.last
        return min(candidates, key=score)

    def acquire(self, family, owner, *, queue, mutation, texture_size=None, profile=None, route_host=None,
                exclude_ports=(), segment_resume=False):
        with self.ready:
            if owner is not None:
                worker = next((w for w in self.workers[family] if w.port == owner), None)
                if worker is None or not self.supports(
                        worker, texture_size=texture_size, profile=profile, route_host=route_host):
                    return None
                if mutation and (worker.demand >= worker.capacity or self.draining(worker)):
                    return None
                return self.reserve(worker, mutation)
            if not queue:
                return self.reserve(
                    self.choose(family, capacity=False, texture_size=texture_size,
                                profile=profile, route_host=route_host, exclude_ports=exclude_ports,
                                segment_resume=segment_resume),
                    mutation)
            line = self.waiting[family]
            if len(line) >= self.queue_limit:
                return None
            ticket = (object(), texture_size, profile, route_host, exclude_ports, segment_resume)
            line.append(ticket)
            deadline = time.monotonic() + self.max_wait
            try:
                while True:
                    # An older request for a different texture size may have no usable worker.
                    # Preserve arrival order among requests that can use the same worker.
                    worker = self.choose(
                        family, capacity=True, texture_size=texture_size,
                        profile=profile, route_host=route_host, exclude_ports=exclude_ports,
                        segment_resume=segment_resume)
                    if worker:
                        for earlier in line:
                            if earlier is ticket:
                                return self.reserve(worker, mutation)
                            if worker.port not in earlier[4] and self.supports(
                                    worker, texture_size=earlier[1], profile=earlier[2], route_host=earlier[3],
                                    segment_resume=earlier[5]):
                                break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self.ready.wait(remaining)
            finally:
                line.remove(ticket)
                self.ready.notify_all()

    def reserve(self, worker, mutation):
        if worker:
            if mutation:
                worker.inflight += 1
                worker.last = next(self.order)
        return worker

    def release(self, worker, *, mutation, accepted):
        if not mutation:
            return
        with self.ready:
            worker.inflight -= 1
            if accepted:
                worker.reserved += 1
                worker.admissions += 1
            self.ready.notify_all()

    def load_standbys(self):
        if self.keys is None:
            return
        try:
            standbys = read_standbys(self.registry)
        except (OSError, ValueError, KeyError, TypeError) as error:
            LOG.warning('Keeping the active model inventory: %s', error)
            return
        active = {worker.port: worker for worker in itertools.chain.from_iterable(self.workers.values())}
        for standby in standbys:
            if standby.family not in self.workers:
                continue
            host = HOSTS[standby.host]
            current = active.get(standby.port)
            if current:
                if (current.family, current.host, current.gpu) != (standby.family, host, standby.gpu):
                    LOG.warning('Retaining model route on existing port %s', standby.port)
                continue
            worker = Worker(host, standby.gpu, standby.port, standby.family, self.keys[host, standby.family])
            self.workers[standby.family].append(worker)
            active[worker.port] = worker

    def refresh(self, executor):
        with self.ready:
            self.load_standbys()
            workers = list(itertools.chain.from_iterable(self.workers.values()))
            previous = {worker.port: worker.admissions for worker in workers}
        probes = executor.map(read_worker, workers)
        snapshots = fleet_snapshots(self.resources, self.registry)
        results = list(probes)
        isaac_demand = shared_device_load(self.registry, ('isaac',)) if self.registry else {}
        with self.ready:
            self.snapshots = snapshots
            self.isaac_demand = isaac_demand
            now = time.monotonic()
            for worker, (ready, backlog, capacity, drain_report, texture_sizes,
                         profiles, smd_profile_ready, counters, sam_revision) in zip(workers, results):
                if worker.family == 'sam':
                    worker.sam_segment_revision = sam_revision
                    if counters is not None:
                        progress, image_backlog = counters
                        observe_sam_progress(worker, ready, image_backlog, progress, now)
                worker.ready, worker.backlog, worker.capacity = ready, backlog, capacity
                worker.drain_report = drain_report
                worker.texture_sizes = texture_sizes
                worker.profiles = profiles
                worker.smd_profile_ready = smd_profile_ready
                if ready:
                    worker.reserved = worker.admissions - previous[worker.port]
            self.ready.notify_all()

    def status(self, family):
        with self.ready:
            bound = {port for port, in self.db.execute(
                'SELECT DISTINCT port FROM affinity WHERE family=?', (family,))}
            return [{'host': w.host, 'gpu': w.gpu, 'port': w.port, 'ready': w.ready, 'inflight': w.inflight,
                     'accepting_placement': self.placeable(w) and w.demand < w.capacity,
                     'draining': self.draining(w), 'has_affinity': w.port in bound,
                     'history_available': self.history_available(w),
                     'backlog': w.backlog, 'capacity': w.capacity, 'pending_admissions': w.reserved,
                     **({'texture_sizes': w.texture_sizes, 'profiles': w.profiles,
                          'smd_profile_ready': w.smd_profile_ready} if family == 'trellis' else {}),
                     **({'stalled': w.sam_stalled, 'pool_segment_revision': SEGMENT_REVISION,
                         'worker_segment_revision': w.sam_segment_revision} if family == 'sam' else {}),
                     'gpu_memory_mib': sample[0] if (sample := self.measurements(w)) else None,
                     'gpu_utilization': sample[1] if sample else None}
                    for w in self.workers[family]]


def references(value, *, request=False):
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str):
                if key in ('id', 'file_id', 'job_id') and len(item) <= 256:
                    yield item
                if key.endswith('_url') or key == 'url':
                    path = urlsplit(item).path
                    if path.startswith('/v1/'):
                        yield path
                if request and item.startswith('file-') and len(item) <= 256:
                    yield item
            else:
                yield from references(item, request=request)
    elif isinstance(value, list):
        for item in value:
            yield from references(item, request=request)
    elif request and isinstance(value, str) and value.startswith('file-') and len(value) <= 256:
        yield value


def upload_blocks(stream, size):
    while size:
        block = stream.read(min(size, 256 * 1024))
        if not block:
            raise ConnectionError('Incomplete model upload')
        size -= len(block)
        yield block


class PoolServer(ThreadingHTTPServer):
    request_queue_size = 256


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *unused):
        pass

    def reply(self, status, value, *, waiting=None):
        body = json.dumps(value).encode()
        self.send_response(status)
        if waiting is not None:
            self.send_header('X-BenchForge-Waiting', str(waiting))
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def error(self, status, message):
        self.reply(status, {'error': {'message': message}})

    def headers_for(self, worker, size):
        headers = {'Authorization': 'Bearer ' + worker.key}
        if size:
            headers['Content-Length'] = str(size)
        for name in ('Content-Type', 'X-Filename', 'Range', 'If-Range', 'Idempotency-Key'):
            if name in self.headers:
                headers[name] = self.headers[name]
        if worker.family == 'flux' and 'Host' in self.headers:
            headers['Host'] = self.headers['Host']
        return headers

    def shared_trellis_file(self, worker, path):
        match = re.fullmatch(r'/v1/files/file_([0-9a-f]{32})/content', path)
        if not match or self.command != 'GET' or 'Range' in self.headers:
            return None
        directory = trellis_output_root(self.server.fleet, worker.host, worker.gpu)
        job = directory / ('objgen_' + match[1])
        artifact = job / 'output/object.glb'
        if artifact.is_symlink() or not artifact.is_file() or not artifact.resolve().is_relative_to(directory.resolve()):
            return None
        receipt = json.loads((job / 'job.json').read_text())
        if receipt.get('status') == 'completed' and any(
                entry.get('file_id') == 'file_' + match[1] for entry in receipt.get('data', [])):
            return artifact
        return None

    def historical_trellis(self, worker, path):
        match = TRELLIS_RECEIPTS.fullmatch(path)
        if match is None:
            return False
        identity, cancellation, file_id, content = match.groups()
        is_cancel = identity is not None and (
            (self.command == 'DELETE' and cancellation is None)
            or (self.command == 'POST' and cancellation is not None))
        if not is_cancel and (self.command != 'GET' or cancellation is not None):
            return False
        api = trellis_api()
        output = trellis_output_root(self.server.fleet, worker.host, worker.gpu)
        receipts = api.Generations(SimpleNamespace(config={}), output, read_only=True)
        try:
            if identity:
                receipt = receipts.get(identity)
                if is_cancel and receipt.get('status') not in api.TERMINAL:
                    return False
                self.server.pool.remember(worker, references(receipt))
                self.reply(200, receipt)
            else:
                path, receipt = receipts.file(file_id)
                if content:
                    with path.open('rb') as stream:
                        self.send_response(200)
                        self.send_header('Content-Type', 'model/gltf-binary')
                        self.send_header('Content-Length', str(os.fstat(stream.fileno()).st_size))
                        self.send_header('Content-Disposition', 'attachment; filename="object.glb"')
                        self.send_header('X-BenchForge-Artifact-Source', 'shared-disk')
                        self.end_headers()
                        self.connection.sendfile(stream)
                else:
                    self.reply(200, receipt)
        except api.ApiError as error:
            self.reply(error.status, error.body())
        except (BrokenPipeError, ConnectionResetError):
            pass
        return True

    def historical_da(self, worker, path, *, missing_ok=False):
        if self.command != 'GET':
            return False
        # DA3 persists uploaded media and completed jobs under its own node directory.
        registry = self.server.pool.registry
        if registry is None:
            return False
        try:
            donor = next(entry.donor for entry in read_standbys(registry)
                         if entry.host == self.server.pool.host_names[worker.host]
                         and entry.gpu == worker.gpu and entry.donor is not None
                         and entry.donor.family == 'da' and entry.donor.port == worker.port)
            settings = json.loads(donor.spec.read_text())
            root = Path(settings['env']['DA3_DATA_DIR']).resolve(strict=True)
        except (OSError, ValueError, KeyError, StopIteration):
            return False
        match = re.fullmatch(r'/v1/files/(file-[a-f0-9]{24})(/content)?', path)
        if match:
            identity, content = match.groups()
            metadata = root / 'files' / (identity + '.json')
            artifact = root / 'files' / (identity + '.data')
            if not metadata.is_file() or not artifact.is_file():
                if missing_ok:
                    return False
                self.error(404, 'Unknown DA3 file')
                return True
            if not content:
                self.reply(200, json.loads(metadata.read_text()))
                return True
        else:
            match = re.fullmatch(r'/v1/results/([a-f0-9]{24}\.(?:npz|zip|json|ply))', path)
            if match:
                artifact = root / 'results' / match[1]
            else:
                match = re.fullmatch(r'/v1/jobs/(job-[a-f0-9]{24})', path)
                if not match:
                    return False
                record = root / 'jobs' / match[1] / 'status.json'
                if record.is_file():
                    value = json.loads(record.read_text())
                    self.reply(200, value)
                    return True
                if missing_ok:
                    return False
                self.error(404, 'Unknown DA3 job')
                return True
        if not artifact.is_file() or artifact.is_symlink():
            if missing_ok:
                return False
            self.error(404, 'Unknown or expired DA3 artifact')
            return True
        with artifact.open('rb') as stream:
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(os.fstat(stream.fileno()).st_size))
            self.end_headers()
            self.connection.sendfile(stream)
        return True

    def handle_request(self):
        family = self.server.family
        pool = self.server.pool
        if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + self.server.key):
            return self.error(401, 'invalid credentials')
        path = urlsplit(self.path).path
        if path == '/pool':
            with pool.ready:
                rows, waiting = pool.status(family), len(pool.waiting[family])
            return self.reply(200, rows, waiting=waiting)
        try:
            size = int(self.headers.get('Content-Length', 0))
        except ValueError:
            return self.error(400, 'Invalid Content-Length')
        if self.headers.get('Transfer-Encoding') or size < 0:
            return self.error(400, 'Expected a fixed Content-Length')
        if (family == 'sam' and self.command == 'POST' and path == SEGMENT_PATH
                and self.headers.get('Accept') == SEGMENT_STREAM):
            return handle_segmentation(self, pool, size, stall_seconds=SAM_STALL_SECONDS)
        match = PATHS[family].fullmatch(path)
        resources = {path, match[1]} if match else {path}
        body = upload_blocks(self.rfile, size) if size else None
        mutation = self.command == 'POST'
        json_post = mutation and size and 'json' in self.headers.get('Content-Type', '').lower()
        if json_post and (family == 'da' or family == 'trellis' and path == '/v1/objects/texturings'):
            limit = DA_BODY_LIMIT if family == 'da' else TRELLIS_BODY_LIMIT
            if size > limit:
                service = 'DA3' if family == 'da' else 'TRELLIS'
                return self.error(413, service + ' request exceeds the JSON body limit')
            body = self.rfile.read(size)
            if len(body) != size:
                return self.error(400, 'Incomplete model upload')
            try:
                payload = json.loads(body)
                if family == 'da':
                    resources.update(references(payload, request=True))
                elif isinstance(payload, dict) and isinstance(mesh := payload.get('mesh_file_id'), str):
                    resources.add(mesh)
            except (TypeError, ValueError):
                pass
        owners = pool.owners(family, resources)
        if family == 'da' and not owners and self.command == 'GET':
            # Older DA3 data may predate the affinity database. Probe only
            # the exact persisted identifier in a registered drained node.
            for candidate in pool.workers[family]:
                if pool.draining(candidate) and self.historical_da(candidate, path, missing_ok=True):
                    return
        if len(owners) > 1:
            return self.error(409, 'Referenced resources belong to different workers')
        owner = next(iter(owners), None)
        texture_size = None
        profile = self.headers.get('X-BenchForge-Trellis-Profile')
        route_host = self.headers.get('X-BenchForge-Trellis-Host')
        if profile is not None and (family != 'trellis' or profile not in {'smd1024', 'native1024_direct', 'hunyuan3d2_turbo'}
                                    or path != '/v1/objects/generations'):
            return self.error(400, 'Unsupported BenchForge TRELLIS profile routing header')
        if route_host is not None and (family != 'trellis' or route_host not in HOSTS.values()
                                       or path != '/v1/objects/generations'):
            return self.error(400, 'Unsupported BenchForge TRELLIS host routing header')
        texture_header = self.headers.get('X-BenchForge-Trellis-Texture-Size')
        if family == 'trellis' and mutation and path == '/v1/objects/generations' and texture_header is not None:
            if texture_header not in ('1024', '2048'):
                return self.error(400, 'Expected generation texture size 1024 or 2048')
            texture_size = int(texture_header)
        worker = pool.acquire(family, owner, queue=mutation, mutation=mutation,
                              texture_size=texture_size, profile=profile, route_host=route_host)
        if not worker:
            return self.error(503, 'No healthy model worker has available capacity')
        conn = HTTPConnection('127.0.0.1', worker.port, timeout=1800)
        started = accepted = False
        try:
            if family == 'da' and owner is not None and pool.draining(worker):
                if self.historical_da(worker, path):
                    return
                return self.error(503, 'The owning DA3 worker is temporarily assigned to Isaac')
            if family == 'trellis' and owner is not None:
                if pool.draining(worker):
                    if self.historical_trellis(worker, path):
                        return
                    return self.error(503, 'The owning TRELLIS worker is draining')
                artifact = self.shared_trellis_file(worker, path)
                if artifact:
                    with artifact.open('rb') as stream:
                        self.send_response(200)
                        self.send_header('Content-Type', 'model/gltf-binary')
                        self.send_header('Content-Length', str(os.fstat(stream.fileno()).st_size))
                        self.send_header('X-BenchForge-Artifact-Source', 'shared-disk')
                        self.end_headers()
                        started = True
                        self.connection.sendfile(stream)
                    return
            conn.connect()
            conn.request(self.command, self.path, body=body, headers=self.headers_for(worker, size))
            response = conn.getresponse()
            mime = response.getheader('Content-Type', 'application/octet-stream')
            data = response.read() if 'json' in mime else None
            accepted = mutation and 200 <= response.status < 300 and family in {'da', 'trellis'}
            if data is not None and 200 <= response.status < 300:
                try:
                    pool.remember(worker, references(json.loads(data)))
                except (TypeError, ValueError):
                    pass
            self.send_response(response.status)
            self.send_header('Content-Type', mime)
            length = str(len(data)) if data is not None else response.getheader('Content-Length')
            if length is not None:
                self.send_header('Content-Length', length)
            for name in ('Content-Disposition', 'Content-Range', 'Accept-Ranges', 'Retry-After'):
                if (value := response.getheader(name)) is not None:
                    self.send_header(name, value)
            self.end_headers()
            started = True
            if data is None:
                shutil.copyfileobj(response, self.wfile, 1024 * 1024)
            else:
                self.wfile.write(data)
        except (OSError, ValueError, HTTPException, sqlite3.Error):
            if not started:
                self.error(502, 'Worker response unavailable; reconcile any submitted work before retry')
        finally:
            conn.close()
            pool.release(worker, mutation=mutation, accepted=accepted)

    do_GET = do_POST = do_DELETE = handle_request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True, help='Existing benchforge-cluster runtime directory')
    parser.add_argument('--fleet', type=Path, help='Existing gpu-fleet runtime directory')
    parser.add_argument('--database', type=Path, help='Existing model-affinity SQLite file')
    parser.add_argument('--port-offset', type=int, default=0, help='Bind the four listeners at an alternate offset')
    parser.add_argument('--read-only', action='store_true', help='Expose only live routing and capacity status')
    parser.add_argument('--family', action='append', choices=tuple(PORTS),
                        help='Bind only the selected listeners during a rolling deployment')
    options = parser.parse_args()
    root = options.runtime.resolve(strict=True)
    fleet = options.fleet or root.parent / 'gpu-fleet'
    keys = {(host, family): json.loads((fleet / host / 'credentials' / f'{family}.json').read_text())[key]
            for host in HOSTS.values() for family, key in KEYS.items()}
    registry = Path(__file__).resolve().parents[3] / '.benchforge/run/corex-workers'
    database = ':memory:' if options.read_only else options.database or root / 'model-affinity.sqlite'
    trellis_api()
    pool = Pool(physical_workers(keys), database, root, registry, fleet=fleet, keys=keys)

    class ReadOnlyHandler(Handler):
        def handle_request(self):
            if self.command == 'GET' and urlsplit(self.path).path == '/pool':
                return super().handle_request()
            return self.error(405, 'Read-only model pool')
        do_GET = do_POST = do_DELETE = handle_request

    stop = Event()
    servers = []
    try:
        for family in options.family or PORTS:
            port = PORTS[family]
            server = PoolServer(('127.0.0.1', port + options.port_offset),
                                ReadOnlyHandler if options.read_only else Handler)
            server.family, server.pool = family, pool
            server.root, server.fleet, server.key = root, fleet, keys['242', family]
            servers.append(server)
        with ThreadPoolExecutor(max_workers=32) as executor:
            def monitor():
                while not stop.is_set():
                    pool.refresh(executor)
                    stop.wait(2)
            Thread(target=monitor, daemon=True).start()
            for server in servers:
                Thread(target=server.serve_forever, daemon=True).start()
            try:
                stop.wait()
            except KeyboardInterrupt:
                stop.set()
            for server in servers:
                server.shutdown()
    finally:
        for server in servers:
            server.server_close()


if __name__ == '__main__':
    main()
