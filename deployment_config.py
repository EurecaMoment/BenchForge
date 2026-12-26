"""Migrate and project the operator's BenchForge deployment configuration."""

from contextlib import contextmanager
from copy import deepcopy
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shlex
import tempfile
import base64
from uuid import uuid4
from urllib.parse import quote, urlsplit, urlunsplit

from service_access.configuration import validate_providers
from service_access.runtime_config import expand_environment, read_json
from service_access.configuration_generation import (
    GENERATIONS, MANIFEST, SCHEMA, committed_generation, resolve_projection,
)
from storage.file_versions import file_version


_LOG = logging.getLogger(__name__)


SECTIONS = ('web', 'server', 'database', 'client')
SERVER_PATHS = ('artifacts', 'harness', 'task_root', 'scene_policy_path', 'isaac_cpu_python')
CLIENT_PATHS = (*SERVER_PATHS, 'models_config', 'service_config')
CONFIG_VERSION = 5
DEPLOYMENT_DEFAULTS = {
    'web': {'port': 3081, 'default_workspace': None},
    'server': {
        'service_host': '127.0.0.1', 'port': 3841, 'execution_mode': 'production',
        'artifacts': '../.benchforge/backend/artifacts',
        'scene_policy_path': 'generated/scene-library/policy.json',
    },
    'database': {'project': 'benchforge', 'port': 55432, 'user': 'benchforge', 'name': 'benchforge'},
    'client': {},
}
SERVER_CONFIG = 'benchforge-server.local.json'
CLIENT_CONFIG = 'benchforge-client.local.json'
MANAGED_MARKER = 'BENCHFORGE_DATABASE_MANAGED'
MANAGED_URL = 'BENCHFORGE_DATABASE_URL'
READER_URL = 'BENCHFORGE_READER_DATABASE_URL'
DATABASE_SETTINGS = ('COMPOSE_PROJECT_NAME', 'POSTGRES_PORT', 'POSTGRES_USER', 'POSTGRES_DB', 'POSTGRES_PASSWORD')
DEFAULT_POLICY = {
    'enabled': True,
    'enforce_realism': True,
    'require_scene_brief': True,
    'excluded_tasks': [],
    'excluded_runs': [],
    'excluded_scene_groups': [],
    'excluded_paths': [],
}
API_NAMES = ('operator',)


# Read a JSON object. Return an empty object for a missing optional file and reject other JSON types.
def read_object(path, *, optional=False):
    if optional and not path.exists():
        return {}
    value = read_json(path)
    if not isinstance(value, dict):
        raise ValueError(f'{path.name} must contain a JSON object')
    return value


# Parse literal assignments with supported quoting without executing shell code.
def read_env(path, *, shell=False):
    """Read literal .env assignments without running a shell."""
    path = resolve_projection(path)
    values = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        name, separator, value = line.lstrip().removeprefix('export ').partition('=')
        name = name.strip()
        if not separator or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError(f'{path.name} contains an invalid environment assignment')
        if shell:
            # shlex preserves literal single-quoted values and supports double
            # quotes without evaluating commands or substituting environment.
            lexer = shlex.shlex(value, posix=True)
            lexer.whitespace_split = True
            try:
                words = list(lexer)
            except ValueError:
                raise ValueError(f'{path.name} has invalid quoting for {name}') from None
            value = ' '.join(words)
        values[name] = value
    return values


