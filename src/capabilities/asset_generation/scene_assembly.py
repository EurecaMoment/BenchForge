"""Assemble SceneProgram candidates from frozen theme layouts and registered meshes."""
from copy import deepcopy
import json
import math
import re

from capabilities.asset_generation.task_layout import _evaluate, _render
from capabilities.scene_authoring.catalog.themes import scene_themes
from capabilities.scene_authoring.contracts.layout_identity import _layout_geometry
from capabilities.scene_authoring.validation.clearance import _minimum_clearance
from capabilities.scene_authoring.validation.policy import structure
from capabilities.scene_authoring.validation.program import validate_program
from service_access.access_scope import access_context
from service_access.progress import record_progress
from service_access.resource_files import owned_resource_version
from service_access.request_context import check_cancelled
from storage.files import write_json


_ID = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
_ASSET = re.compile(r'asset_[a-f0-9]{16}')
_CONSTRAINT_TYPES = {
    'visible', 'supported_by', 'left_of', 'right_of', 'above', 'below',
    'in_front_of', 'behind', 'near', 'clearance', 'trajectory', 'connected_by_path',
}
_MAX_TEMPLATES = 32
_PREVIEW_SIZE = (640, 640)


def validate_assembly_layout(spec):
    fields = {'mode', 'theme_id', 'template_ids', 'templates', 'asset_bindings', 'candidate_count'}
    if set(spec) - fields:
        raise ValueError('assemble layout accepts theme_id, template_ids, templates, asset_bindings and candidate_count')
    if 'theme_id' in spec and (not isinstance(spec['theme_id'], str) or not spec['theme_id'].strip()):
        raise ValueError('assemble theme_id must identify a scene theme')
    count = spec.get('candidate_count', 1)
    if type(count) is not int or not 1 <= count <= _MAX_TEMPLATES:
        raise ValueError(f'assemble candidate_count must be 1..{_MAX_TEMPLATES}')
    selected = spec.get('template_ids', [])
    if (not isinstance(selected, list) or len(selected) > _MAX_TEMPLATES
            or not all(isinstance(key, str) and _ID.fullmatch(key) for key in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError('assemble template_ids must be unique template identifiers')
    _asset_bindings(spec.get('asset_bindings', []))
    if 'templates' in spec:
        _templates(spec['templates'])
    return spec


def _asset_bindings(rows):
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError('asset_bindings must be an array of at most 256 registered mesh roles')
    bindings = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'role', 'asset_id'}:
            raise ValueError('each asset binding needs role and asset_id')
        role, asset_id = row['role'], row['asset_id']
        if not isinstance(role, str) or not _ID.fullmatch(role) or role in bindings:
            raise ValueError('asset binding roles must be unique identifiers')
        if not isinstance(asset_id, str) or not _ASSET.fullmatch(asset_id):
            raise ValueError(f'asset role {role} needs a registered mesh asset ID')
        bindings[role] = asset_id
    return bindings


def _templates(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_TEMPLATES:
        raise ValueError(f'assemble needs 1..{_MAX_TEMPLATES} templates in layout.templates or the workspace theme')
    templates = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {'id', 'program', 'constraints', 'trajectories'}
                or not isinstance(row.get('id'), str) or not _ID.fullmatch(row['id'])
                or not isinstance(row.get('program'), dict)):
            raise ValueError('assemble template needs an id and SceneProgram, with optional constraints and trajectories')
        if row['id'] in templates:
            raise ValueError(f"duplicate assemble template {row['id']}")
        templates[row['id']] = row
    return templates


def freeze_assembly(intent):
    """Resolve the catalog and declarative templates before the task is queued."""
    spec = intent['layout']
    scene_design = intent.get('scene_design') or {}
    if not scene_design:
        raise ValueError('Production CPU assembly needs a reviewed S1 scene design')
    planned = scene_design.get('theme_ids', [])
    theme_id = spec.get('theme_id') or (planned[0] if len(planned) == 1 else None)
    if not theme_id:
        raise ValueError('assemble needs theme_id when S1 does not select a single theme')
    if planned and theme_id not in planned:
        raise ValueError('assemble theme_id is outside the saved S1 design themes')
    theme = scene_themes().get(theme_id)
    if theme is None:
        raise ValueError(f'unknown scene theme {theme_id}')
    layout = theme.get('layout') or {}
    if not isinstance(layout, dict):
        raise ValueError('scene theme layout must be an object')
    templates = _templates(spec.get('templates', layout.get('templates', [])))
    selected = spec.get('template_ids') or list(templates)
    if missing := set(selected) - templates.keys():
        raise ValueError(f'unknown assemble templates: {sorted(missing)}')
    return {
        'theme_id': theme_id,
        'theme_name': theme['name'],
        'state_key': scene_design.get('state_key'),
        'candidate_count': spec.get('candidate_count', 1),
        'templates': [templates[template_id] for template_id in selected],
        'asset_bindings': {**_asset_bindings(layout.get('asset_bindings', [])),
                           **_asset_bindings(spec.get('asset_bindings', []))},
        'capability_targets': theme.get('capability_targets', []),
    }


def _program(template, bindings, intent):
    program = deepcopy(template['program'])
    program.setdefault('schema', 'benchforge.scene/v2')
    program.setdefault('scene_id', template['id'])
    program.setdefault('title', intent['name'])
    program.setdefault('assumptions', [])
    scene_design = intent.get('scene_design') or {}
    if scene_design:
        sources = program.setdefault('provenance', {}).setdefault('sources', [])
        if scene_design['source'] not in sources:
            sources.append(scene_design['source'])
    for obj in program['objects']:
        role = obj.pop('asset_role', None)
        if role is not None:
            if role not in bindings:
                raise ValueError(f'{obj["id"]}: unbound registered mesh role {role}')
            if obj.get('kind', 'mesh') != 'mesh' or 'asset_id' in obj:
                raise ValueError(f'{obj["id"]}: asset_role must be the sole mesh source')
            obj.update(kind='mesh', asset_id=bindings[role])
        if obj.get('kind') == 'generated':
            raise ValueError(f'{obj["id"]}: register the mesh before CPU assembly')
    validate_program(program)
    return program


def _constraints(template, scene_design, obj_ids):
    planned = scene_design.get('relations', [])
    constraints = deepcopy(template.get('constraints', []))
    if not isinstance(constraints, list):
        raise ValueError('assemble constraints must be an array')
    for row in planned:
        kind, source, target = row['type'], row['source'], row['target']
        constraint = {'type': kind, 'source': source, 'target': target}
        if kind == 'supported_by':
            constraints.append(constraint)
        elif kind == 'clearance':
            minimum, _ = _minimum_clearance(row)
            if minimum is not None:
                constraints.append({**constraint, 'min_m': minimum})
        elif kind == 'near' and 'max_distance_m' in row:
            constraints.append({**constraint, 'max_m': row['max_distance_m']})
    for row in constraints:
        if not isinstance(row, dict) or row.get('type') not in _CONSTRAINT_TYPES:
            raise ValueError(f'unknown CPU assembly constraint: {row!r}')
        for field in ('min_m', 'max_m', 'endpoint_tolerance_m', 'min_fraction'):
            if field in row and (type(row[field]) not in (int, float)
                                 or not math.isfinite(row[field]) or row[field] < 0
                                 or field == 'min_fraction' and row[field] > 1):
                raise ValueError(f'assemble constraint {field} needs a finite in-range value')
        if row['type'] in {'trajectory', 'connected_by_path'}:
            if not isinstance(row.get('trajectory_id'), str) or not row['trajectory_id']:
                raise ValueError('trajectory checks require trajectory_id')
            if row['type'] == 'connected_by_path' and any(
                row.get(field) not in obj_ids for field in ('from_object', 'to_object')
            ):
                raise ValueError('connected_by_path endpoints must be declared objects')
            excluded = row.get('exclude_objects', [])
            if not isinstance(excluded, list) or any(identity not in obj_ids for identity in excluded):
                raise ValueError('trajectory exclude_objects must reference declared objects')
        elif row.get('source') not in obj_ids or (
            row['type'] not in {'visible', 'supported_by'} and row.get('target') not in obj_ids
            or row['type'] == 'supported_by' and row.get('target') not in obj_ids | {'ground'}
        ):
            raise ValueError('assemble constraint must reference declared objects')
    return list({json.dumps(row, sort_keys=True): row for row in constraints}.values())


def _candidate(template, assembly, intent, inspect):
    program = _program(template, assembly['asset_bindings'], intent)
    scene_design = intent.get('scene_design') or {}
    objects = {obj['id']: obj for obj in program['objects']}
    required = {role['object_id'] for role in scene_design.get('object_roles', [])}
    if missing := required - objects.keys():
        raise ValueError(f'assemble template is missing S1 object roles: {sorted(missing)}')
    constraints = _constraints(template, scene_design, set(objects))
    report = inspect(program)
    geometry = report['geometry_preview']
    rows = {row['object_id']: row for row in geometry['objects']}
    if any(not row.get('initial_world_bounds_m') for row in rows.values()):
        return {'template_id': template['id'], 'status': 'failed', 'issues': report['issues']}
    camera_ids = {camera.get('id') for camera in program['cameras']}
    if any(row.get('camera_id') not in camera_ids for row in constraints if 'camera_id' in row):
        raise ValueError('assemble constraint camera_id must name a declared camera')
    projections = []
    for index, camera in enumerate(program['cameras']):
        checks = [row for row in constraints if (row['camera_id'] == camera.get('id')
                  if 'camera_id' in row else index == 0)]
        required_visible = {row['source'] for row in checks if row['type'] == 'visible' and
                            row.get('min_fraction', .25) >= .25}
        checks.extend({'type': 'visible', 'source': identity}
                      for identity in camera.get('required_object_ids', []) if identity not in required_visible)
        checked = _evaluate(program, template, checks, _PREVIEW_SIZE, geometry=geometry, camera=camera)
        projections.append(checked)
    initial = projections[0]
    failures = []
    for row, checked in zip(program['cameras'], projections):
        failures.extend({**check, 'camera': row.get('id')} for check in checked['checks'] if not check['passed'])
    for identity, obj in objects.items():
        row = rows[identity]
        if structure(obj) or (obj.get('metadata') or {}).get('spatial_attachment'):
            continue
        support = obj['support']
        if support == 'ground':
            gap = abs(row['initial_geometry_bottom_z_m'])
        else:
            child, parent = row['initial_world_bounds_m'], rows[support]['initial_world_bounds_m']
            gap = max(abs(child['min'][2] - parent['max'][2]),
                      *(max(parent['min'][i] - child['max'][i], child['min'][i] - parent['max'][i]) for i in (0, 1)))
            if row.get('support_face_options'):
                gap = min((abs(face['geometry_bottom_gap_m']) for face in row['support_face_options']
                           if face['footprint_within_face']), default=math.inf)
        if gap > .03:
            failures.append({'constraint': {'type': 'supported_by', 'source': identity, 'target': support},
                             'passed': False, 'observed': gap if math.isfinite(gap) else None})
    overlaps = []
    for overlap in initial['overlaps']:
        left, right = (objects[key] for key in overlap['object_ids'])
        if structure(left) and structure(right):
            continue
        if any(((obj.get('metadata') or {}).get('spatial_attachment') or {}).get('target') == other['id']
               for obj, other in ((left, right), (right, left))):
            continue
        overlaps.append(overlap)
    if overlaps:
        failures.extend({'constraint': {'type': 'initial_bounds_overlap'}, 'passed': False, 'observed': row}
                        for row in overlaps)
    geometry_key, _ = _layout_geometry(program, {'entities': {
        identity: {'world_aabb': row['initial_world_bounds_m']} for identity, row in rows.items()
    }})
    return {'status': 'ready' if report['passed'] and not failures else 'failed',
            'template_id': template['id'], 'program': program, 'geometry': geometry_key,
            'checks': [check for checked in projections for check in checked['checks']],
            'failures': failures, 'issues': report['issues'], 'preview': initial}


def prepare_assembly(tools, intent, directory, stop):
    """Evaluate and persist distinct preflighted drafts using actual registered assets."""
    from capabilities.scene_authoring.validation.preflight import inspect_program

    assembly = intent['assembly']
    scene_design = intent.get('scene_design') or {}
    result_file = directory / 'layout_reference.json'
    if result_file.is_file():
        return json.loads(result_file.read_text(encoding='utf-8'))
    with access_context(tools.access):
        if owned_resource_version(scene_design['source']['path'], artifact_root=tools.root) != scene_design['plan_version']:
            raise ValueError('The saved S1 plan changed after this layout request was submitted')
    record_progress(directory, 'layout_reference', mode='assemble')
    authorized = set()

    def inspect(program):
        asset_ids = {obj['asset_id'] for obj in program['objects'] if obj.get('kind') == 'mesh'}
        for asset_id in sorted(asset_ids - authorized):
            tools.asset_path(asset_id)
            authorized.add(asset_id)
        with access_context(tools.access):
            return inspect_program(tools.root, program, execution_mode='production', allow_generated=False)

    accepted, rejected, signatures = [], [], {}
    for template in assembly['templates']:
        check_cancelled(stop, 'CPU scene assembly')
        try:
            row = _candidate(template, assembly, intent, inspect)
        except (ValueError, KeyError, TypeError, OSError, PermissionError) as error:
            rejected.append({'template_id': template['id'], 'reason': str(error)})
            continue
        if row['status'] != 'ready':
            rejected.append({key: row[key] for key in ('template_id', 'issues', 'failures') if key in row})
            continue
        key = json.dumps(row['geometry'], sort_keys=True)
        if row['geometry'] is None and assembly['candidate_count'] > 1:
            rejected.append({'template_id': template['id'], 'reason': 'batch templates need distinct declared or authored structure'})
        elif key in signatures:
            rejected.append({'template_id': template['id'], 'duplicate_of': signatures[key]})
        else:
            signatures[key] = row['template_id']
            accepted.append(row)
    shortfall = max(0, assembly['candidate_count'] - len(accepted))
    previews = accepted[:assembly['candidate_count']]
    files = []
    for index, row in enumerate(previews):
        name = 'scene_program_draft.json' if index == 0 else f'assembly_{index}_program.json'
        write_json(directory / name, row['program'])
        files.append({'template_id': row['template_id'], 'file': name, 'checks': row['checks']})
    evidence = {'schema': 'benchforge.cpu-scene-assembly/v1', 'theme_id': assembly['theme_id'],
                'theme_name': assembly['theme_name'], 'state_key': assembly['state_key'],
                'scene_requirements': scene_design.get('hard_requirements', []),
                'capability_targets': assembly['capability_targets'],
                'candidate_count': assembly['candidate_count'], 'candidates': files, 'rejected': rejected,
                'shortfall': shortfall, 'gt_source': False, 'simulator_capture': False}
    write_json(directory / 'scene_assembly.json', evidence)
    if shortfall:
        raise ValueError(f'CPU assembly found {len(accepted)} distinct feasible layouts; '
                         f"requested {assembly['candidate_count']}. Inspect scene_assembly.json.")
    check_cancelled(stop, 'CPU scene assembly publication')
    receipt = {'schema': 'benchforge_backend.layout-reference/v1', 'mode': 'assemble',
               'tool': 'cpu_scene_assembly', 'image': 'layout_reference.png', 'role': 'design_reference_only',
               'gt_source': False, 'metric_layout_verified': False,
               'scene_assembly': {'file': 'scene_assembly.json', 'theme_id': assembly['theme_id'], 'candidates': files},
               'scene_design': scene_design}
    first_receipt = None
    for index, row in enumerate(previews):
        variant = directory / 'assembly' / row['template_id'] if index else directory
        variant.mkdir(parents=True, exist_ok=True)
        _render(row['preview'], variant / 'layout_reference.png')
        asset_rows = [{'object_id': obj['id'], 'label': obj['label'], 'representation': 'registered_mesh',
                       'mesh_asset_id': obj['asset_id']} for obj in row['program']['objects'] if obj['kind'] == 'mesh']
        write_json(variant / 'layout_estimate.json', {
            'schema': 'benchforge.cpu-assembly-layout/v1', 'status': 'ready', 'objects': asset_rows,
            'scene_program_draft': row['program'], 'source': 'cpu_scene_assembly', 'gt_source': False,
        })
        candidate_receipt = {**receipt, 'assembly_candidate': row['template_id'],
                             'layout_estimate': {'file': 'layout_estimate.json', 'status': 'ready',
                                                 'objects': len(asset_rows), 'gt_source': False}}
        if index:
            write_json(variant / 'layout_reference.json', candidate_receipt)
        else:
            first_receipt = candidate_receipt
    write_json(result_file, first_receipt)
    return first_receipt
