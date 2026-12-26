"""Resolve the provider settings used by DSH and the production service."""

import math
from pathlib import Path
import re
from ipaddress import IPv6Address
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit


MODEL_PROVIDERS = {
    'diffusion': 'FastFLUX2Klein',
    'sam3': 'FastSAM3',
    'depth': 'FastDA3',
    'trellis': 'FastTrellis2',
}
LLM_PROVIDER = 'DSpark4A100'
LLM_PROVIDERS = (LLM_PROVIDER, 'FastQwen')
ISAAC_PROVIDER = 'IsaacSim4A100'
MODEL_FIELDS = {
    'url', 'model', 'token_env', 'name', 'api', 'context_window', 'max_tokens',
    'input', 'reasoning_efforts', 'reasoning_effort', 'compat', 'retries',
}
HTTP_FIELDS = {'url', 'model', 'token_env', 'timeout_seconds', 'request_defaults'}


# Select the unique language model provider configured with a primary model; error if multiple primary providers are enabled.
def llm_provider_name(config):
    providers = config.get('providers', {})
    active = [name for name in LLM_PROVIDERS if providers.get(name, {}).get('model')]
    if len(active) > 1:
        raise ValueError('Configure one primary language model provider: DSpark4A100 or FastQwen; keep other model overrides in roles')
    return active[0] if active else LLM_PROVIDER


# Merge main model settings with specified role overrides, returning an independent configuration object.
def selected_model(config, role):
    spec = dict(config.get('providers', {}).get(llm_provider_name(config), {}))
    roles = spec.pop('roles', {})
    return {**spec, **roles.get(role, {})}


def dsh_model_profiles(config):
    """Additional profiles exposed to DSH and available for per-session review."""
    return {spec["dsh_provider"]: spec for spec in config.get("models", {}).values()
            if spec.get("dsh_provider") and spec["dsh_provider"] != "benchforge-models"}


class SceneReviewConfigurationError(ValueError):
    """The review route must be corrected before retrying the retained images."""


def session_model(config, context, *, require_images=False):
    """Resolve the current DSH model using operator-owned endpoint settings."""
    if context is None or context.review_provider is None:
        return None
    provider = context.review_provider
    spec = (selected_model(config, "dsh") if provider == "benchforge-models"
            else dsh_model_profiles(config).get(provider, {}))
    model = context.review_model
    if spec.get("model") != model or not spec.get("url"):
        raise SceneReviewConfigurationError(f"Scene review route {provider}/{model} is not in the BenchForge model configuration")
    if require_images and "input" in spec and "image" not in spec["input"]:
        raise SceneReviewConfigurationError(f"Scene review model {provider}/{model} does not accept images")
    api = spec.get("api", "openai-completions")
    if api not in {"openai-completions", "openai-responses"}:
        raise SceneReviewConfigurationError(f"Scene review route {provider}/{model} uses unsupported API {api}")
    effort = context.review_effort or spec.get("reasoning_effort")
    effort = spec.get("reasoning_efforts", {}).get(effort, effort)
    return {**spec, "provider": provider, "api": api, "reasoning_effort": effort}


def scene_review_model(config, context):
    """Resolve the visual review route, including an explicit scene override."""
    primary = config.get("providers", {}).get(llm_provider_name(config), {})
    if primary.get("roles", {}).get("scene"):
        spec = selected_model(config, "scene")
        if spec.get("api") == "openai-responses":
            return {**spec, "provider": "scene"}
        return None  # Preserve the service's existing explicit Chat Completions route.
    return session_model(config, context, require_images=True)


def sketch_review_model(config, context):
    """Keep image inventory and cross-image review on the model selected in this conversation."""
    return session_model(config, context, require_images=True) or scene_review_model(config, context)


# Remove inference endpoint suffix to obtain base address for compatible interface.
def llm_base_url(url):
    return url.rstrip('/').removesuffix('/chat/completions').removesuffix('/responses')


# Retrieve the corresponding service configuration based on tool and model provider mappings.
def model_settings(config, tool):
    return config.get('providers', {}).get(MODEL_PROVIDERS[tool], {})


# Retrieve settings for the canonical Isaac Sim provider, returning an empty object if unconfigured.
def isaac_config(config):
    return config.get('providers', {}).get(ISAAC_PROVIDER, {})


def capture_request_settings(settings):
    """Keep scheduling capacity outside the immutable native capture request."""
    result = {key: value for key, value in settings.items() if key not in {'max_concurrent_captures', 'capture_workers', 'default_view_render_mode'}}
    if isinstance(result.get('artifacts'), dict):
        artifacts = {key: value for key, value in result['artifacts'].items() if key != 'shared_upload_root'}
        if artifacts:
            result['artifacts'] = artifacts
        else:
            result.pop('artifacts')
    if isinstance(result.get('unified_capture'), dict):
        result['unified_capture'] = capture_request_settings(result['unified_capture'])
    return result