# Replace files atomically using a sibling temporary file and clean up on failure.
def _sync_directory(path):
    if os.name == 'posix':
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def write_text(path, value):
    """Replace local settings and secret-bearing projections atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


# Write UTF-8 JSON atomically, preserving Unicode and rejecting nonfinite numbers.
def write(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


# Serialize configuration updates across platforms to avoid generating conflicting credentials.
@contextmanager
def projection_lock(generated):
    """Keep two init/sync processes from selecting different credentials."""
    generated.mkdir(parents=True, exist_ok=True)
    with (generated / '.sync.lock').open('a+b', buffering=0) as marker:
        if os.name == 'nt':
            import msvcrt

            marker.seek(0)
            msvcrt.locking(marker.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                marker.seek(0)
                msvcrt.locking(marker.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(marker, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(marker, fcntl.LOCK_UN)


# Validate a numeric TCP port or its decimal representation.
def port(value, field):
    if isinstance(value, str) and re.fullmatch(r'[0-9]+', value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(f'{field} must be an integer between 1 and 65535')
    return value


# Check the Docker Compose project name before passing it to the command line.
def compose_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', value):
        raise ValueError('database.project must be a valid Docker Compose project name')
    return value


# Validate the environment variable name.
def env_name(value, field):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
        raise ValueError(f'{field} must name an environment variable')
    return value


# Require a nonempty single line without NUL characters.
def text_value(value, field):
    if not isinstance(value, str) or not value or any(c in value for c in '\r\n\0'):
        raise ValueError(f'{field} must be a nonempty string without line breaks')
    return value


# Expand variables relative to the configuration directory and preserve explicit Windows paths on other hosts.
def _file_path(value, directory, environment):
    expanded = expand_environment(value, environment)
    if os.name != 'nt' and PureWindowsPath(expanded).is_absolute():
        # Preserve explicitly configured paths belonging to a different host.
        return expanded
    path = Path(expanded).expanduser()
    return str((directory / path).resolve())


# Resolve all configured path fields.
def _resolve_paths(values, fields, directory, environment):
    for field in fields:
        if values.get(field):
            values[field] = _file_path(values[field], directory, environment)


# Return canonical paths for the generated server and client configurations.
def local_service_configs(generated):
    return {path.resolve(): path for path in (generated / SERVER_CONFIG, generated / CLIENT_CONFIG)}


# Use a managed database when neither an external URL nor its environment reference is configured.
def database_is_managed(database):
    return not (database.get('url') or database.get('url_env'))


# Recover the previous Compose project name for safe shutdown.
def previous_database_project(saved):
    return saved.get('COMPOSE_PROJECT_NAME', 'benchforge') if saved else None


# Extract allowed deployment sections and validate each as a JSON object.
def _sections(local):
    result = {}
    for name in SECTIONS:
        value = local.get(name, {})
        if not isinstance(value, dict):
            raise ValueError(f'{name} configuration must be a JSON object')
        result[name] = value
    return result


# Recursively fill missing defaults while preserving explicit local values.
def _inherit_defaults(values, defaults):
    for key, value in defaults.items():
        if key not in values:
            values[key] = deepcopy(value)
        elif isinstance(values[key], dict) and isinstance(value, dict):
            _inherit_defaults(values[key], value)


# Merge template and local settings, migrate versions, apply overrides and validate sections and providers.
def read_configuration(config, *, overrides=None):
    template = read_object(config / 'benchforge.example.json')
    path = config / 'benchforge.local.json'
    original = read_object(path, optional=True)
    from service_access.config_migration import migrate_configuration
    local = migrate_configuration(original)
    known = {'config_version', 'dsh', 'providers', 'models', 'collectors', 'cleaning', *SECTIONS}
    if unknown := local.keys() - known:
        raise ValueError(f'Unknown BenchForge configuration sections: {", ".join(sorted(unknown))}')
    environment = {**read_env(config / 'dsh.env', shell=True), **os.environ}
    registry = deepcopy(local)
    settings = _sections(registry)
    for name in SECTIONS:
        _inherit_defaults(settings[name], (overrides or {}).get(name, {}))
        _inherit_defaults(settings[name], DEPLOYMENT_DEFAULTS[name])
        registry[name] = settings[name]
    providers = registry.setdefault('providers', {})
    if isinstance(providers, dict):
        _inherit_defaults(providers, template['providers'])
    for name in ('web', 'server', 'database'):
        settings[name]['port'] = port(settings[name]['port'], f'{name}.port')
    default_workspace = settings['web']['default_workspace']
    if default_workspace is not None:
        text_value(default_workspace, 'web.default_workspace')
    settings['database']['project'] = compose_name(settings['database']['project'])
    mode = settings['server']['execution_mode']
    if mode not in ('production', 'exploration'):
        raise ValueError('server.execution_mode must be production or exploration')
    registry['config_version'] = CONFIG_VERSION
    registry['dsh'] = template['dsh']
    validate_providers(registry)
    profiles = registry.get('models', {})
    if not isinstance(profiles, dict) or any(not isinstance(spec, dict) for spec in profiles.values()):
        raise ValueError('models must be an object of model profiles')
    return registry, original, environment


# Reuse existing credentials or generate a URL-safe value with the requested entropy.
def _secret(credentials, field, size):
    if not credentials.get(field):
        credentials[field] = secrets.token_urlsafe(size)
    return text_value(credentials[field], field)


# Prefer token references, otherwise reuse or generate local credentials and remove conflicting fields.
def _token(config, name, credentials):
    field = name + '_token_env'
    if config.get(field):
        env_name(config[field], 'server.' + field)
        config.pop(name + '_token', None)
    else:
        config.pop(field, None)
        config[name + '_token'] = _secret(credentials, name + '_token', 32)


# Map wildcard bind addresses to loopback for local clients.
def _service_url(server):
    if server.get('service_url'):
        return text_value(server['service_url'], 'server.service_url')
    host = text_value(server['service_host'], 'server.service_host').strip('[]')
    if host in ('0.0.0.0', '::'):
        host = '127.0.0.1'
    if ':' in host:
        host = f'[{host}]'
    return f"http://{host}:{server['port']}"


# Resolve database settings and generate a consistent environment for service and read-only roles.
def _database_projection(database, environment, credentials):
    name = database.get('url_env')
    url = database.get('url')
    if url and name:
        raise ValueError('Configure database.url or database.url_env, not both')
    managed = database_is_managed(database)
    resolved = {}
    env = {MANAGED_MARKER: 'true' if managed else 'false',
           'COMPOSE_PROJECT_NAME': database['project'], 'POSTGRES_PORT': str(database['port'])}
    if not managed and name:
        name = env_name(name, 'database.url_env')
        if name in {MANAGED_MARKER, *DATABASE_SETTINGS}:
            raise ValueError('database.url_env conflicts with a managed database setting')
        resolved['database_url_env'] = name
    elif not managed:
        resolved['database_url'] = text_value(url, 'database.url')
    else:
        user = text_value(database['user'], 'database.user')
        db_name = text_value(database['name'], 'database.name')
        password_env = database.get('password_env')
        if password_env is not None:
            password_env = env_name(password_env, 'database.password_env')
            password = environment.get(password_env)
            if not password:
                raise ValueError(f'database.password_env references unset variable {password_env}')
            password = text_value(password, 'database password')
        else:
            password = _secret(credentials, 'database_password', 24)
        resolved['database_url_env'] = MANAGED_URL
        env.update(POSTGRES_USER=user, POSTGRES_DB=db_name, POSTGRES_PASSWORD=password)
        env[MANAGED_URL] = (
            f'postgresql+psycopg://{quote(user, safe="")}:{quote(password, safe="")}@127.0.0.1:'
            f"{database['port']}/{quote(db_name, safe='')}"
        )
    reader_env = database.get('reader_url_env')
    if reader_env:
        resolved['reader_database_url_env'] = env_name(reader_env, 'database.reader_url_env')
        if reader_env == resolved.get('database_url_env'):
            raise ValueError('database.reader_url_env must name a separate reader connection')
        resolved['reader_provision'] = False
    else:
        if not credentials.get('database_reader_role'):
            credentials['database_reader_role'] = 'benchforge_reader_' + secrets.token_hex(8)
        role = text_value(credentials['database_reader_role'], 'reader role')
        password = _secret(credentials, 'database_reader_password', 32)
        service = env.get(MANAGED_URL) or url or environment.get(name or '')
        if not service:
            raise ValueError('Set database.url_env before generating the dedicated reader connection')
        parsed = urlsplit(service)
        if parsed.scheme not in ('postgres', 'postgresql', 'postgresql+psycopg'):
            raise ValueError('The reader requires the same PostgreSQL service database')
        authority = parsed.netloc.rsplit('@', 1)[-1]
        env[READER_URL] = urlunsplit((parsed.scheme,
            quote(role, safe='') + ':' + quote(password, safe='') + '@' + authority,
            parsed.path, parsed.query, parsed.fragment))
        resolved['reader_database_url_env'] = READER_URL
        resolved['reader_provision'] = True
    return resolved, env


# Under the sync lock, validate settings, reuse credentials, replace runtime files atomically and remove obsolete settings.
def projection_generation(generated, server_path):
    """Identify the files published as one local configuration generation."""
    files = (server_path, generated / CLIENT_CONFIG, generated / 'database.env')
    generation = {}
    for path in files:
        stamp = path.stat()
        generation[str(path.resolve())] = [stamp.st_ino, stamp.st_size, stamp.st_mtime_ns]
    return generation


def _input_versions(paths):
    versions = {}
    for path in paths:
        path = Path(path)
        try:
            versions[str(path)] = file_version(path)
        except FileNotFoundError:
            versions[str(path)] = None
    return versions


def configuration_is_current(generated, server_path):
    try:
        snapshot = committed_generation(generated)
        if snapshot is not None:
            inputs = snapshot['manifest'].get('inputs', {})
            if _input_versions(inputs) != inputs:
                return False
            return all(Path(target).read_bytes() == snapshot['files'][role].read_bytes()
                       for role, target in snapshot['manifest']['projections'].items())
        return (read_object(generated / 'configuration-generation.json', optional=True)
                == projection_generation(generated, server_path))
    except (OSError, ValueError):
        return False


def configuration_snapshot(generated, server_path):
    """Return paths pinned to one complete commit, or the original legacy paths."""
    snapshot = committed_generation(generated)
    return snapshot['files'] if snapshot else {
        'server': Path(server_path), 'client': Path(generated) / CLIENT_CONFIG,
        'database': Path(generated) / 'database.env',
    }


def repair_configuration_projections(generated):
    """Repair copies of the last commit only while its operator inputs still match."""
    try:
        snapshot = committed_generation(generated)
        if snapshot is None:
            return False
        inputs = snapshot['manifest'].get('inputs', {})
        if _input_versions(inputs) != inputs:
            return False
        _publish_projections(snapshot['files'], snapshot['manifest']['projections'], snapshot['generation'])
        return True
    except (OSError, ValueError):
        return False


def _publish_projections(files, projections, generation):
    """Aliases are recoverable copies; their failure does not undo a committed set."""
    for role, destination in projections.items():
        destination = Path(destination)
        try:
            raw = files[role].read_bytes()
            if destination.is_file() and destination.read_bytes() == raw:
                continue
            write_text(destination, raw.decode('utf-8'))
        except OSError:
            _LOG.warning('Configuration projection pending: generation=%s role=%s',
                         generation, role, exc_info=True)


def _stage_generation(generated, server_path, server, client, models, database_env, default_policy, policy):
    """Fully encode and validate all members before exposing one commit pointer."""
    generation = uuid4().hex
    generations = generated / GENERATIONS
    generations.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = generations / generation
    server = {**server, 'models_config': str(directory / 'models.json'),
              'configuration_generation': generation}
    client = dict(client)
    if client.get('service_config') and (generated / client['service_config']).resolve() == server_path.resolve():
        client['service_config'] = str(directory / SERVER_CONFIG)
    if client.get('models_config') and Path(client['models_config']).resolve() == (generated.parent / 'benchforge.local.json').resolve():
        client['models_config'] = str(directory / 'models.json')
    documents = {'server': (SERVER_CONFIG, server), 'client': (CLIENT_CONFIG, client),
                 'models': ('models.json', models)}
    projections = {'server': str(server_path.resolve()), 'client': str((generated / CLIENT_CONFIG).resolve()),
                   'database': str((generated / 'database.env').resolve())}
    if policy is not None:
        documents['policy'] = ('policy.json', policy)
        server['scene_policy_path'] = str(directory / 'policy.json')
        projections['policy'] = str(default_policy.resolve())
    database_env = {**database_env, 'BENCHFORGE_CONFIGURATION_GENERATION': generation}
    names = {role: name for role, (name, _) in documents.items()}
    names['database'] = 'database.env'
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=generations) as temporary:
        prepared = Path(temporary)
        for name, document in documents.values():
            write(prepared / name, document)
            if read_object(prepared / name) != document:
                raise ValueError('Prepared configuration did not round-trip')
        write_text(prepared / 'database.env', ''.join(f'{key}={item}\n' for key, item in database_env.items()))
        if read_env(prepared / 'database.env') != database_env:
            raise ValueError('Prepared database environment did not round-trip')
        validate_providers(read_object(prepared / 'models.json'))
        prepared.rename(directory)
        _sync_directory(generations)
    files = {role: directory / name for role, name in names.items()}
    manifest = {'schema': SCHEMA, 'generation': generation,
                'files': {role: {'name': path.name, 'version': file_version(path)} for role, path in files.items()},
                'projections': projections}
    write(directory / 'generation.json', manifest)
    return files, manifest


def sync_configuration(config, generated, server_path, state, *, overrides=None):
    config, generated, server_path, state = (Path(item).resolve() for item in (config, generated, server_path, state))
    path = config / 'benchforge.local.json'
    credentials_path = state / 'credentials.local.json'
    with projection_lock(generated):
        source_paths = (config / 'benchforge.example.json', path, config / 'dsh.env', credentials_path)
        source_versions = _input_versions((*source_paths, generated / 'scene-library/policy.json'))
        value, previous_value, environment = read_configuration(config, overrides=overrides)
        stored_credentials = read_object(credentials_path, optional=True)
        credentials = dict(stored_credentials)
        retired = [generated / 'worker.local.json', generated / 'benchforge-worker.local.json']
        retired_keys = [key for key in ('worker_token', 'worker_token_env') if key in credentials]
        if previous_value.get('config_version') == 4 or any(file.exists() for file in retired) or retired_keys:
            backup = state / 'configuration-before-v5.json'
            if not backup.exists():
                write(backup, previous_value)
            for file in [credentials_path, *retired]:
                if file.is_file():
                    target = state / 'retired-capture-config' / (file.name + '.json')
                    if not target.exists():
                        write(target, {'original_path': str(file),
                                       'content_base64': base64.b64encode(file.read_bytes()).decode('ascii')})
            for key in retired_keys:
                credentials.pop(key)
        for scope, fields in (
            ('server', {'operator_token': 'operator_token'}),
            ('client', {'operator_token': 'client_operator_token'}),
        ):
            for field, key in fields.items():
                token = value[scope].pop(field, None)
                if token is not None:
                    credentials[key] = text_value(token, scope + '.' + field)
                    if scope != 'server' and not value[scope].get(field + '_env'):
                        value[scope][field + '_env'] = 'BENCHFORGE_' + key.upper()
        server = dict(value['server'])
        isaac = value.get('providers', {}).get('IsaacSim4A100')
        server_providers = server.get('providers')
        if not isinstance(server_providers, dict):
            server_providers = {}
        else:
            server_providers = dict(server_providers)
        if isinstance(isaac, dict) and isaac:
            server_providers['IsaacSim4A100'] = deepcopy(isaac)
        else:
            server_providers.pop('IsaacSim4A100', None)
        if server_providers:
            server['providers'] = server_providers
        else:
            server.pop('providers', None)
        if server.get('scene_policy_path') is None and server['execution_mode'] == 'production':
            raise ValueError('server.scene_policy_path is required in production mode')
        _resolve_paths(server, SERVER_PATHS, config, environment)
        if 'task_root' not in server:
            server['task_root'] = str(Path(server['artifacts']) / 'operator_workspaces')
        server['service_url'] = _service_url(server)
        for name in API_NAMES:
            _token(server, name, credentials)
        server['models_config'] = Path(os.path.relpath(path, server_path.parent)).as_posix()
        database, database_env = _database_projection(value['database'], environment, credentials)
        server.update(database)

        client = dict(value['client'])
        _resolve_paths(client, CLIENT_PATHS, config, environment)
        if not (client.get('service_config') or client.get('service_url')):
            client['service_config'] = Path(os.path.relpath(server_path, generated)).as_posix()
        if (client.get('operator_token_env') == 'BENCHFORGE_CLIENT_OPERATOR_TOKEN'
                and credentials.get('client_operator_token')):
            client.pop('operator_token_env')
            client['operator_token'] = credentials['client_operator_token']

        policy = server.get('scene_policy_path')
        default_policy = generated / 'scene-library/policy.json'
        projected_policy = None
        if policy and Path(policy) == default_policy.resolve():
            projected_policy = read_object(default_policy) if default_policy.exists() else DEFAULT_POLICY
            if server['execution_mode'] == 'production' and (projected_policy.get('enabled') is not True
                    or projected_policy.get('enforce_realism') is not True):
                raise ValueError('Production configuration requires an enabled, realistic scene policy')
        saved = {
            key: item for key, item in value.items() if key not in SECTIONS
        }
        for name in SECTIONS:
            previous_section = previous_value.get(name, {})
            section = {
                key: item for key, item in value[name].items()
                if key in previous_section
                or key in (overrides or {}).get(name, {})
                or item != DEPLOYMENT_DEFAULTS[name].get(key)
            }
            if section and name == 'server':
                for key in ('operator_token_env',):
                    if section.get(key) is None:
                        section.pop(key, None)
            if section and name == 'database':
                for key in ('url', 'url_env', 'password_env'):
                    if section.get(key) is None:
                        section.pop(key, None)
            if section:
                saved[name] = section
        models = {key: item for key, item in value.items() if key not in SECTIONS}
        files, manifest = _stage_generation(generated, server_path, server, client, models,
                                            database_env, default_policy, projected_policy)
        if _input_versions(source_versions) != source_versions:
            raise ValueError('Configuration inputs changed while preparing a generation; retry sync')
        if credentials and credentials != stored_credentials:
            write(credentials_path, credentials)
        if saved != previous_value or not path.exists():
            if path.exists() and previous_value.get('config_version') == 4:
                backup = state / 'configuration-before-v5.json'
                if not backup.exists():
                    write(backup, previous_value)
            write(path, saved)
        manifest['inputs'] = _input_versions(source_paths)
        # The manifest is the sole commit point. Old sets remain usable until
        # every new member has been serialized, read back, and durably written.
        write(generated / MANIFEST, manifest)
        _publish_projections(files, manifest['projections'], manifest['generation'])
        for file in retired:
            try:
                file.unlink(missing_ok=True)
            except OSError:
                _LOG.warning('Retired configuration cleanup pending: %s', file.name, exc_info=True)
    return value
