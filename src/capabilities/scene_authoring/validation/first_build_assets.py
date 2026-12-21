"""Verify the production route for procedural surfaces and complex reference objects."""
import json

from capabilities.asset_generation.asset_access import registered_asset_path
from capabilities.scene_authoring.task_scene_builder import COMPLEX_ASSET_FEATURES, requires_detailed_surface
from capabilities.scene_authoring.validation.policy import structure

CURVED_FEATURES = {'curved_profile', 'rounded_edges', 'swept_part', 'open_shell'}
FEATURES = CURVED_FEATURES | COMPLEX_ASSET_FEATURES | {'planar', 'analytic_primitive', 'mechanism'}


def trellis_registration(root, asset_id, **access):
    """Check service-owned provenance, independent of the author's route label."""
    try:
        if access.get('access') is not None:
            # Shared publication masks private source metadata. Authorize the
            # asset version first, then read its service-owned provenance.
            public = json.loads(registered_asset_path(root, asset_id, **access).read_text(encoding='utf-8'))
            if public.get('asset_id') != asset_id:
                return False
        record = json.loads(registered_asset_path(root, asset_id).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return record.get('status') == 'generated' and any(
        isinstance(source, str) and 'trellis' in source.casefold()
        for source in record.get('source', []))


def inspect_asset_design(root, program, manifest, *, access=None, engine=None):
    imports = {row['object_id']: row for row in manifest.get('mesh_imports', [])}
    result = []
    for obj in program['objects']:
        identity = obj['id']
        if structure(obj) or obj.get('kind') == 'native':
            continue
        metadata = obj.get('metadata', {})
        if metadata.get('structural') is True and any(
                identity in room.get('geometry', {}).get('object_ids', []) for room in program.get('rooms', [])):
            continue
        design = metadata.get('asset_design')
        description = metadata.get('reference_description')
        if not isinstance(design, dict) or not isinstance(description, str) or not description.strip():
            result.append({'object_id': identity, 'code': 'asset_design_missing',
                           'message': 'Set object.metadata.reference_description to the visual description and '
                                      'object.metadata.asset_design to a dictionary with route and features.'})
            continue
        route, features = design.get('route'), design.get('features')
        if (route not in {'procedural', 'registered', 'trellis'} or not isinstance(features, list)
                or not features or any(not isinstance(feature, str) or feature not in FEATURES for feature in features)):
            result.append({'object_id': identity, 'code': 'asset_design_invalid',
                           'message': 'Set metadata.asset_design.route to procedural, registered or trellis, '
                                      'and metadata.asset_design.features to a nonempty list drawn from: '
                                      + ', '.join(sorted(FEATURES))})
            continue
        features = set(features)
        imported = imports.get(identity, {})
        registered = imported.get('asset_id')
        complex_shape = requires_detailed_surface(obj)
        if route in {'registered', 'trellis'}:
            if not registered:
                result.append({'object_id': identity, 'code': 'first_build_asset_unbound',
                               'message': 'Bind the registered GLB to the original object ID before first render.'})
            elif route == 'trellis' and not trellis_registration(root, registered, access=access, engine=engine):
                result.append({'object_id': identity, 'code': 'trellis_source_required',
                               'message': 'Use the procedural or registered route for assets from other sources.'})
        elif complex_shape and not (registered or imported.get('authored_surface')):
            result.append({'object_id': identity, 'code': 'complex_prop_requires_mesh',
                           'message': 'Bind detailed authored geometry or a matching registered GLB.'})
        elif features & CURVED_FEATURES and not imported.get('authored_surface'):
            result.append({'object_id': identity, 'code': 'curve_surface_missing',
                           'message': 'Bind a revolved profile with bind_revolved_profile or a custom surface with bind_pbr_mesh. '
                                       'For an exact registered curved GLB, use route=registered and bind_pbr_glb.'})
    return result
