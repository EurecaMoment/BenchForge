"""Report the versions and capabilities returned by running BenchForge services."""

import argparse
import gzip
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import grpc

from capabilities.isaac_sim.grpc.simulation_pb2 import HealthRequest
from capabilities.isaac_sim.grpc.unified_transport import SimulationClient
from service_access.configuration import ISAAC_PROVIDER, MODEL_PROVIDERS, isaac_unified_settings


def read_json(opener, url, token=None):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    with opener.open(Request(url, headers=headers), timeout=4) as response:
        return json.load(response)


def dsh_runtime(admin_url):
    if not admin_url:
        return {'status': 'unconfigured'}
    url = urlsplit(admin_url)
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    with opener.open(admin_url, timeout=4):
        pass
    return read_json(opener, f'{url.scheme}://{url.netloc}/api/benchforge/workbench?view=runtime')


def isaac_runtime(config):
    client = SimulationClient(config)
    try:
        value, call = client.stub.Health.with_call(HealthRequest(), timeout=4, metadata=client.metadata)
        metadata = dict(call.initial_metadata())
        actual = metadata.get('x-benchforge-fleet-runtime-bin')
        if zipped := metadata.get('x-benchforge-fleet-runtime-gzip-bin'):
            actual = gzip.decompress(zipped)
        return {'status': value.status, 'isaac_version': value.isaac_sim,
                'capabilities': list(value.capabilities),
                'deployment': json.loads(actual) if actual else None}
    finally:
        client.close()


def model_runtime(opener, settings):
    base = urlsplit(settings['url'])
    value = read_json(opener, f'{base.scheme}://{base.netloc}/pool', os.environ[settings['token_env']])
    # Older model gateways return just the list of workers.
    if isinstance(value, list):
        return {'revision': None, 'workers': value}
    return value


def report(config_path, admin_url=None, extra_isaac_ports=()):
    config = json.loads(config_path.read_bytes())
    models = json.loads((config_path.parent / config['models_config']).read_bytes())
    opener = build_opener(ProxyHandler({}))
    probes = {
        'backend': lambda: read_json(opener, config['service_url'].rstrip('/') + '/runtime',
                                     config['operator_token']),
        'dsh': lambda: dsh_runtime(admin_url),
        'isaac': lambda: isaac_runtime(config),
    }
    for port in extra_isaac_ports:
        settings = isaac_unified_settings(config['providers'][ISAAC_PROVIDER])
        alternate = {'providers': {ISAAC_PROVIDER: {**settings, 'grpc': {**settings['grpc'], 'port': port}}}}
        probes[f'isaac:{port}'] = lambda alternate=alternate: isaac_runtime(alternate)
    for key, name in MODEL_PROVIDERS.items():
        if settings := models['providers'].get(name):
            probes[key] = lambda settings=settings: model_runtime(opener, settings)

    def check(probe):
        try:
            return probe()
        except (OSError, ValueError, KeyError, grpc.RpcError) as error:
            return {'status': 'unavailable', 'error': type(error).__name__}

    with ThreadPoolExecutor(max_workers=len(probes)) as pool:
        return dict(zip(probes, pool.map(check, probes.values())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    parser.add_argument('--isaac-port', type=int, action='append', default=[])
    args = parser.parse_args()
    print(json.dumps(report(args.config.resolve(), os.environ.get('DSH_ADMIN_URL'), args.isaac_port),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
