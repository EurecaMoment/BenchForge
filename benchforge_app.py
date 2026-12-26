#!/usr/bin/env python3
"""Install and run the bundled BenchForge service with native Isaac Sim gRPC."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / 'src'
# The launcher can resolve configuration before installing the service environment.
sys.path.insert(0, str(SOURCE))
sys.path.insert(0, str(ROOT))
import deployment_config as settings
from service_access.runtime_config import load_service_config
from service_access.scene_service import post_service_json

CONFIG = ROOT / 'config'
STATE = ROOT / '.benchforge/backend'
GENERATED = CONFIG / 'generated'
SERVER = GENERATED / settings.SERVER_CONFIG
PYTHON_PATH = Path('venv/Scripts/python.exe' if os.name == 'nt' else 'venv/bin/python')


write = settings.write


# Merge the DSH and process environments with consistent database settings for both roles.
def build_environment(*, database=True, projections=None):
    environment = settings.read_env(CONFIG / 'dsh.env', shell=True)
    projected = (settings.read_env((projections or settings.configuration_snapshot(GENERATED, SERVER))['database'])
                 if database else {})
    environment = {**environment, **projected, **os.environ}
    # Both services use the same checkout-local runner when the operator installs one.
    local_bin = ROOT / '.venv' / 'bin'
    if (local_bin / 'bwrap').is_file() and not shutil.which('bwrap', path=environment.get('PATH')):
        environment['PATH'] = str(local_bin) + os.pathsep + environment.get('PATH', os.defpath)
    if projected.get(settings.MANAGED_MARKER) == 'true':
        # Compose and both server-side readers must address the same managed DB.
        for key in (*settings.DATABASE_SETTINGS, settings.MANAGED_URL, settings.READER_URL):
            if key in projected:
                environment[key] = projected[key]
    if settings.READER_URL in projected:
        environment[settings.READER_URL] = projected[settings.READER_URL]
    return environment


# Locate this installation's private backend Python interpreter.
def backend_python():
    return STATE / PYTHON_PATH


# Load the effective local deployment settings.
def _configuration():
    return settings.read_configuration(CONFIG)[0]


# Validate the web port, giving the environment override priority.
def configured_web_port():
    value = os.environ.get('BENCHFORGE_WEB_PORT')
    return settings.port(value if value is not None else _configuration()['web']['port'],
                         'web.port')

# Expand the default workspace path if configured.
def configured_default_workspace():
    value, _, environment = settings.read_configuration(CONFIG)
    workspace = value['web']['default_workspace']
    if workspace is None:
        return None
    return (CONFIG / Path(settings.expand_environment(workspace, environment)).expanduser()).resolve()


# Check whether this installation manages PostgreSQL.
def database_is_managed():
    return settings.database_is_managed(_configuration()['database'])


# Synchronize the service, client and database configuration files.
def sync_configuration(*, overrides=None):
    return settings.sync_configuration(CONFIG, GENERATED, SERVER, STATE, overrides=overrides)


# Regenerate missing or outdated configuration files.
def _ensure_runtime_configuration():
    config = settings.read_object(CONFIG / 'benchforge.local.json', optional=True)
    current = settings.configuration_is_current(GENERATED, SERVER)
    if current and settings.committed_generation(GENERATED) is None:
        current = False
    if not current and settings.repair_configuration_projections(GENERATED):
        current = settings.configuration_is_current(GENERATED, SERVER)
    projections = settings.configuration_snapshot(GENERATED, SERVER) if current else None
    if (config.get('config_version') != settings.CONFIG_VERSION or not current
            or not settings.read_object(projections['server'], optional=True).get('reader_database_url_env')):
        sync_configuration()
        projections = settings.configuration_snapshot(GENERATED, SERVER)
    return projections


# Apply only explicit port and project overrides during initialization.
def _init_configs(port=None, db_port=None, project=None, *, web_port=None):
    requested = {
        'web': {'port': web_port},
        'server': {'port': port},
        'database': {'port': db_port, 'project': project},
    }
    overrides = {section: {key: value for key, value in fields.items() if value is not None}
                 for section, fields in requested.items()}
    sync_configuration(overrides=overrides)


# Look up runtime settings for the launcher by command-line key.
def _setting(name):
    readers = {
        'web.port': configured_web_port,
        'server.port': lambda: _configuration()['server']['port'],
        'database.managed': lambda: 'true' if database_is_managed() else 'false',
        'database.project': lambda: _configuration()['database']['project'],
        'database.previous_project': lambda: settings.previous_database_project(
            settings.read_env(GENERATED / 'database.env')
        ),
        'backend.python': backend_python,
    }
    return readers[name]()


# Start or stop the recorded database project using literal environment values.
def _database_command(project, stop):
    env_file = GENERATED / 'database.env'
    if not stop:
        projections = _ensure_runtime_configuration()
        env_file = projections['database']
    projected = settings.read_env(env_file)
    managed = projected and projected.get(settings.MANAGED_MARKER) != 'false'
    if not managed and not (stop and project):
        return
    name = settings.compose_name(project or settings.previous_database_project(projected) or 'benchforge')
    environment = build_environment(database=False)
    environment.update(projected)
    # Pass the literal projected values as process environment so Compose
    # preserves characters in passwords and skips unrelated dotenv files.
    environment['COMPOSE_DISABLE_ENV_FILE'] = '1'
    if stop:
        # Compose expands its required service environment even for down. The
        # running containers and volumes do not use this interpolation value.
        environment.setdefault('POSTGRES_PASSWORD', 'unused-for-container-stop')
    command = ['docker', 'compose', '-p', name, '-f', str(ROOT / 'config/compose.yml')]
    command += ['down'] if stop else ['up', '-d', '--wait']
    subprocess.run(command, env=environment, check=True)


# Restore the original environment after resolving the backend configuration.
def _read_runtime_server():
    projections = _ensure_runtime_configuration()
    # Reuse the backend's env/token/policy resolution without changing the
    # launcher's process environment or passing stale legacy values.
    env = build_environment(projections=projections)
    original = os.environ.copy()
    try:
        os.environ.update(env)
        return load_service_config(projections['server'], required_tokens=('operator',))
    finally:
        os.environ.clear()
        os.environ.update(original)


# Send an authenticated JSON request to the local service.
def api(config, operation, value):
    return post_service_json(
        f'http://127.0.0.1:{config["port"]}', '/' + operation, value,
        token=config['operator_token'], timeout=60, use_proxy=True,
    )


# Manage setup, configuration, database and application commands using the generated settings.
def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('setup', help='Install bundled server dependencies in a private Python venv')
    init = sub.add_parser('init', help='Create private config and credentials once')
    init.add_argument('--port', type=int)
    init.add_argument('--web-port', type=int)
    init.add_argument('--db-port', type=int)
    init.add_argument('--project', help='Unique database project name for this installation')
    db = sub.add_parser('db', help='Start or stop the managed PostgreSQL container')
    db.add_argument('--project', help='Use a specific Compose project')
    db.add_argument('--stop', action='store_true')
    sub.add_parser('serve')
    sub.add_parser('status')
    sub.add_parser('sync', help='Generate runtime files from config/benchforge.local.json')
    setting = sub.add_parser('setting', help='Print one non-secret launch setting')
    setting.add_argument('name', choices=('web.port', 'server.port', 'database.managed', 'database.project',
                                          'database.previous_project', 'backend.python'))
    dsh = sub.add_parser('dsh-setup')
    dsh.add_argument('--dsh-root', type=Path)
    start = sub.add_parser('dsh-start')
    start.add_argument('--port', type=int)
    start.add_argument('--no-open', action='store_true')
    capture = sub.add_parser('capture')
    capture.add_argument('--program', type=Path, required=True)
    capture.add_argument('--request-key', required=True, help='Reuse this key to resume the same request')
    capture.add_argument('--wait', type=int, default=0, help='Seconds to wait for real capture completion')
    args = p.parse_args()
    if args.command == 'setup':
        if not (3, 11) <= sys.version_info < (3, 14):
            p.error('BenchForge requires Python 3.11 or 3.12/3.13')
        python = backend_python()
        if not python.exists():
            venv.EnvBuilder(with_pip=True).create(STATE / 'venv')
        subprocess.run([str(python), '-m', 'pip', 'install', '-e', str(ROOT) + '[production]'], check=True)
    elif args.command == 'init':
        _init_configs(args.port, args.db_port, args.project, web_port=args.web_port)
        print(f"Configuration: {CONFIG / 'benchforge.local.json'}")
    elif args.command == 'db':
        _database_command(args.project, args.stop)
    elif args.command == 'serve':
        projections = _ensure_runtime_configuration()
        environment = build_environment(projections=projections)
        paths = [str(SOURCE)]
        if environment.get('PYTHONPATH'):
            paths.append(environment['PYTHONPATH'])
        environment['PYTHONPATH'] = os.pathsep.join(paths)
        subprocess.run([str(backend_python()), '-m', 'database', 'provision-reader', '--config', str(projections['server'])],
                       env=environment, check=True)
        subprocess.run([str(backend_python()), '-m', 'server.http_api', '--config', str(projections['server'])],
                       env=environment, check=True)
    elif args.command.startswith('dsh-'):
        command = [sys.executable, str(ROOT / 'benchforge.py'), args.command.removeprefix('dsh-')]
        if args.command == 'dsh-setup':
            sync_configuration()
            command += ['--benchforge-config', str(settings.configuration_snapshot(GENERATED, SERVER)['client'])]
            if args.dsh_root:
                command += ['--dsh-root', str(args.dsh_root)]
        else:
            if args.port is not None:
                command += ['--port', str(args.port)]
            if args.no_open:
                command.append('--no-open')
        subprocess.run(command, check=True)
    elif args.command == 'sync':
        sync_configuration()
    elif args.command == 'setting':
        print(_setting(args.name))
    elif args.command == 'status':
        result = api(_read_runtime_server(), 'catalog', {})
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'capture':
        config = _read_runtime_server()
        task_root = config.get('task_root') or Path(config['artifacts']) / 'operator_workspaces'
        folder = Path(task_root) / 'cli'
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / args.program.name
        shutil.copyfile(args.program, dest)
        result = api(config, 'capture', {'request_key': args.request_key, 'scene_program_path': str(dest)})
        print(json.dumps(result), flush=True)
        until = time.monotonic() + args.wait
        while time.monotonic() < until:
            status = api(config, 'observe', {'run_id': result['run_id']})
            if status['state'] in ('SUCCEEDED', 'FAILED_FINAL', 'CANCELED'):
                print(json.dumps(status, ensure_ascii=False, indent=2))
                if status['state'] != 'SUCCEEDED':
                    raise SystemExit(1)
                return
            time.sleep(5)
        if args.wait:
            print('Capture remains in progress. Reuse the request key; retain this run ID.')
            raise SystemExit(2)


if __name__ == '__main__':
    main()
