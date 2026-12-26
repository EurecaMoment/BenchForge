"""Admission checks for the isaacsim_rpc.v1 SceneProgram adapter.

Only geometry and lighting that the wire contract can express are admitted.
Unsupported requirements are reported together before any network call; nothing
is silently substituted, scaled or exported.
"""
from capabilities.scene_authoring.catalog.native import ASSETS
from capabilities.scene_authoring.catalog.native_reference import native_references
from capabilities.scene_authoring.contracts.scene_program import APPEARANCE_FIELDS
from capabilities.isaac_sim.scene_requirements import UnsupportedScene


# Check scene requirements for the adapter, blocking execution upon encountering unsupported items.
def validate_scene_requirements(program, settings=None):
    _require_supported(scene_requirement_issues(program, settings=settings))


# Native asset dependency uploads and retained sessions are not supported by the v2 contract.
def native_reference_issues(program, settings=None):
    if not isinstance(program, dict):
        return []
    return [_issue(f'/objects/{index}/native_asset',
                   'Native asset imports require persistent scene operations on this endpoint',
                   obj.get('id'))
            for index, obj in native_references(program)]


# Validate native asset references in the scene and return discovered issues as exceptions.
def validate_native_references(program, settings=None):
    _require_supported(native_reference_issues(program, settings))


# Retain only list-form declarations, treating other values as empty to continue collecting independent issues.
def _records(value):
    return value if isinstance(value, list) else []


# Construct capability-unsupported issues with field paths, object identifiers, and blocking levels.
def _issue(path, message, object_id=None):
    return {'code': 'unsupported_capture_requirement', 'path': path, 'message': message,
            'basis': 'isaacsim_rpc.v1', 'severity': 'error', 'blocking': True,
            **({'object_ids': [object_id]} if isinstance(object_id, str) else {})}


# Collect adapter constraints from scene requirements, avoiding implicit conversion of action declarations to native commands.
def scene_requirement_issues(program, *, settings=None):
    """Actions have no implicit SceneProgram-to-native command mapping."""
    if not isinstance(program, dict):
        return []
    field = 'interactions' if 'interactions' in program else 'affordances'
    return native_reference_issues(program, settings) + [_issue(f'/{field}/{index}',
                   'This SceneProgram action requires native session commands and interaction '
                   'receipts. The shared snapshot request only runs forward simulation.',
                   row.get('object_id'))
            for index, row in enumerate(_records(program.get(field, [])))
            if isinstance(row, dict) and row.get('action') in ('apply_force', 'robot_push', 'record_trajectory')]


# Validate three positive dimensions for uniformity, solely for faithful sphere radius mapping.
def _uniform(size, path, identity, issues):
    if (isinstance(size, list) and len(size) == 3
            and all(type(value) in (int, float) for value in size)
            and max(abs(size[0] - size[1]), abs(size[1] - size[2])) > 1e-6):
        issues.append(_issue(path, 'sphere requires a uniform declared size so radius '
                             'can be expressed faithfully', identity))


# Report material appearance fields unsupported by BodySpec to prevent silent dropping of rendering parameters.
def _appearance_issues(appearance, path, identity, issues):
    if not isinstance(appearance, dict):
        return
    for key in sorted(set(appearance) & APPEARANCE_FIELDS):
        issues.append(_issue(f'{path}/{key}',
            f'isaacsim_rpc.v1 BodySpec has no appearance {key!r} mapping; only color/base_color '
            'is expressible in a shared snapshot', identity))


