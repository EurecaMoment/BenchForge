"""Asset representation guidance and deterministic scene-structure checks."""
import json
import math
import re

from capabilities import legacy_input as historic
from capabilities.scene_authoring.geometry.parts import part_bounds


PROXY_KINDS = {'box', 'sphere', 'cylinder', 'container', 'bin', 'composite'}

_STRUCTURE_ID = re.compile(
    r'^(?:floor|ground|wall|ceiling|roof|foundation|terrain|pavement|asphalt|road|'
    r'beam|column|pillar|stair|staircase|ramp|retaining_wall|door_frame|window_frame|'
    r'door_opening|window_opening|facade|building_shell|bay_line)(?:_|$)', re.I)
_STRUCTURE_TEXT = re.compile(
    r'^\s*(?:(?:the|a|an|fixed|structural|architectural|concrete|brick|stone|'
    r'reinforced|interior|exterior)\s+)?'
    r'(?:building\s+(?:shell|facade|structure|exterior)|'
    r'floor\s+(?:slab|plane|surface|tile)|ground\s+(?:plane|surface)|walls?|'
    r'ceiling|roof|foundation|terrain|pavement|asphalt|road|beam|column|pillar|'
    r'stairs?|staircase|ramp|retaining wall|door\s+(?:frame|opening)|'
    r'window\s+(?:frame|opening)|facade|curb)\b|'
    f'^\\s*(?:{historic.floor}|{historic.ground}|{historic.wall_structure}|{historic.wall}|{historic.partition}|{historic.ceiling}|{historic.ceiling_short}|{historic.canopy}|{historic.roof}|{historic.roof_surface}|{historic.foundation}|{historic.base}|{historic.load_beam}|{historic.beam}|'
    f'{historic.post}|{historic.bearing_column}|{historic.bearing_wall}|{historic.stairs}|{historic.steps}|{historic.ramp}|{historic.road}|{historic.pavement}|{historic.terrain}|{historic.retaining_wall}|{historic.doorway}|{historic.window_opening}|{historic.door_frame}|{historic.window_frame}|{historic.facade}|{historic.building_shell}|{historic.curb})', re.I)
_NONSTRUCTURAL_MOUNTED_OBJECT = re.compile(
    r'wall[- ]?(?:lamp|light|art|clock|shelf|cabinet|mounted tv)|ceiling[- ]?(?:lamp|light|fan)|'
    f'floor[- ]?(?:lamp|mat|rug)|road[- ]?sign|{historic.wall_light}|{historic.mounted_light}|{historic.wall_decor}|{historic.pendant}|{historic.floor_lamp}|'
    f'{historic.carpet}|{historic.mat}|{historic.road_sign}|{historic.traffic_sign}', re.I)


GUIDANCE = '''
Asset representation policy:
- Reuse suitable assets for existing scenes. For new scenes reconstruct recognizable standalone instances from their own sketch crops with FastTrellis first. Use authored geometry for fixed structure and the specialized representation required by any explicitly tested function. Verify identity and function in the actual capture.
- For image-led scenes, benchforge_layout can return initial positions, dimensions, masks and registered mesh IDs. Adjust the estimates against the actual supports, geometry and clearances when authoring the SceneProgram.
- Author exact geometry where the scene requires precise dimensions or openings. For moving robots, select a compatible Isaac Sim articulated asset from the live catalog or upload a supported model. Verify its joints, drives and requested behavior from native evidence.
- Only require specialist geometry or materials when the task explicitly depends on optical behavior, flexible deformation, or another property the generated mesh cannot provide. A visual approximation of glass, a cable, or a flexible part may still use FastTrellis when those properties are not evaluated.
- Use articulation_required, kinematics_required, optical_accuracy_required, or flexible_deformation_required only for the corresponding explicit task requirement.
- Use declared mass and supported colliders for dynamic rigid bodies. Verify actual contact and support independently of how an asset was created.
'''.strip()