def isaac_unified_settings(settings):
    """Resolve the former opt-in configuration to one SimulationService endpoint."""
    options = settings.get('unified_capture', {})
    return {**{key: value for key, value in settings.items() if key != 'unified_capture'}, **options}


# Validate gRPC host and port, normalize IPv6 addresses, and return a connectable endpoint.
def isaac_endpoint(grpc):
    host = grpc.get('host')
    if (not isinstance(host, str) or not host or host.upper().startswith('YOUR_')
            or any(char.isspace() for char in host) or '/' in host):
        raise ValueError(f'Configure providers.{ISAAC_PROVIDER}.grpc.host in config/benchforge.local.json')
    port = grpc.get('port', 50051)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('The Isaac Sim gRPC port must be an integer between 1 and 65535')
    if ':' in host:
        host = host.strip('[]')
        try:
            IPv6Address(host)
        except ValueError:
            raise ValueError('The Isaac Sim gRPC host must not include the port') from None
        return f'[{host}]:{port}'
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', host):
        raise ValueError('The Isaac Sim gRPC host must be a host name or IP address')
    return f'{host}:{port}'


# Read the native collection timeout; use the default seconds if unspecified.
def capture_timeout(isaac):
    return isaac.get('capture_timeout_seconds', 1800)


# Validate absolute HTTP service base URLs, rejecting credentials, query parameters, and fragments.
def _configured_url(value, field):
    try:
        parts = urlsplit(value) if isinstance(value, str) else None
        if (parts and parts.scheme in ('http', 'https') and parts.hostname
                and not parts.query and not parts.fragment and parts.username is None
                and not any(char.isspace() for char in value) and parts.port != 0):
            return
    except ValueError:
        pass
    raise ValueError(f'{field} must be an absolute HTTP or HTTPS base URL without credentials')


