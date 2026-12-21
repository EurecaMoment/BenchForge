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


# 合并 DSH、数据库投影与进程环境，并确保托管数据库及只读连接使用一致配置。
def build_environment(*, database=True):
    environment = settings.read_env(CONFIG / 'dsh.env', shell=True)
    projected = settings.read_env(GENERATED / 'database.env') if database else {}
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


# 返回本安装私有后端 Python 解释器的位置。
def backend_python():
    return STATE / PYTHON_PATH


# 读取并解析本地部署配置的当前有效值。
def _configuration():
    return settings.read_configuration(CONFIG)[0]


# 以环境覆盖优先取得并校验 Web 监听端口。
def configured_web_port():
    value = os.environ.get('BENCHFORGE_WEB_PORT')
    return settings.port(value if value is not None else _configuration()['web']['port'],
                         'web.port')

# 展开本地配置的默认工作区路径；未指定工作区时返回空值。
def configured_default_workspace():
    value, _, environment = settings.read_configuration(CONFIG)
    workspace = value['web']['default_workspace']
    if workspace is None:
        return None
    return (CONFIG / Path(settings.expand_environment(workspace, environment)).expanduser()).resolve()


# 根据当前数据库设置判断是否由本安装管理 PostgreSQL。
def database_is_managed():
    return settings.database_is_managed(_configuration()['database'])


# 把部署配置同步为服务、客户端和数据库使用的运行投影。
def sync_configuration(*, overrides=None):
    return settings.sync_configuration(CONFIG, GENERATED, SERVER, STATE, overrides=overrides)


# 检查配置版本及必要投影，缺失或过期时重新同步。
def _ensure_runtime_configuration():
    config = settings.read_object(CONFIG / 'benchforge.local.json', optional=True)
    projections = (SERVER, *(GENERATED / name for name in ('database.env', settings.CLIENT_CONFIG)))
    if (config.get('config_version') != settings.CONFIG_VERSION or not all(path.is_file() for path in projections)
            or not settings.read_object(SERVER, optional=True).get('reader_database_url_env')):
        sync_configuration()


# 只收集用户显式指定的端口和项目覆盖，再同步初始化配置。
def _init_configs(port=None, db_port=None, project=None, *, web_port=None):
    requested = {
        'web': {'port': web_port},
        'server': {'port': port},
        'database': {'port': db_port, 'project': project},
    }
    overrides = {section: {key: value for key, value in fields.items() if value is not None}
                 for section, fields in requested.items()}
    sync_configuration(overrides=overrides)


# 按命令行查询键读取当前运行设置，供启动脚本复用。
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


# 按已保存项目身份启动或停止托管数据库，保留投影环境值的字面语义。
def _database_command(project, stop):
    env_file = GENERATED / 'database.env'
    if not stop:
        _ensure_runtime_configuration()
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


# 临时合并启动环境来解析后端配置，完成后完整恢复原进程环境。
def _read_runtime_server():
    _ensure_runtime_configuration()
    # Reuse the backend's env/token/policy resolution without changing the
    # launcher's process environment or passing stale legacy values.
    env = build_environment()
    original = os.environ.copy()
    try:
        os.environ.update(env)
        return load_service_config(SERVER, required_tokens=('operator',))
    finally:
        os.environ.clear()
        os.environ.update(original)


# 向本机服务指定操作发送带操作者令牌的 JSON 请求。
def api(config, operation, value):
    return post_service_json(
        f'http://127.0.0.1:{config["port"]}', '/' + operation, value,
        token=config['operator_token'], timeout=60, use_proxy=True,
    )


# 管理私有环境安装、配置初始化、数据库、服务和客户端命令，统一使用部署投影。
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
        _ensure_runtime_configuration()
        environment = build_environment()
        paths = [str(SOURCE)]
        if environment.get('PYTHONPATH'):
            paths.append(environment['PYTHONPATH'])
        environment['PYTHONPATH'] = os.pathsep.join(paths)
        subprocess.run([str(backend_python()), '-m', 'database', 'provision-reader', '--config', str(SERVER)],
                       env=environment, check=True)
        subprocess.run([str(backend_python()), '-m', 'server.http_api', '--config', str(SERVER)],
                       env=environment, check=True)
    elif args.command.startswith('dsh-'):
        command = [sys.executable, str(ROOT / 'benchforge.py'), args.command.removeprefix('dsh-')]
        if args.command == 'dsh-setup':
            sync_configuration()
            command += ['--benchforge-config', str(GENERATED / settings.CLIENT_CONFIG)]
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
