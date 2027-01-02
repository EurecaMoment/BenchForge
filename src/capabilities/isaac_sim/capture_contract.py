"""Compare adapter requests with live service fields before any scene is created."""

import time

from capabilities.isaac_sim.scene_requirements import UnsupportedScene
from service_access.request_context import check_cancelled
from capabilities.isaac_sim.unified_requirements import unified_service_error


def native_import_arguments(item, identity):
    """Unify native asset import parameter generation, sharing quality, material, and coordinate axis declarations between pre-checks and execution."""
    obj, binding = item['object'], item['source']
    arguments = {'session_id': identity, 'path': item['path'],
                 'source': {key: binding[key] for key in ('asset_id', 'relative_path')}}
    if binding.get('preserve_articulation'):
        return {**arguments, 'preserve_articulation': True}
    return {**arguments, 'fix_base': binding.get('fix_base', not obj['dynamic']),
            'mass_kg': obj['mass_kg'], 'physics': obj.get('physics', {}),
            'source_up_axis': item['catalog'].get('source_up_axis', 'Z')}


def request_fields(value):
    """Extract the requested field tree; value domains are handled by native services, with no stricter rules imposed by the adapter."""
    if isinstance(value, dict):
        return {key: request_fields(child) for key, child in value.items()}
    if isinstance(value, list):
        return [request_fields(child) for child in value]
    return {}


def native_edit_arguments(obj, path, identity, *, center, scale):
    """Share pose and semantic editing structures of native objects to avoid maintaining separate fields for pre-checks and actual requests."""
    return {'session_id': identity, 'changes': [
        {'op': 'transform', 'path': path, 'translation': center,
         'rotation_deg': [0, 0, obj.get('yaw_deg', 0)], 'scale': scale},
        {'op': 'set', 'path': path, 'attribute': 'a100sim:semanticLabel',
         'type': 'string', 'value': obj['label']}]}


def unsupported_fields(schema, fields, prefix=''):
    """Report only fields explicitly prohibited by the real-time interface; open objects and those with undeclared restrictions remain compatible as-is."""
    if not isinstance(schema, dict) or any(key in schema for key in ('$ref', 'oneOf', 'anyOf', 'allOf')):
        # Combined contracts require value domains to participate in branch selection; field pre-checks must not arbitrarily select stricter branches.
        return []
    if isinstance(fields, list):
        return [issue for index, item in enumerate(fields)
                for issue in unsupported_fields(schema.get('items', {}), item, prefix + '/' + str(index))]
    properties = schema.get('properties', {})
    issues = []
    for key, children in fields.items():
        path = prefix + '/' + key
        if key not in properties:
            if schema.get('additionalProperties') is False:
                issues.append(path)
            continue
        if children and isinstance(properties[key], dict):
            issues.extend(unsupported_fields(properties[key], children, path))
    return issues