# Validate configuration structure, endpoints, models, and allowed fields for known model and simulation providers.
def validate_providers(config):
    providers = config['providers']
    if not isinstance(providers, dict):
        raise ValueError('providers must be a JSON object')
    known = {*LLM_PROVIDERS, ISAAC_PROVIDER, *MODEL_PROVIDERS.values()}
    if unknown := providers.keys() - known:
        raise ValueError(f'Unknown providers: {", ".join(sorted(unknown))}')
    for name, spec in providers.items():
        if not isinstance(spec, dict):
            raise ValueError(f'providers.{name} must be a JSON object')
        if name in MODEL_PROVIDERS.values():
            field = f'providers.{name}'
            _validate_fields(spec, field, HTTP_FIELDS)
            _validate_token(spec, field)
            if spec.get('url') is not None:
                _configured_url(spec['url'], field + '.url')
                if not isinstance(spec.get('model'), str) or not spec['model'].strip():
                    raise ValueError(f'{field}.model must be the deployed model ID')
            if not isinstance(spec.get('request_defaults', {}), dict):
                raise ValueError(f'{field}.request_defaults must be a JSON object')
            timeout = spec.get('timeout_seconds', 180)
            if (type(timeout) not in (int, float) or not 0 < timeout < float('inf')
                    or (name == 'FastTrellis2' and not .01 <= timeout <= 3600)):
                raise ValueError(f'{field}.timeout_seconds is outside the supported range')
    provider = llm_provider_name(config)
    llm = providers.get(provider, {})
    roles = llm.get('roles', {})
    if not isinstance(roles, dict) or roles.keys() - {'dsh', 'scene', 'annotation'}:
        raise ValueError(f'providers.{provider}.roles must contain DSH, scene or annotation settings')
    for role, spec in (('', llm), *roles.items()):
        field = f'providers.{provider}' + (f'.roles.{role}' if role else '')
        if not isinstance(spec, dict):
            raise ValueError(f'{field} must be a JSON object')
        _validate_token(spec, field)
        _validate_fields(spec, field, MODEL_FIELDS if role else MODEL_FIELDS | {'roles'})
        spec = selected_model(config, role) if role else spec
        model = spec.get('model')
        if spec.get('url') is not None or model is not None:
            _configured_url(spec.get('url'), field + '.url')
            if not isinstance(model, str) or not model.strip() or model.upper().startswith('YOUR_'):
                raise ValueError(f'{field}.model must be the deployed model ID')
            if 'input' in spec and (not isinstance(spec['input'], list)
                    or any(item not in ('text', 'image') for item in spec['input'])):
                raise ValueError(f'{field}.input must be a list of text or image modalities')
    isaac = isaac_config(config)
    field = f'providers.{ISAAC_PROVIDER}'
    _validate_fields(isaac, field, {'grpc', 'capture_timeout_seconds', 'max_concurrent_captures', 'capture_workers',
                                  'image_size', 'samples_per_pixel', 'asset_sources', 'interactive_preview',
                                  'mesh_assets', 'unified_capture', 'trajectory_asset_roots', 'environment_sources', 'artifacts',
                                  'default_view_render_mode', 'mesh_pbr_channels'})
    if 'mesh_pbr_channels' in isaac and type(isaac['mesh_pbr_channels']) is not bool:
        raise ValueError(f'{field}.mesh_pbr_channels must be a boolean')
    if isaac.get('default_view_render_mode') not in (None, 'hybrid', 'path_trace'):
        raise ValueError(f'{field}.default_view_render_mode must be hybrid or path_trace')
    if 'capture_workers' in isaac:
        endpoints = isaac['capture_workers']
        if not isinstance(endpoints, list) or not 1 <= len(endpoints) <= 32:
            raise ValueError(f'{field}.capture_workers must list 1..32 distinct gRPC worker addresses')
        addresses = set()
        for endpoint in endpoints:
            if not isinstance(endpoint, str):
                raise ValueError(f'{field}.capture_workers must contain host:port strings')
            address = urlsplit('//' + endpoint)
            canonical = isaac_endpoint({'host': address.hostname, 'port': address.port})
            if canonical != endpoint or canonical in addresses:
                raise ValueError(f'{field}.capture_workers requires distinct canonical host:port addresses')
            addresses.add(canonical)
    environments = isaac.get('environment_sources', {})
    if not isinstance(environments, dict):
        raise ValueError(f'{field}.environment_sources must map registered environment IDs to local files')
    for identity, path in environments.items():
        if (not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity)
                or not isinstance(path, str) or not Path(path).is_absolute()):
            raise ValueError(f'{field}.environment_sources requires registered IDs and absolute file paths')
    artifacts = isaac.get('artifacts', {})
    if not isinstance(artifacts, dict):
        raise ValueError(f'{field}.artifacts must be an object')
    _validate_fields(artifacts, field + '.artifacts', {'shared_download_roots', 'shared_upload_root', 'chunk_bytes'})
    if 'shared_upload_root' in artifacts:
        upload_root = artifacts['shared_upload_root']
        if not isinstance(upload_root, str) or not Path(upload_root).is_absolute():
            raise ValueError(f'{field}.artifacts.shared_upload_root must be an absolute directory')
    if 'chunk_bytes' in artifacts and (type(artifacts['chunk_bytes']) is not int or artifacts['chunk_bytes'] <= 0):
        raise ValueError(f'{field}.artifacts.chunk_bytes must be a positive integer')
    download_roots = artifacts.get('shared_download_roots', [])
    if not isinstance(download_roots, list) or any(
            not isinstance(root, str) or not (PurePosixPath(root).is_absolute() or PureWindowsPath(root).is_absolute())
            for root in download_roots):
        raise ValueError(f'{field}.artifacts.shared_download_roots must list absolute directories')
    roots = isaac.get('trajectory_asset_roots', {})
    if not isinstance(roots, dict):
        raise ValueError(f'{field}.trajectory_asset_roots must map simulator endpoints to absolute directories')
    for endpoint, root in roots.items():
        host, _, port = str(endpoint).rpartition(':')
        try:
            canonical = isaac_endpoint({'host': host, 'port': int(port)})
        except ValueError:
            canonical = None
        if canonical is None or canonical != endpoint:
            raise ValueError(f'{field}.trajectory_asset_roots keys must be simulator host:port endpoints')
        if not isinstance(root, str) or not (PurePosixPath(root).is_absolute() or PureWindowsPath(root).is_absolute()):
            raise ValueError(f'{field}.trajectory_asset_roots[{endpoint}] must be an absolute directory')
    for key, low, high, default in (('max_concurrent_captures', 1, 32, 4),
                                   ('image_size', 64, 2**32 - 1, 1024), ('samples_per_pixel', 1, 2**32 - 1, 256)):
        value = isaac.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'{field}.{key} must be an integer in {low}..{high}')
    preview = isaac.get('interactive_preview')
    if preview is not None:
        if not isinstance(preview, dict):
            raise ValueError(f'{field}.interactive_preview must be an object')
        _validate_fields(preview, field + '.interactive_preview', {'url', 'size', 'spp'})
        if 'url' in preview:  # Accept configuration from deployments predating gRPC preview.
            _configured_url(preview['url'], field + '.interactive_preview.url')
        for key, low, high, default in (('size', 64, 1024, 1024), ('spp', 1, 4, 1)):
            value = preview.get(key, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'{field}.interactive_preview.{key} must be an integer in {low}..{high}')
    bindings = isaac.get('asset_sources', {})
    if not isinstance(bindings, dict):
        raise ValueError(f'{field}.asset_sources must map native catalog IDs to uploaded A100 assets')
    for identity, binding in bindings.items():
        if not isinstance(binding, dict):
            raise ValueError('Isaac Sim asset binding must be an object')
        _validate_fields(binding, field + '.asset_sources.' + identity, {'asset_id', 'relative_path', 'fix_base'})
        if not all(isinstance(binding.get(key), str) and binding[key] for key in ('asset_id', 'relative_path')):
            raise ValueError('Isaac Sim asset binding needs asset_id and relative_path')
    _validate_isaac_grpc(isaac.get('grpc', {}), field + '.grpc')
    if 'unified_capture' in isaac:
        unified = isaac['unified_capture']
        if not isinstance(unified, dict):
            raise ValueError(f'{field}.unified_capture must be an object')
        _validate_fields(unified, field + '.unified_capture', {'grpc', 'mesh_assets'})
        if 'grpc' in unified:
            _validate_isaac_grpc(unified['grpc'], field + '.unified_capture.grpc')
    for location, meshes in ((field, isaac.get('mesh_assets', {})),
                             (field + '.unified_capture', isaac.get('unified_capture', {}).get('mesh_assets', {}))):
        if not isinstance(meshes, dict):
            raise ValueError(f'{location}.mesh_assets must be an object')
        for binding in meshes.values():
            if not isinstance(binding, dict) or set(binding) != {'asset_id', 'bounds_m'}:
                raise ValueError('A registered mesh requires asset_id and bounds_m')
            asset_id = binding['asset_id']
            if not isinstance(asset_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', asset_id):
                raise ValueError('A registered mesh asset_id must be a portable registry name')
            bounds = binding['bounds_m']
            if (not isinstance(bounds, list) or len(bounds) != 2 or
                    any(not isinstance(row, list) or len(row) != 3 or
                        any(type(x) not in (int, float) or not math.isfinite(x) for x in row) for row in bounds)
                    or any(lo >= hi for lo, hi in zip(*bounds))):
                raise ValueError('A registered mesh bounds_m requires two ordered xyz corners in meters')
    timeout = capture_timeout(isaac)
    if type(timeout) not in (int, float) or not 0 < timeout < float('inf'):
        raise ValueError(f'{field}.capture_timeout_seconds must be a positive number')


def retained_capture_route(grpc):
    """Resolve an operator-configured capture route while preserving the published source endpoint."""
    route, strategy = grpc.get('retainedCaptureEndpoint'), grpc.get('retainedCaptureStrategy')
    destination = None
    if route is not None:
        if not isinstance(route, str) or not route or '/' in route or '@' in route:
            raise ValueError('retainedCaptureEndpoint must be a host:port')
        address = urlsplit('//' + route)
        if not address.hostname or not address.port or address.query or address.fragment:
            raise ValueError('retainedCaptureEndpoint must be a host:port')
        destination = {'host': address.hostname, 'port': address.port}
        isaac_endpoint(destination)
    if strategy is not None and strategy not in ('view_parallel', 'sample_parallel'):
        raise ValueError('Unsupported retainedCaptureStrategy')
    return destination, strategy


def _validate_isaac_grpc(grpc, field):
    if not isinstance(grpc, dict):
        raise ValueError(f'{field} must be a JSON object')
    _validate_fields(grpc, field, {'host', 'port', 'timeout_seconds', 'token_env', 'tls_ca_file',
                                   'retainedCaptureEndpoint', 'retainedCaptureStrategy'})
    retained_capture_route(grpc)
    _validate_token(grpc, field)
    if grpc.get('host') is not None:
        isaac_endpoint(grpc)
    if 'timeout_seconds' in grpc and (type(grpc['timeout_seconds']) is not int or grpc['timeout_seconds'] <= 0):
        raise ValueError(f'{field}.timeout_seconds must be a positive integer')


# Reject fields in configuration objects that exceed the specified allowed set, indicating the erroneous configuration location.
def _validate_fields(config, name, fields):
    if unknown := config.keys() - fields:
        raise ValueError(f'{name} has unknown settings: {", ".join(sorted(unknown))}')


# Require credentials to be referenced via valid environment variable names; reject directly embedded tokens or API keys.
def _validate_token(config, name):
    token = config.get('token_env')
    if token is not None and (not isinstance(token, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', token)):
        raise ValueError(f'{name}.token_env must name an environment variable')
    if 'token' in config or 'api_key' in config:
        raise ValueError(f'Configure {name}.token_env for credentials')
