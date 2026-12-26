"""Route Tianshu simulator jobs while preserving their durable gateway affinity."""
import argparse
import asyncio
import contextlib
import gzip
import itertools
import json
import logging
import re
import signal
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

from google.protobuf.json_format import MessageToDict

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection

if __package__:
    from .corex_autoscale import MODEL_PORTS, read_standbys, shared_device_load
    from .corex_routes import add_standby_routes, read_inventory
    from .corex_resources import (
        CARD_COUNT, HOSTS, fleet_snapshots, idle_cards, pending_isaac, recent_isaac_request, requested_isaac,
    )
else:
    from corex_autoscale import MODEL_PORTS, read_standbys, shared_device_load
    from corex_routes import add_standby_routes, read_inventory
    from corex_resources import (
        CARD_COUNT, HOSTS, fleet_snapshots, idle_cards, pending_isaac, recent_isaac_request, requested_isaac,
    )


REPO = Path(__file__).resolve().parents[3] / 'third_party/IsaacSim4A100'
SERVICE = 'isaacsim_rpc.v1.SimulationService'

LOG = logging.getLogger(__name__)

sys.path.insert(0, str(REPO / 'rtx4090_grpc' / 'generated'))
sys.path.insert(0, str(REPO))
from isaacsim_rpc.v1 import simulation_pb2 as pb, simulation_pb2_grpc as rpc
from tianshu.capture_schema import with_tianshu_capture_modes


@dataclass
class Node:
    name: str
    host: str
    port: int
    channel: grpc.aio.Channel
    stub: rpc.SimulationServiceStub
    gpu: int
    scene_port: int | None = None
    scene_status: dict | None = None
    drain_status: dict | None = None
    last_asset: int = 0
    asset_reservations: dict = field(default_factory=dict)
    status: pb.HealthResponse | None = None
    recently_admitted: int = 0
    inflight_mutations: int = 0
    session_state: str | None = None

    @property
    def sessions(self):
        directory = self.session_state or f'gpu-{self.gpu}'
        return REPO / 'state' / 'tianshu' / self.host / directory / 'scenes' / 'sessions'

    @property
    def queued(self):
        gateway_depth = self.status.queue_depth if self.status is not None else 0
        return max(gateway_depth, (self.scene_status or {}).get("queue_depth", 0))

    @property
    def score(self):
        scene = self.scene_status or {}
        active = (self.status and self.status.active_job) or scene.get("active_job") or scene.get("active_jobs")
        return self.queued + bool(active) + self.recently_admitted + self.inflight_mutations

    @property
    def renderer_ready(self):
        if self.scene_port is None and self.scene_status is None:
            return True
        scene = self.scene_status or {}
        return (scene.get("status") == "ready" and not scene.get("gpu_quarantined", False)
                and scene.get("compute_ready", True) is True)

    @property
    def hybrid_ready(self):
        scene = self.scene_status or {}
        return scene.get('hybrid_render_ready') is True and scene.get('hybrid_queue_ready') is True

    @property
    def identity(self):
        return self.host, self.port, self.gpu, self.scene_port, self.session_state


def scene_health(port):
    with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
        return json.load(response)


def read_device_uuids(state):
    devices = {}
    for host, label in HOSTS.items():
        try:
            catalog = json.loads((state / label / "gpus.json").read_text())
            devices[host] = {card["uuid"]: int(index) for index, card in catalog.items()}
        except (OSError, ValueError, TypeError, KeyError):
            LOG.warning("GPU UUID inventory is unavailable for %s", host)
    return devices