def is_structural_geometry(obj):
    """Recognize large static building geometry without classifying mounted props."""
    size = obj.get('size', [])
    if (obj.get('dynamic') is not False or len(size) != 3 or
            min(size) > 0.6 or max(size) < 1.0):
        return False
    tags = {str(tag).lower() for tag in obj.get('tags', [])}
    if tags.intersection({'architectural_structure', 'building_shell', 'native_structure'}):
        return True
    text = ' '.join((str(obj.get('id', '')), str(obj.get('label', '')), *map(str, obj.get('tags', []))))
    if _NONSTRUCTURAL_MOUNTED_OBJECT.search(text):
        return False
    if _STRUCTURE_ID.match(str(obj.get('id', ''))):
        return True
    labels = (obj.get('label', ''), *obj.get('tags', []))
    return any(_STRUCTURE_TEXT.match(re.sub(r'[_-]+', ' ', str(value)).strip())
               for value in labels)


def native_asset_requirement(obj):
    """Return the declared specialist need that makes image reconstruction unsuitable."""
    tags = {str(tag).lower() for tag in obj.get('tags', [])}
    requirements = {
        'articulation_required': 'jointed or articulated function',
        'kinematics_required': 'measurable kinematics or controlled motion',
        'optical_accuracy_required': 'verified optical material behavior',
        'flexible_deformation_required': 'flexible or deformable geometry',
    }
    return next((reason for tag, reason in requirements.items() if tag in tags), None)


def layout_native_reason(label, *, requires_articulation=False):
    """Return why an image-layout object should bypass TRELLIS, if necessary."""
    if requires_articulation:
        return 'the requested function needs an articulated or controlled body'
    text = str(label or '')
    if _NONSTRUCTURAL_MOUNTED_OBJECT.search(text):
        return None
    normalized = re.sub(r'[_-]+', ' ', text).strip()
    normalized = re.sub(r'^(?:the|a|an)\s+', '', normalized, flags=re.I)
    if normalized.casefold() in {'floor', 'ground', 'baseboard', 'skirting board', 'Flooring', 'Ground', 'Baseboard'} or _STRUCTURE_TEXT.match(normalized):
        return 'fixed architectural geometry needs authored dimensions and openings'
    return None


# Classify by limited native exceptions; always prioritize FastTrellis for standard visible objects.
def layout_representation(item):
    """Choose native only for authored structure or explicitly articulated function."""
    if re.fullmatch(f'(?:sky|open sky|clouds?|sky and clouds|{historic.sky}|{historic.cloud_layer}|{historic.clouds})', item.get('label', '').strip(), re.I):
        return 'environment', 'sky and clouds belong to the lighting and background'
    reason = layout_native_reason(
        item.get('label'), requires_articulation=item.get('requires_articulation', False))
    if reason:
        return 'native', reason
    if item.get('representation') == 'native':
        return 'trellis', 'ordinary visible objects default to FastTrellis'
    return 'trellis', None


def registered_mesh_status(root, asset_id):
    """Read the registered identity from the same access scope as its geometry."""
    from capabilities.asset_generation.asset_access import registered_asset_path
    from service_access.access_scope import current_access

    try:
        path = registered_asset_path(root, asset_id, access=current_access())
        asset = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if isinstance(asset, dict) and asset.get('asset_id') == asset_id:
        return asset.get('status')
    return None


_VESSEL_LABEL = re.compile(f'\\b(?:basin|bird bath|bowl|cup|trough)\\b|{historic.basin}|{historic.bowl}|{historic.sink}|{historic.cup}', re.I)
_VESSEL_FUNCTION = re.compile(
    r'\b(?:hold|holds|holding|contain|contains|containing|retain|retains)\s+'
    r'(?:shallow\s+)?(?:water|liquid)\b|'
    r'\b(?:water|liquid)\s+(?:visible\s+)?(?:inside|within|in the basin|on (?:the )?(?:dish|disk))\b|'
    f'(?:{historic.basin}|{historic.bowl}|{historic.trough}|{historic.plate})(?:{historic.inside}|{historic.in_middle}|{historic.within})(?:{historic.has_item}|{historic.visible})?(?:{historic.shallow})?{historic.water}|(?:{historic.can}|{historic.may}){historic.hold_water}', re.I)


