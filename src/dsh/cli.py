"""Read real BenchForge status through its authenticated POST API."""
from __future__ import annotations
import argparse
from http.client import HTTPException
from urllib.error import HTTPError
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Obtain service configuration paths from explicit parameters or environment, loading validated client settings.
def load_config(path=None):
    path = path or os.environ.get('BENCHFORGE_CONFIG')
    if not path:
        raise ValueError('Set BENCHFORGE_CONFIG or pass --config PATH')
    from service_access.scene_service import load_service_client_config
    return load_service_client_config(path)

# Read specified run observations with operator credentials; query the service catalog if no runtime is specified.
def status(config, run_id=None):
    token_name = config.get('operator_token_env', 'BENCHFORGE_OPERATOR_TOKEN')
    token = config.get('operator_token') or os.environ.get(token_name)
    if not token:
        raise ValueError(f'Configure operator_token or set {token_name}')
    from service_access.scene_service import query_service_json

    route, payload = ('/observe', {'run_id': run_id}) if run_id else ('/catalog', {})
    return query_service_json(config['service_url'], route, payload, token=token, timeout=30, use_proxy=True)

# Parse DSH command-line status queries and output results as JSON with preserved Chinese text.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['status'])
    parser.add_argument('--config', type=Path)
    parser.add_argument('--run-id', help='Existing run ID, excluding .sceneN')
    args = parser.parse_args()
    try:
        result = status(load_config(args.config), args.run_id)
    except HTTPError as error:
        with error:
            if error.code in (401, 403):
                parser.exit(1, f'BenchForge status failed (HTTP {error.code}). Check the operator credential and access.\n')
            parser.exit(1, f'BenchForge status failed (HTTP {error.code}). Retry the status query later.\n')
    except (OSError, HTTPException, ValueError) as error:
        parser.exit(1, f'BenchForge status failed. {error}\n')
    print(json.dumps(result, ensure_ascii=False))

if __name__ == '__main__':
    main()