class Router(rpc.SimulationServiceServicer):
    def __init__(self, inventory, health_service, state, resources=None, *, dry_run=False):
        self.inventory = inventory
        self.nodes = []
        self.device_uuids = read_device_uuids(state)
        self.resources = resources
        self.snapshots = {}
        self.other_demand = {}
        self.inventory_error = None
        self.reload_inventory()
        self.health_service = health_service
        self.turn = itertools.count()
        self.db = sqlite3.connect(':memory:' if dry_run else state / 'isaac-routes.sqlite3', isolation_level=None)
        self.db.execute('''CREATE TABLE IF NOT EXISTS routes(
            kind TEXT, identity TEXT, node TEXT, PRIMARY KEY(kind, identity))''')

    def reload_inventory(self):
        entries = read_inventory(self.inventory)
        try:
            entries = add_standby_routes(entries, read_standbys(self.inventory.parent.parent))
        except (OSError, ValueError, TypeError, KeyError) as error:
            if self.nodes:
                raise
            LOG.warning("Starting with the configured Isaac routes: %s", error)
        definitions = {entry["name"]: (entry["host"], entry["port"], entry["gpu"], entry.get("scene_port"), entry.get("session_state"))
                       for entry in entries}
        if any(definitions.get(node.name) != node.identity for node in self.nodes):
            raise ValueError("An existing Isaac gateway must retain its logical identity and endpoint")
        existing = {node.name for node in self.nodes}
        for name, (host, port, gpu, scene_port, session_state) in definitions.items():
            if name in existing:
                continue
            channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
            self.nodes.append(Node(name, host, port, channel, rpc.SimulationServiceStub(channel), gpu, scene_port,
                                   session_state=session_state))

    def device(self, node):
        scene = node.scene_status or {}
        if "physical_gpu" in scene and type(scene["physical_gpu"]) is int:
            return node.host, scene["physical_gpu"]
        uuid = node.status.gpu_uuid if node.status is not None else None
        return node.host, self.device_uuids.get(node.host, {}).get(uuid, node.gpu)

    def measurements(self, node):
        host, gpu = self.device(node)
        history = self.snapshots.get(host, [])
        if history:
            return history[0].cards.get(gpu)
        return None

    def has_valid_device_identity(self, node):
        """Use the renderer's physical index when its gateway is on a different GPU."""
        physical_gpu = (node.scene_status or {}).get("physical_gpu")
        if physical_gpu is not None:
            return type(physical_gpu) is int and 0 <= physical_gpu < CARD_COUNT
        uuid = node.status.gpu_uuid if node.status is not None else ""
        inventory = self.device_uuids.get(node.host, {})
        return not uuid or not inventory or uuid in inventory

    def placements(self, capability=None):
        nodes = self.available_placements()
        if capability == 'hybrid':
            return [node for node in nodes if node.hybrid_ready]
        if capability == 'retained_imu':
            return [node for node in self.placements('retained_multi_room')
                    if (node.scene_status or {}).get('retained_imu') is True
                    and (node.scene_status or {}).get('gateway_retained_imu') is True]
        if capability in {'retained_interaction', 'retained_control', 'retained_multi_room', 'retained_gripper_joint', 'sensor_history'}:
            key = 'retained_joint_control' if capability == 'retained_interaction' else capability
            return [node for node in nodes
                    if (node.scene_status or {}).get(key) is True
                    and (node.scene_status or {}).get('gateway_' + capability) is True]
        return nodes

    def available_placements(self):
        registry = self.inventory.parent.parent
        return [
            node for node in self.ready
            if self.has_valid_device_identity(node)
            and not pending_isaac(registry, node.host, node.port).is_file()
            and not (node.sessions.parent / ".drain-new-sessions").exists()
            and (not self.snapshots.get(node.host)
                 or self.device(node)[1] not in self.snapshots[node.host][0].unavailable)
        ]

    @property
    def ready(self):
        return [node for node in self.nodes
                if node.status is not None and node.status.status == 'ready'
                and node.renderer_ready]

    async def refresh(self):
        try:
            self.reload_inventory()
        except (OSError, ValueError, TypeError, KeyError) as error:
            if str(error) != self.inventory_error:
                LOG.warning("Keeping the active Isaac inventory: %s", error)
                self.inventory_error = str(error)
        else:
            self.inventory_error = None
        async def probe(node):
            admitted = node.recently_admitted
            node.scene_status = None
            node.drain_status = None
            try:
                call = node.stub.Health(pb.HealthRequest(), timeout=4)
                node.status = await call
                metadata = await call.initial_metadata()
                header = metadata.get("x-benchforge-scene-health")
                try:
                    drain = json.loads(metadata.get("x-benchforge-isaac-drain", "null"))
                    node.drain_status = drain if isinstance(drain, dict) else None
                except ValueError:
                    pass
                if header is not None:
                    try:
                        reported = json.loads(header)
                        node.scene_status = reported if isinstance(reported, dict) else {}
                    except ValueError:
                        node.scene_status = {}
            except grpc.aio.AioRpcError:
                node.status = None
            if node.scene_port is not None:
                try:
                    direct = await asyncio.to_thread(scene_health, node.scene_port)
                    node.scene_status = {**(node.scene_status or {}), **direct}
                except (OSError, ValueError):
                    pass  # Retain the gateway report when the supplemental local probe fails.
            node.recently_admitted = max(0, node.recently_admitted - admitted)

        registry = self.inventory.parent.parent
        snapshots, other_demand, *_ = await asyncio.gather(
            asyncio.to_thread(fleet_snapshots, self.resources, registry),
            asyncio.to_thread(shared_device_load, registry, MODEL_PORTS),
            *(probe(node) for node in self.nodes)
        )
        self.snapshots = snapshots
        self.other_demand = other_demand
        now = asyncio.get_running_loop().time()
        for node in self.nodes:
            node.asset_reservations = {k: v for k, v in node.asset_reservations.items()
                                       if now - v < 1800}
        status = health_pb2.HealthCheckResponse.SERVING if self.ready else health_pb2.HealthCheckResponse.NOT_SERVING
        for service in ('', SERVICE):
            self.health_service.set(service, status)

    async def monitor(self):
        while True:
            await asyncio.sleep(3)
            await self.refresh()

    def device_load(self, *, upload=False):
        totals = dict(self.other_demand)
        for node in self.nodes:
            device = self.device(node)
            demand = node.score + (len(node.asset_reservations) if upload else 0)
            totals[device] = totals.get(device, 0) + demand
        return totals

    async def select(self, context, *, upload=False, hybrid=False, placement=None):
        placement = 'hybrid' if hybrid else placement
        nodes = self.placements(placement)
        if not nodes:
            message = f'No ready scene worker for {placement}' if placement else 'No ready Tianshu simulator worker'
            await context.abort(grpc.StatusCode.UNAVAILABLE, message)
        totals = self.device_load(upload=upload)

        def score(node):
            device = self.device(node)
            sample = self.measurements(node)
            memory, utilization = sample if sample is not None else (0, 0)
            local = node.score + (len(node.asset_reservations) if upload else 0)
            return (totals[device], local, sample is None, utilization, memory)

        minimum = min(map(score, nodes))
        eligible = [node for node in nodes if score(node) == minimum]
        if upload:
            return min(eligible, key=lambda node: node.last_asset)
        return eligible[next(self.turn) % len(eligible)]

    def lookup(self, kind, identity):
        row = self.db.execute('SELECT node FROM routes WHERE kind=? AND identity=?', (kind, identity)).fetchone()
        return next((node for node in self.nodes if node.name == row[0]), None) if row else None

    def remember(self, kind, identity, node):
        if identity:
            self.db.execute('INSERT OR IGNORE INTO routes VALUES(?,?,?)', (kind, identity, node.name))

    def claim(self, kind, identity, node):
        self.remember(kind, identity, node)
        return self.lookup(kind, identity) if identity else node

    async def route_job(self, identity, context):
        owner = self.lookup('job', identity)
        if owner:
            return owner

        async def exists(node):
            try:
                await node.stub.GetJob(pb.GetJobRequest(job_id=identity), timeout=2)
                return node, None
            except grpc.aio.AioRpcError as error:
                return None, error.code()

        results = await asyncio.gather(*(exists(node) for node in self.nodes))
        for node, _ in results:
            if node:
                self.remember('job', identity, node)
                return node
        codes = [code for _, code in results]
        if all(code == grpc.StatusCode.INVALID_ARGUMENT for code in codes):
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Invalid Isaac job ID')
        if any(code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) for code in codes):
            await context.abort(grpc.StatusCode.UNAVAILABLE, 'Could not look up the Isaac job on all workers')
        await context.abort(grpc.StatusCode.NOT_FOUND, 'Unknown Isaac job')

    @staticmethod
    def submission_scope(request):
        workload = request.WhichOneof('workload')
        if workload == 'native_task':
            task = request.native_task
            arguments = task.extension.arguments if task.HasField('extension') else {}
            return request.request_id or task.request_id, arguments
        if workload == 'native_feature':
            feature = request.native_feature
            return request.request_id or feature.request_id, feature.arguments
        return request.request_id, {}

    def remember_session(self, job, node):
        # The physical GPU may change while the logical gateway still owns
        # the retained stage. Bind before returning the import receipt.
        if not job.HasField('native_job') or job.state.lower() != 'succeeded':
            return
        result = job.native_job.result
        if 'session_id' in result:
            session = result['session_id']
            if isinstance(session, str) and re.fullmatch(r'[a-f0-9]{32}', session):
                self.remember('session', session, node)

    def route_session(self, arguments):
        session = arguments['session_id'] if 'session_id' in arguments else ''
        if isinstance(session, str) and re.fullmatch(r'[a-f0-9]{32}', session):
            owner = self.lookup('session', session)
            if owner is not None:
                return owner
            # Legacy sessions have no durable route. Only use unambiguous storage.
            matches = [node for node in self.nodes if (node.sessions / session / 'session.json').is_file()]
            if len(matches) == 1:
                return matches[0]
        return None

    async def relay(self, node, method, request, context):
        await context.send_initial_metadata((('x-benchforge-worker', f'{node.name}/gpu-{node.gpu}'),))
        try:
            return await getattr(node.stub, method)(request, timeout=context.time_remaining())
        except grpc.aio.AioRpcError as error:
            await context.abort(error.code(), error.details())

    async def relay_stream(self, method, request, context):
        node = await self.route_job(request.job_id, context)
        await context.send_initial_metadata((('x-benchforge-worker', f'{node.name}/gpu-{node.gpu}'),))
        call = getattr(node.stub, method)(request, timeout=context.time_remaining())
        try:
            async for item in call:
                if method == 'WatchJob':
                    self.remember_session(item, node)
                yield item
        except grpc.aio.AioRpcError as error:
            await context.abort(error.code(), error.details())
        finally:
            if not call.done():
                call.cancel()

    async def Health(self, request, context):
        observed = sum(len(history[0].cards) + len(history[0].unavailable)
                       for history in self.snapshots.values() if history)
        retained_imu = {node.name for node in self.placements('retained_imu')}
        runtime = {
            'revision': 'isaac-fleet-native-evidence-v3',
            'workers': [{
                'host': node.host, 'port': node.port,
                'gateway_revision': (node.scene_status or {}).get('gateway_revision'),
                'revision': (node.scene_status or {}).get('worker_revision'),
                'ready': node in self.ready,
                'usd_layers': (node.scene_status or {}).get('usd_layers'),
                'bvh_reuse': (node.scene_status or {}).get('bvh_reuse'),
                'capture_array_zstd': (node.scene_status or {}).get('capture_array_zstd'),
                'retained_joint_control': (node.scene_status or {}).get('retained_joint_control'),
                'sensor_history': (node.scene_status or {}).get('sensor_history'),
                'retained_control': (node.scene_status or {}).get('retained_control'),
                'retained_multi_room': (node.scene_status or {}).get('retained_multi_room'),
                'retained_gripper_joint': (node.scene_status or {}).get('retained_gripper_joint'),
                'retained_imu': node.name in retained_imu,
            } for node in self.nodes],
        }
        payload = json.dumps(runtime, separators=(',', ':')).encode()
        field = "x-benchforge-fleet-runtime-bin"
        if len(payload) > 6000:
            field = "x-benchforge-fleet-runtime-gzip-bin"
            payload = gzip.compress(payload, mtime=0)
        await context.send_initial_metadata((("x-benchforge-fleet-routing", "physical-corex"),
                                             ("x-benchforge-fleet-devices", str(observed)),
                                             (field, payload)))
        nodes = self.ready
        if not nodes:
            return pb.HealthResponse(status='failed', error='No ready Tianshu simulator worker')
        result = pb.HealthResponse()
        result.CopyFrom(nodes[0].status)
        result.queue_depth = sum(node.status.queue_depth for node in nodes)
        result.queue_capacity = sum(node.status.queue_capacity for node in nodes)
        result.completed = sum(node.status.completed for node in nodes)
        result.failed = sum(node.status.failed for node in nodes)
        result.active_job = next((node.status.active_job for node in nodes if node.status.active_job), '')
        result.gpu_uuid = '' if len(nodes) > 1 else result.gpu_uuid
        result.artifacts_root = '' if len(nodes) > 1 else result.artifacts_root
        if 'hybrid_render_ready' in result.capabilities:
            result.capabilities.remove('hybrid_render_ready')
        if self.hybrid_placements():
            result.capabilities.append('hybrid_render_ready')
        for capability in ('retained_interaction', 'retained_control', 'retained_multi_room', 'retained_gripper_joint', 'sensor_history', 'retained_imu'):
            if capability in result.capabilities:
                result.capabilities.remove(capability)
            if self.placements(capability):
                result.capabilities.append(capability)
        return result

    def hybrid_placements(self):
        return self.placements('hybrid')

    async def contract_node(self, context):
        """Use inventory priority for discovery so task load cannot change the API contract."""
        nodes = self.ready
        if not nodes:
            await context.abort(grpc.StatusCode.UNAVAILABLE, 'No ready Tianshu simulator worker')
        return nodes[0]

    async def discovery(self, method, request, context):
        kinds = ('retained_imu', 'retained_gripper_joint', 'retained_multi_room', 'retained_control',
                 'retained_interaction', 'sensor_history', 'hybrid')
        selected = []
        for kind in kinds:
            eligible = self.placements(kind)
            if eligible and not any(node in eligible for node in selected):
                selected.append(eligible[0])
        if not selected:
            selected.append(await self.contract_node(context))
        node = selected[0]
        result = await self.relay(node, method, request, context)
        for supplier in selected[1:]:
            try:
                other = await getattr(supplier.stub, method)(request, timeout=4)
            except grpc.aio.AioRpcError:
                continue
            if method == 'GetCapabilities':
                pairs = [(result, other, 'capabilities', 'name')]
            else:
                domains = {domain.id: domain for domain in result.domains}
                pairs = []
                for domain in other.domains:
                    if domain.id not in domains:
                        result.domains.add().CopyFrom(domain)
                    else:
                        pairs.append((domains[domain.id], domain, 'features', 'id'))
            for target, source, field, identifier in pairs:
                collection = getattr(target, field)
                indexed = {getattr(row, identifier): row for row in collection}
                for row in getattr(source, field):
                    identity = getattr(row, identifier)
                    if identity not in indexed:
                        collection.add().CopyFrom(row)
                    elif identity in ('extension.physics.step', 'sessions.physics.step',
                                      'extension.world.observe', 'sessions.world.observe') and supplier in self.placements('sensor_history'):
                        indexed[identity].CopyFrom(row)
        return node, result

    async def GetCapabilities(self, request, context):
        hybrid = self.hybrid_placements()
        node, result = await self.discovery('GetCapabilities', request, context)
        for capability in result.capabilities:
            if capability.name != 'extension.scene.capture':
                continue
            capability.details['hybrid_render_ready'] = bool(hybrid)
            if hybrid:
                schema = MessageToDict(capability.details)['parameter_schema']
                capability.details['parameter_schema'] = with_tianshu_capture_modes(
                    schema, frozen_views=bool((node.scene_status or {}).get('frozen_authored_views')))
        return result

    async def GetApiCatalog(self, request, context):
        hybrid = self.hybrid_placements()
        node, result = await self.discovery('GetApiCatalog', request, context)
        if hybrid:
            for domain in result.domains:
                for feature in domain.features:
                    if feature.id == 'sessions.scene.capture':
                        schema = with_tianshu_capture_modes(MessageToDict(feature.request_schema),
                            frozen_views=bool((node.scene_status or {}).get('frozen_authored_views')))
                        feature.request_schema.Clear()
                        feature.request_schema.update(schema)
        return result

    async def ListAssets(self, request, context):
        return await self.relay(await self.contract_node(context), 'ListAssets', request, context)

    async def UploadAsset(self, requests, context):
        first = await anext(requests, None)
        if first is None or not first.relative_path:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Expected a relative path on the first upload chunk')
        if not first.asset_id:
            first.asset_id = uuid4().hex
        node = self.lookup('asset', first.asset_id)
        if not node:
            node = self.claim('asset', first.asset_id, await self.select(context, upload=True))
            node.last_asset = next(self.turn) + 1
            node.asset_reservations[first.asset_id] = asyncio.get_running_loop().time()
        async def chunks():
            yield first
            async for chunk in requests:
                yield chunk
        node.inflight_mutations += 1
        try:
            return await self.relay(node, 'UploadAsset', chunks(), context)
        finally:
            node.inflight_mutations -= 1

    async def SubmitJob(self, request, context):
        identity, arguments = self.submission_scope(request)
        owner = self.lookup('submission', identity) if identity else None
        if not owner:
            owner = self.route_session(arguments)
            if 'session_id' in arguments and not owner:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION,
                                    'Cannot resolve retained scene owner. Read the original import receipt again.')
            placement = dict(context.invocation_metadata()).get('x-benchforge-scene-placement') if context else None
            if placement is not None:
                creates_scene = (request.WhichOneof('workload') == 'native_task'
                                 and request.native_task.HasField('extension')
                                 and request.native_task.extension.operation == 'asset.import'
                                 and 'session_id' not in arguments)
                if placement not in {'hybrid', 'retained_interaction', 'retained_control', 'retained_multi_room', 'retained_gripper_joint', 'sensor_history', 'retained_imu'} or not creates_scene:
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Capability placement requires a new scene import')
            if 'render_mode' in arguments and arguments['render_mode'] == 'hybrid':
                # Already accepted work continues through its saved route and queue.
                if not any(node.hybrid_ready for node in self.ready):
                    await context.abort(grpc.StatusCode.UNAVAILABLE, 'No ready hybrid scene renderer')
                if owner is None or (owner.scene_status or {}).get('hybrid_queue_ready') is not True:
                    await context.abort(grpc.StatusCode.UNAVAILABLE, 'Retained session owner awaits hybrid queue support')
            # Asset handles resolve on every gateway. Pin the new scene to an
            # eligible owner before creating any retained state.
            if not owner:
                owner = await self.select(context, placement=placement)
            owner = self.claim('submission', identity, owner)
            owner.recently_admitted += 1
        registry = self.inventory.parent.parent
        if pending_isaac(registry, owner.host, owner.port).is_file():
            try:
                requested_isaac(registry, owner.host, owner.port).touch()
            except OSError:
                LOG.exception("Could not request compute for session on %s", owner.name)
            await context.abort(grpc.StatusCode.UNAVAILABLE, 'The owning Isaac worker is draining')
        owner.inflight_mutations += 1
        try:
            response = await self.relay(owner, 'SubmitJob', request, context)
            self.remember('job', response.id, owner)
            return response
        finally:
            owner.inflight_mutations -= 1

    async def GetJob(self, request, context):
        node = await self.route_job(request.job_id, context)
        job = await self.relay(node, 'GetJob', request, context)
        self.remember_session(job, node)
        return job

    async def CancelJob(self, request, context):
        return await self.relay(await self.route_job(request.job_id, context), 'CancelJob', request, context)

    async def AckJob(self, request, context):
        return await self.relay(await self.route_job(request.job_id, context), 'AckJob', request, context)

    async def WatchJob(self, request, context):
        async for item in self.relay_stream('WatchJob', request, context):
            yield item

    async def DownloadArtifact(self, request, context):
        async for item in self.relay_stream('DownloadArtifact', request, context):
            yield item


