"""Sample each configured Isaac worker through its authenticated gRPC capabilities and queue report."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit

import grpc
import time
from grpc_health.v1 import health_pb2, health_pb2_grpc

from capabilities.isaac_sim.grpc import native_pb2, simulation_pb2
from capabilities.isaac_sim.grpc.unified_transport import SimulationClient
from service_access.configuration import ISAAC_PROVIDER, isaac_unified_settings


def capture_worker_status(endpoint, report):
    # Each scene worker executes one retained operation. Additional admitted RPC
    # jobs can already be waiting there after they leave the gateway's queue.
    scene_ready = any(item.name == 'extension.scene.capture' and item.availability == native_pb2.AVAILABLE
                      for item in report.capabilities)
    return {'endpoint': endpoint, 'ready': scene_ready, 'busy': report.running_jobs > 0,
            'queued': report.queued_jobs, 'running': report.running_jobs}


def probe_capture_worker(client, previous, now):
    try:
        report = client.call('GetCapabilities', timeout=2)
        health = client.call('Health', simulation_pb2.HealthRequest(), timeout=1)
    except grpc.RpcError as error:
        # This standard RPC runs on the gateway independently of the native
        # scene executor. A responding gateway alone cannot admit a new render.
        try:
            reply = health_pb2_grpc.HealthStub(client.channel).Check(
                health_pb2.HealthCheckRequest(service='isaacsim_rpc.v1.SimulationService'),
                metadata=client.metadata, timeout=1)
            gateway = 'serving' if reply.status == health_pb2.HealthCheckResponse.SERVING else 'not_serving'
        except grpc.RpcError as heartbeat_error:
            gateway = heartbeat_error.code().name
        status = {'endpoint': client.endpoint, 'ready': False, 'gateway': gateway,
                  'scene_status': 'unknown', 'error': error.code().name}
        if previous is not None:
            status['last_scene_report_age_seconds'] = round(max(0, now - previous['at']), 1)
            status['last_running_jobs'] = previous['running']
        return status
    status = capture_worker_status(client.endpoint, report)
    status['ready'] = status['ready'] and health.status == 'ready'
    status.update(gateway='serving', engine_status=health.status or 'unknown',
                  scene_status='ready' if status['ready'] else 'unavailable')
    return status


@contextmanager
def capture_worker_health(settings, endpoints):
    connection = isaac_unified_settings(settings)['grpc']
    with ExitStack() as stack:
        clients = []
        for endpoint in endpoints:
            address = urlsplit('//' + endpoint)
            options = {**connection, 'host': address.hostname, 'port': address.port}
            client = SimulationClient({'providers': {ISAAC_PROVIDER: {'grpc': options}}})
            stack.callback(client.close)
            clients.append(client)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=len(clients), thread_name_prefix='isaac-health'))

        last_report = {}

        def sample(client):
            now = time.monotonic()
            status = probe_capture_worker(client, last_report.get(client.endpoint), now)
            if status['scene_status'] != 'unknown':
                last_report[client.endpoint] = {'at': now, 'running': status['running']}
            return status

        yield lambda: list(pool.map(sample, clients))