# Prove that a construction lacks a concave basin opening only if the part lies entirely within the same horizontal solid disk.
def _solid_basin_top(parts):
    profiles = []
    for part in parts:
        lo, hi = part_bounds(part)
        horizontal = not any(part.get('rotation_deg_xyz', [0, 0, 0])[:2])
        if horizontal and part['shape'] in {'cylinder', 'sphere'}:
            radius = max(part['size'][:2]) / 2
        else:
            radius = math.hypot((hi[0] - lo[0]) / 2, (hi[1] - lo[1]) / 2)
        profiles.append((part['offset'][:2], hi[2], radius, horizontal))
    tolerance = 1e-8
    for index, (center, top, radius, horizontal) in enumerate(profiles):
        part = parts[index]
        if (horizontal and part['shape'] == 'cylinder'
                and abs(part['size'][0] - part['size'][1]) <= tolerance
                and all(other_top <= top + tolerance
                        and math.dist(center, other_center) + other_radius <= radius + tolerance
                        for other_center, other_top, other_radius, _ in profiles)):
            return index, top, 2 * radius
    return None


# Locate geometric substitutes for subject assets from frozen designs, reference crops, and the last live capture procedure.
def check_reference_asset_substitutions(objects, indexes, brief, reference_estimate, diagnostics,
                                        *, simplified=(), previous_program=None, accepted_source=None, enforce=False):
    """Require a mesh or retained evidence for a documented prop reconstruction."""
    if not brief:
        return
    roles = {row['object_id']: row for row in brief['object_roles']}
    reference_estimate = reference_estimate or {}
    reference_rows = {row['object_id']: row for row in reference_estimate.get('objects', [])
                      if row.get('representation') == 'trellis' and row.get('object_id')}
    rows_by_asset = {}
    for row in reference_rows.values():
        if asset_id := row.get('mesh_asset_id'):
            rows_by_asset.setdefault(asset_id, []).append(row)
    draft = (reference_estimate.get('scene_program_draft') or {}).get('objects', [])
    draft_by_id = {obj['id']: obj for obj in draft if obj.get('kind') == 'mesh'}
    previous_objects = {obj['id']: obj for obj in (previous_program or {}).get('objects', [])}
    accepted_objects, accepted_brief = accepted_source or ({}, {})
    same_requirements = all(brief.get(key) == accepted_brief.get(key) for key in
                            ('hard_requirements', 'requirement_stages', 'relations', 'object_roles'))
    simplified = set(simplified)
    attachments = {obj.get('support') for obj in objects}
    for obj in objects:
        metadata = obj.get('metadata')
        mount = metadata.get('spatial_attachment') if isinstance(metadata, dict) else None
        if isinstance(mount, dict) and isinstance(mount.get('target'), str):
            attachments.add(mount['target'])
    vessel_relations = {}
    for index, row in enumerate(brief.get('relations', [])):
        if _VESSEL_FUNCTION.search(row.get('description') or ''):
            vessel_relations.setdefault(row['source'], []).append(index)
    if reference_rows:
        diagnostics.checked.append({'check': 'trellis_reference_assets', 'path': '/objects'})
    for obj in objects:
        key = obj['id']
        if (obj['kind'] not in PROXY_KINDS or key in simplified or is_structural_geometry(obj)
                or native_asset_requirement(obj)):
            continue
        metadata = obj.get('metadata')
        reference_id = metadata.get('reference_object_id', key) if isinstance(metadata, dict) else key
        if not isinstance(reference_id, str):
            continue
        role = roles.get(key) or roles.get(reference_id)
        if not role or role.get('representation') in {'native_asset', 'articulated_robot'}:
            continue
        row = reference_rows.get(reference_id)
        basis = 'reference_layout'
        previous = previous_objects.get(key, {})
        prior_asset = previous.get('asset_id') if previous.get('kind') == 'mesh' else None
        prior_rows = rows_by_asset.get(prior_asset, [])
        if len(prior_rows) == 1 and (not row or not row.get('mesh_asset_id')):
            row = prior_rows[0]
            basis = 'previous_program_and_reference_layout'
        vessel_label = obj.get('label') or key.replace('_', ' ')
        function_declared = vessel_relations.get(key) or _VESSEL_FUNCTION.search(role.get('role') or '')
        solid_top = None
        if (obj['kind'] == 'composite' and function_declared and _VESSEL_LABEL.search(vessel_label)
                and key not in attachments):
            diagnostics.checked.append({'check': 'functional_basin_opening', 'path': f'/objects/{indexes[key]}/parts'})
            solid_top = _solid_basin_top(obj['parts'])
        if solid_top is not None:
            part_index, top_z_m, diameter_m = solid_top
            diagnostics.add('functional_basin_blocked_by_solid_geometry',
                f'/objects/{indexes[key]}/parts/{part_index}',
                'A solid disk forms the entire top of this prop. Its parts leave no basin opening '
                'for the water required by the saved scene brief. Provide an open basin with a real rim '
                'and interior, or a suitable registered mesh, before capture.',
                basis='saved_scene_brief_and_authored_parts', object_ids=[key],
                source_asset_id=(row or {}).get('mesh_asset_id'), relation_indices=vessel_relations.get(key, []),
                top_z_local_m=top_z_m, solid_top_diameter_m=diameter_m)
            continue
        if (not row and not prior_asset) or (row and layout_native_reason(row.get('label'))):
            continue
        if same_requirements and accepted_objects.get(key) == obj:
            diagnostics.checked.append({'check': 'accepted_geometry_replacement',
                                        'path': f'/objects/{indexes[key]}/kind', 'object_ids': [key]})
            continue
        if not row:
            row = {'object_id': reference_id}
            basis = 'previous_program'
        evidence = {'reference_object_id': row['object_id'], 'placed_kind': obj['kind']}
        if asset_id := row.get('mesh_asset_id') or prior_asset:
            evidence['registered_asset_id'] = asset_id
            fit = row.get('trellis_fit') or {}
            if size := fit.get('normalized_mesh_size_m'):
                evidence['reference_mesh_size_m'] = size
            draft_obj = draft_by_id.get(row['object_id'], {})
            if draft_obj.get('asset_id') == asset_id and 'size' in draft_obj:
                evidence['reference_draft_size_m'] = draft_obj['size']
            code = 'trellis_proxy_substitution'
            message = (f'This planned prop uses {obj["kind"]} instead of registered mesh {asset_id}. '
                       'Keep the registered mesh if suitable. If it has a concrete defect, use a suitable '
                       'replacement mesh or submit this prop as kind=generated for reconstruction. '
                       'A geometry replacement needs previously accepted evidence for this object and the same requirements.')
        else:
            code = 'trellis_reconstruction_unresolved'
            evidence['reconstruction_status'] = row.get('reconstruction_status') or 'unregistered'
            if detail := row.get('reconstruction_error'):
                evidence['reconstruction_error'] = detail
            message = (f'This planned prop uses {obj["kind"]} and its reference crop has no registered '
                       'TRELLIS mesh. Reuse a suitable registered mesh or submit this prop as kind=generated '
                       'for reconstruction. A geometry replacement needs previously accepted evidence '
                       'for this object and the same requirements.')
        diagnostics.add(code, f'/objects/{indexes[key]}/kind', message, basis=basis,
                        severity='error' if enforce else 'warning', object_ids=[key], **evidence)