async def main(options):
    checker = health.HealthServicer()
    resources = options.resources
    if resources is None:
        telemetry = options.state.parent / "benchforge-cluster"
        if telemetry.is_dir():
            resources = telemetry
    router = Router(options.inventory, checker, options.state, resources, dry_run=options.plan)
    if options.plan:
        try:
            await router.refresh()
            available = {node.name for node in router.placements()}
            assigned = {router.device(node) for node in router.nodes}
            print(json.dumps({
                "physical_devices": len(HOSTS) * CARD_COUNT,
                "observed_devices": sum(len(history[0].cards) + len(history[0].unavailable)
                                        for history in router.snapshots.values() if history),
                "fresh_hosts": [host for host, history in router.snapshots.items() if history],
                "idle_candidates": idle_cards(router.snapshots, assigned),
                "unavailable_devices": [(host, gpu) for host, history in router.snapshots.items() if history
                                        for gpu in sorted(history[0].unavailable)],
                "workers": [{
                    "name": node.name, "device": router.device(node), "port": node.port,
                    "accepting_placement": node.name in available,
                    "physical_ready": node in router.ready and router.has_valid_device_identity(node) and (
                        type((node.scene_status or {}).get("physical_gpu")) is int
                        or node.status.gpu_uuid in router.device_uuids.get(node.host, {})),
                    "demand": node.score if node.status is not None or node.scene_status is not None else None,
                    "queued": node.queued,
                    "drain_status": node.drain_status,
                    "requested": recent_isaac_request(router.inventory.parent.parent, node.host, node.port),
                    "renderer_idle": (isinstance(node.scene_status, dict)
                                      and type(node.scene_status.get("queue_depth")) is int
                                      and node.scene_status["queue_depth"] == 0
                                      and not node.scene_status.get("active_job")
                                      and not node.scene_status.get("active_jobs")),
                    "registered_device": [node.host, node.gpu],
                } for node in router.nodes],
            }, indent=2))
        finally:
            await asyncio.gather(*(node.channel.close() for node in router.nodes))
            router.db.close()
        return
    server = grpc.aio.server(maximum_concurrent_rpcs=512)
    rpc.add_SimulationServiceServicer_to_server(router, server)
    health_pb2_grpc.add_HealthServicer_to_server(checker, server)
    reflection.enable_server_reflection((SERVICE, health.SERVICE_NAME, reflection.SERVICE_NAME), server)
    if not server.add_insecure_port(options.listen):
        raise RuntimeError(f'Could not bind {options.listen}')
    await router.refresh()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)
    monitor = asyncio.create_task(router.monitor())
    await server.start()
    LOG.info('Listening on %s (%s ready workers)', options.listen, len(router.ready))
    try:
        await stopping.wait()
    finally:
        monitor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await monitor
        await server.stop(5)
        await asyncio.gather(*(node.channel.close() for node in router.nodes))
        router.db.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--listen", default="127.0.0.1:19305")
    parser.add_argument("--resources", type=Path, help="Directory containing the two CoreX resource telemetry streams")
    parser.add_argument("--plan", action="store_true", help="Read current hardware and gateway health without serving RPCs")
    asyncio.run(main(parser.parse_args()))
