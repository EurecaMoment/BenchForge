"""Revision-local dependency invalidation for geometry and native capture."""
from collections import defaultdict, deque
from pathlib import Path
import json



def read_record(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def file_version(file):
    stat = Path(file).stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ino]


def mesh_versions(root, program):
    """Version only source meshes and their metadata, without loading vertices."""
    from capabilities.asset_generation.mesh_storage import mesh_path

    assets = Path(root) / 'generated_assets'
    result = {}
    for obj in program.get('objects', []):
        asset = obj.get('asset_id') if obj.get('kind') == 'mesh' else obj.get('metadata', {}).get('procedural_surface_asset')
        if not isinstance(asset, str) or not asset or asset in result:
            continue
        try:
            folder = assets / asset
            mesh = mesh_path(folder)
            if not mesh.resolve().is_relative_to(assets.resolve()):
                continue
            paths = [mesh, folder / 'asset.json']
            result[asset] = {str(path): file_version(path) for path in paths if path.is_file()}
            if str(mesh) not in result[asset]:
                result.pop(asset)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def revision_changes(previous, current, previous_meshes=None, current_meshes=None, *, brief=None):
    """Invalidate changed IDs and their downstream support/mount dependencies."""
    previous_meshes = previous_meshes or {}
    current_meshes = current_meshes or {}
    before = {obj['id']: obj for obj in previous.get('objects', [])}
    after = {obj['id']: obj for obj in current.get('objects', [])}
    dirty = set()
    for oid in before.keys() | after.keys():
        obj = after.get(oid)
        if before.get(oid) != obj:
            dirty.add(oid)
        elif obj and (obj.get('kind') == 'mesh' or obj.get('metadata', {}).get('procedural_surface_asset')):
            asset = obj.get('asset_id') or obj.get('metadata', {}).get('procedural_surface_asset')
            if not isinstance(asset, str) or not current_meshes.get(asset) or current_meshes[asset] != previous_meshes.get(asset):
                dirty.add(oid)
        elif obj and obj.get('kind') in {'native', 'generated'}:
            dirty.add(oid)
    children = defaultdict(set)
    for objects in (before, after):
        for oid, obj in objects.items():
            support = obj.get('support')
            if isinstance(support, str):
                children[support].add(oid)
            metadata = obj.get('metadata')
            mount = metadata.get('spatial_attachment') if isinstance(metadata, dict) else None
            if isinstance(mount, dict) and isinstance(mount.get('target'), str):
                children[mount['target']].add(oid)
    descendants = set(dirty)
    pending = deque(dirty)
    while pending:
        for child in children[pending.popleft()]:
            if child not in descendants:
                descendants.add(child)
                pending.append(child)
    scene_fields = sorted(key for key in previous.keys() | current.keys()
                          if key not in {'objects', 'cameras', 'provenance', 'title', 'scene_id'} and previous.get(key) != current.get(key))
    # Dynamic state and a changed scene can affect the entire simulation. Path tracing
    # includes indirect illumination, so a world edit also invalidates all views.
    dynamic = any(obj.get('dynamic') for obj in [*before.values(), *after.values()])
    world_changed = bool(descendants or scene_fields or list(before) != list(after))
    old_cameras = previous.get('cameras')
    new_cameras = current.get('cameras')
    old_cameras = old_cameras if isinstance(old_cameras, list) else []
    new_cameras = new_cameras if isinstance(new_cameras, list) else []
    dirty_views = [i for i, camera in enumerate(new_cameras)
                   if world_changed or dynamic or i >= len(old_cameras) or old_cameras[i] != camera]
    affected_relations = [i for i, row in enumerate((brief or {}).get('relations', []))
                          if {row.get('source'), row.get('target')} & descendants
                          or dynamic or scene_fields]
    return {'changed_objects': sorted(dirty), 'affected_objects': sorted(descendants),
            'affected_relations': affected_relations, 'affected_views': dirty_views,
            'scene_fields': scene_fields, 'dynamic_state': dynamic, 'world_changed': world_changed}


def prior_geometry(root, program, prior, *, brief=None, policy=None):
    """Read a prior admitted preview only when the receipt still binds its inputs."""
    versions = mesh_versions(root, program)
    old_program = read_record(Path(prior) / 'program.json') if prior else {}
    admission = read_record(Path(prior) / 'scene_admission.json') if prior else {}
    old_preview = admission.get('geometry_preview') or {}
    checkpoint = admission.get('geometry_checkpoint') or {}
    delta = revision_changes(old_program, program, checkpoint.get('mesh_versions'), versions, brief=brief)
    cached = {}
    if (old_program and checkpoint.get('schema') == 'benchforge.geometry-checkpoint/v1'
            and checkpoint.get('policy') == policy
            and checkpoint.get('objects') == old_program.get('objects')
            and old_preview.get('schema') == 'benchforge.geometry_preview/v1'):
        affected = set(delta['affected_objects'])
        cached = {row['object_id']: row for row in old_preview.get('objects', [])
                  if row['object_id'] not in affected and not row.get('unavailable')
                  and row.get('initial_world_bounds_m') is not None}
    checkpoint = {'schema': 'benchforge.geometry-checkpoint/v1', 'mesh_versions': versions,
                  'objects': program.get('objects', []), 'policy': policy, 'delta': delta}
    warnings = [row for row in old_preview.get('warnings', []) if row['object_id'] in cached]
    return cached, warnings, checkpoint, admission