def capture_service_issues(capabilities, compiled, scope, *, upload_sizes=(), default_view_render_mode=None):
    """Batch reconcile interfaces and fields across the entire collection workflow, covering all native ontologies and preserving user physical requirements."""
    expected = [
        ('asset.import', '', {'source': {'asset_id': {}, 'relative_path': {}}, 'path': {}}),
        ('physics.step', '', dict.fromkeys(('session_id', 'steps', 'dt'), {})),
        ('world.observe', '', dict.fromkeys(('session_id', 'bodies', 'imu', 'contacts'), {})),
        ('scene.inspect', '', dict.fromkeys(('session_id', 'limit', 'cursor'), {})),
        ('scene.close', '', dict.fromkeys(('session_id', 'delete'), {})),
    ]
    if scope['view_indices']:
        expected.append(('scene.capture', '/cameras', dict.fromkeys(
            ('session_id', 'cameras', 'size', 'spp', 'annotations'), {})))
    if compiled['imports'] or scope['scene_export_requested']:
        expected.append(('scene.export', '', dict.fromkeys(('session_id', 'format'), {})))
    for item in compiled['imports']:
        expected.append(('asset.import', '/objects/' + item['object']['id'],
                         request_fields(native_import_arguments(item, 'retained-session'))))
        # Field structure is obtained here only; placeholder values for position/scale are not used for execution and do not represent geometric acceptance.
        expected.append(('scene.edit', '/objects/' + item['object']['id'], request_fields(
            native_edit_arguments(item['object'], item['path'], 'retained-session',
                                  center=[0, 0, 0], scale=[1, 1, 1]))))
    published = {row['name']: row for row in capabilities.get('capabilities', [])}
    issues = []
    capture = published.get('extension.scene.capture', {})
    from capabilities.isaac_sim.view_execution import requires_hybrid
    details = capture.get('details', {})
    allowed_modes = (details.get('parameter_schema', {}).get('properties', {})
                     .get('render_mode', {}).get('enum', ()))
    if requires_hybrid(scope, default_view_render_mode) and not (
            capture.get('availability') == 'AVAILABLE' and details.get('hybrid_render_ready') is True
            and 'hybrid' in allowed_modes):
        issues.append({'code': 'service_not_ready', 'path': '/capture_options/view_render_modes',
                       'operation': 'extension.scene.capture', 'severity': 'error', 'blocking': True,
                       'message': 'Hybrid capture requires a ready worker and an advertised hybrid render_mode.',
                       'basis': 'live_isaac_sim_schema', 'repair_owner': 'service_configuration_or_adapter',
                       'retry_unchanged': 'hybrid_render_ready' in capture.get('details', {})})
    limit = published.get('asset_upload', {}).get('details', {}).get('max_upload_bytes')
    if type(limit) in (int, float) and 0 < limit < float('inf'):
        issues.extend(
            {'code': 'asset_upload_limit_exceeded', 'path': name, 'operation': 'UploadAsset',
             'size_bytes': size, 'limit_bytes': int(limit), 'severity': 'error', 'blocking': True,
             'message': f'Packed file {name} is {size} bytes. Isaac Sim accepts up to {int(limit)} bytes per file.',
             'basis': 'live_isaac_sim_schema', 'repair_owner': 'service_configuration_or_adapter',
             'retry_unchanged': False}
            for name, size in upload_sizes if size > limit
        )
    for operation, path, fields in expected:
        name = 'extension.' + operation
        contract = published.get(name, {})
        availability = contract.get('availability', 'MISSING')
        schema = contract.get('details', {}).get('parameter_schema', {})
        unsupported = unsupported_fields(schema, fields)
        if availability == 'AVAILABLE' and not unsupported:
            continue
        if availability == 'UNAVAILABLE' and not unsupported:
            issues.append({'code': 'service_not_ready', 'path': path, 'operation': name,
                'message': f"{name}: {contract.get('reason') or 'worker unavailable'}. Recheck readiness before capture.",
                'basis': 'live_isaac_sim_schema', 'severity': 'error', 'blocking': True,
                'repair_owner': 'service_configuration_or_adapter', 'retry_unchanged': True})
            continue
        issues.append({'code': 'service_contract_mismatch', 'path': path,
            'message': f'{name}: service availability={availability}' +
                       (f'; adapter fields rejected by live schema: {", ".join(unsupported)}' if unsupported else '') +
                       '. Correct the configured service or adapter; do not remove scene requirements or retry unchanged captures.',
            'basis': 'live_isaac_sim_schema', 'severity': 'error', 'blocking': True,
            'operation': name, 'unsupported_fields': unsupported,
            'repair_owner': 'service_configuration_or_adapter', 'retry_unchanged': False})
    return issues


def require_capture_service(capabilities, compiled, scope):
    """Reject incompatible services in a single pass before any upload or simulation submission, retaining the complete issue list."""
    issues = capture_service_issues(capabilities, compiled, scope)
    if issues:
        raise UnsupportedScene('\n'.join(row['message'] for row in issues), issues=issues)


def capture_capabilities(client):
    """Preserve structured reasons for discovered failures as service issues, preventing the repair queue from misinterpreting them as scenario defects."""
    import grpc
    from capabilities.isaac_sim.grpc.transport import document
    try:
        return document(client.call('GetCapabilities'))
    except grpc.RpcError as error:
        issue = {'code': 'service_unavailable', 'path': '', 'severity': 'error', 'blocking': True,
                 'basis': 'live_isaac_sim_schema', 'repair_owner': 'service_configuration_or_adapter',
                 'retry_unchanged': error.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED),
                 'message': f'Configured Isaac Sim discovery failed: {error.code().name}; preserve scene requirements.'}
        raise UnsupportedScene(issue['message'], issues=[issue]) from error