# Collect independent limitations of collection adapters without compilation or GPU connection.
def capture_requirement_issues(program, assets_root=None, settings=None):
    """Collect independent adapter limitations without contacting the service."""
    issues = scene_requirement_issues(program, settings=settings)
    if not isinstance(program, dict):
        return issues
    for index, obj in enumerate(_records(program.get('objects'))):
        if not isinstance(obj, dict):
            continue
        path, identity, kind = f'/objects/{index}', obj.get('id'), obj.get('kind')
        if not isinstance(kind, str):
            continue
        _appearance_issues(obj.get('appearance'), path + '/appearance', identity, issues)
        if 'cast_shadows' in obj:
            issues.append(_issue(path + '/cast_shadows',
                'Per-object shadow controls require persistent scene authoring', identity))
        if kind == 'sphere':
            _uniform(obj.get('size'), path + '/size', identity, issues)
        elif kind == 'composite':
            parts = obj.get('parts') or []
            if not parts:
                issues.append(_issue(path + '/parts', 'composite needs at least one part', identity))
            for part_index, part in enumerate(_records(parts)):
                if not isinstance(part, dict):
                    continue
                _appearance_issues(part.get('appearance'),
                                   f'{path}/parts/{part_index}/appearance', identity, issues)
                shape = part.get('shape')
                if shape not in ('box', 'sphere'):
                    issues.append(_issue(f'{path}/parts/{part_index}/shape',
                        f'part shape {shape!r} cannot be expressed as cube or sphere; '
                        'cylinder and other shapes are not supported', identity))
                elif shape == 'sphere':
                    _uniform(part.get('size'), f'{path}/parts/{part_index}/size', identity, issues)
        elif kind == 'container':
            continue
        elif kind == 'box':
            continue
        elif kind == 'cylinder':
            issues.append(_issue(path + '/kind',
                'cylinder has no BodySpec representation; use box, sphere, composite or mesh',
                identity))
        elif kind == 'mesh':
            asset_id = obj.get('asset_id')
            if not isinstance(asset_id, str) or not asset_id:
                issues.append(_issue(path + '/asset_id', 'mesh needs a registered asset_id', identity))
            elif settings is not None and not (settings.get('mesh_assets') or {}).get(asset_id):
                issues.append(_issue(path + '/asset_id',
                    f'Mesh {asset_id!r} requires its registered mesh_assets binding or persistent USD import', identity))
        elif kind == 'generated':
            issues.append(_issue(path + '/kind',
                'Generated assets require persistent USD import to preserve authored materials', identity))
        elif kind == 'native':
            continue  # Already reported by native_reference_issues.
        elif kind in ASSETS:
            issues.append(_issue(path + '/kind',
                f'Native catalog asset {kind!r} requires persistent scene import', identity))
        else:
            issues.append(_issue(path + '/kind', f'unsupported geometry kind {kind!r}', identity))
    for index, material in enumerate(_records(program.get('materials'))):
        if not isinstance(material, dict):
            continue
        for key in sorted((set(material) - {'id', 'name', 'base_color'}) & APPEARANCE_FIELDS):
            issues.append(_issue(f'/materials/{index}/{key}',
                f'isaacsim_rpc.v1 BodySpec has no material {key!r} mapping; only base_color '
                'is expressible in a shared snapshot'))
        _appearance_issues(material.get('appearance'), f'/materials/{index}/appearance',
                           None, issues)
    for index, camera in enumerate(_records(program.get('cameras'))):
        if isinstance(camera, dict) and camera.get('exposure'):
            issues.append(_issue(f'/cameras/{index}/exposure',
                'Camera exposure requires the authored USD camera on the persistent route'))
    environment = program.get('render_environment')
    if isinstance(environment, dict):
        if isinstance(environment.get('exposure'), (int, float)):
            issues.append(_issue('/render_environment/exposure',
                'isaacsim_rpc.v1 has no global exposure control; do not silently discard exposure'))
        spp = environment.get('samples_per_pixel', (settings or {}).get('samples_per_pixel', 32))
        if isinstance(spp, (int, float)) and spp < 1:
            issues.append(_issue('/render_environment/samples_per_pixel',
                'samples_per_pixel must be positive'))
    for index, light in enumerate(_records(program.get('lights'))):
        if not isinstance(light, dict) or light.get('enabled') is False:
            continue
        path = f'/lights/{index}'
        if light.get('kind') not in ('environment', 'area'):
            issues.append(_issue(path + '/kind', 'isaacsim_rpc.v1 maps only constant environment '
                                 'and rectangular area lights; other kinds have no LightingSpec'))
        for key in ('environment_id', 'temperature', 'cast_shadows'):
            if key in light:
                issues.append(_issue(path + '/' + key,
                                     f'isaacsim_rpc.v1 LightingSpec has no light {key} mapping'))
    return issues


# Combine all unsupported items into an exception preserving structured issues.
def _require_supported(issues):
    if issues:
        raise UnsupportedScene('\n'.join(row['path'] + ': ' + row['message'] for row in issues),
                               issues=issues)


# Uniformly reject unsupported scene declarations before entering collection.
def validate_capture_requirements(program, assets_root, settings):
    _require_supported(capture_requirement_issues(program, assets_root, settings))


def unified_service_error(message, *, path='', retry=False):
    issue = {'code': 'service_not_ready' if retry else 'service_contract_mismatch',
             'path': path, 'message': message, 'severity': 'error', 'blocking': True,
             'basis': 'SimulationService.Health', 'repair_owner': 'service_configuration_or_adapter',
             'retry_unchanged': retry}
    return UnsupportedScene(message, issues=[issue])