def checked_service_issues(client, compiled, scope, *, stop=None, on_wait=None,
                           delays=(2, 4, 8, 12, 20, 20, 20), upload_sizes=(), on_ready=None,
                           default_view_render_mode=None):
    """Recheck transient worker readiness before any mutation. Schema errors return immediately."""
    for delay in (*delays, None):
        check_cancelled(stop, 'Isaac readiness')
        try:
            capabilities = capture_capabilities(client)
            issues = capture_service_issues(capabilities, compiled, scope, upload_sizes=upload_sizes,
                                            default_view_render_mode=default_view_render_mode)
            if not issues and on_ready:
                on_ready(capabilities)
        except UnsupportedScene as error:
            issues = error.issues
        if not issues or delay is None or not all(issue.get('retry_unchanged') for issue in issues):
            return issues
        if on_wait:
            on_wait(issues[0]['message'], delay)
        for _ in range(delay):
            check_cancelled(stop, 'Isaac readiness')
            time.sleep(1)


def capture_service_client(config, *, snapshot=False):
    """Attribute connection configuration errors to the service, avoiding scenario rewrites triggered by credential or certificate failures."""
    from capabilities.isaac_sim.grpc.transport import A100Client
    from capabilities.isaac_sim.grpc.unified_transport import SimulationClient
    try:
        return (SimulationClient if snapshot else A100Client)(config)
    except (ValueError, OSError) as error:
        issue = {'code': 'service_configuration_invalid', 'path': '', 'severity': 'error',
                 'blocking': True, 'basis': 'configured_isaac_sim_service',
                 'repair_owner': 'service_configuration_or_adapter', 'retry_unchanged': False,
                 'message': 'Configured Isaac Sim client could not initialize; preserve scene requirements.'}
        raise UnsupportedScene(issue['message'], issues=[issue]) from error


def service_health(client):
    import grpc
    try:
        health = client.health()
    except grpc.RpcError as error:
        raise unified_service_error(f'SimulationService.Health failed: {error.code().name}: {error.details()}',
            retry=error.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED)) from error
    if health.status != 'ready':
        raise unified_service_error(f'Isaac Sim {health.engine} health is {health.status}: {health.error}', retry=True)
    return health


def inspect_live_capture_service(program, settings, *, scope=None, assets_root=None):
    """Read-only discovery of actual configuration service capabilities; do not create worlds, upload assets, or execute simulations."""
    from capabilities.capture.capture_scope import capture_scope
    from capabilities.scene_authoring.catalog.native import ASSETS
    from capabilities.isaac_sim.unified_mapping import select_snapshot_plan
    from capabilities.isaac_sim.view_execution import default_hybrid_views
    from service_access.configuration import isaac_unified_settings
    settings = isaac_unified_settings(settings)
    compiled = {'imports': []}
    for obj in program['objects']:
        kind = obj['kind']
        if kind == 'mesh' and obj.get('asset_id') in ASSETS:
            kind = obj['asset_id']
        if kind == 'native' or kind in ASSETS:
            binding = obj['native_asset'] if kind == 'native' else settings.get('asset_sources', {}).get(kind)
            if binding:
                compiled['imports'].append({'object': obj, 'source': binding,
                    'path': '/World/Scene/Objects/' + obj['id'],
                    'catalog': {'source_up_axis': binding['source_up_axis']} if kind == 'native' else ASSETS[kind]})
    client = capture_service_client({'providers': {'IsaacSim4A100': settings}})
    try:
        # Before output selection, test one authored view. Execution checks the full scope.
        if scope is None:
            scope = capture_scope(program, {'view_indices': list(range(min(1, len(program['cameras']))))})
        default_mode = settings.get('default_view_render_mode')
        if not default_hybrid_views(scope, default_mode):
            if select_snapshot_plan(program, settings, scope, service_health(client), assets_root=assets_root) is not None:
                return []
        return checked_service_issues(client, compiled, scope, delays=(2,), default_view_render_mode=default_mode)
    except UnsupportedScene as error:
        return error.issues
    finally:
        client.close()
