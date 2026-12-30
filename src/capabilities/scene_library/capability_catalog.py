"""Project scene capabilities from accepted native observations and authored candidates."""

from capabilities.scene_library.inventory import PROFILE_SCHEMA, scene_inventory


_MEASURED_FIELDS = (
    'prim_path', 'world_transform', 'world_transform_convention', 'current_center',
    'world_aabb', 'size', 'dynamic', 'collision', 'geometry_parts',
)
_DECLARED_FIELDS = (
    'xy', 'base_z', 'yaw_deg', 'size', 'dynamic', 'support', 'material',
    'joints', 'parts', 'editable_state',
)


def scene_capabilities(program, evidence, acceptance):
    """Keep native measurements separate from geometry, pose and camera proposals."""
    entities = evidence.get('entities') or {}
    if isinstance(entities, list):
        entities = {entity['id']: entity for entity in entities if entity.get('id')}
    declared = {obj['id']: obj for obj in program.get('objects', []) if obj.get('id')}
    views, visibility = [], {}
    for frame in evidence.get('frames', []):
        identifier = frame.get('frame_id') or frame.get('view_id')
        if not identifier:
            continue
        observations = []
        for observation in frame.get('objects', []):
            object_id = observation.get('object_id')
            if not object_id or observation.get('valid_for_question_generation') is not True:
                continue
            visibility.setdefault(object_id, []).append(identifier)
            observations.append({key: observation[key] for key in (
                'object_id', 'bbox_2d', 'mask', 'depth_z_median', 'confidence',
            ) if key in observation})
        views.append({
            'view_id': identifier, 'image': frame.get('image'),
            'image_size': frame.get('image_size'), 'camera': frame.get('camera'),
            'step_id': frame.get('step_id'), 'timestamp_sim': frame.get('timestamp_sim'),
            'object_ids': [observation['object_id'] for observation in observations],
            'observations': observations,
            'channels': [channel for channel, field in (
                ('rgb', 'image'), ('depth', 'depth_kind'),
                ('instance', 'instance_info'), ('semantic', 'semantic_info'),
            ) if frame.get(field)],
            'annotation': {key: frame[key] for key in (
                'depth_kind', 'depth_unit', 'instance_info', 'semantic_info', 'annotation_backend',
            ) if key in frame},
            'evidence_files': [name for name in acceptance.get('evidence_versions', {})
                               if name.startswith('capture/' + identifier + '.')],
        })
    objects = []
    for object_id in sorted(declared.keys() | entities.keys()):
        obj, entity = declared.get(object_id, {}), entities.get(object_id, {})
        objects.append({
            'object_id': object_id, 'label': entity.get('label') or obj.get('label') or object_id,
            'kind': entity.get('kind') or obj.get('kind'), 'asset_id': obj.get('asset_id'),
            'verified': {key: entity[key] for key in _MEASURED_FIELDS if key in entity},
            'declared': {key: obj[key] for key in _DECLARED_FIELDS if key in obj},
            'visible_in': visibility.get(object_id, []),
        })
    observed = {view['view_id'] for view in views}
    inventory = acceptance.get('inventory') or {}
    if inventory.get('schema') != PROFILE_SCHEMA:
        inventory = scene_inventory(program, evidence, acceptance)
    return {
        'schema': 'benchforge.scene-capabilities/v1', 'scene_id': program.get('scene_id'),
        'inventory': inventory,
        'truth_domain': evidence.get('truth_domain'), 'objects': objects, 'views': views,
        'physics': evidence.get('physics') or {},
        'relations': acceptance.get('native_relation_checks') or [],
        'asset_dependencies': evidence.get('asset_dependencies') or [],
        'interaction': evidence.get('interaction') or {},
        'candidates': {
            'cameras': [camera for camera in program.get('cameras', []) if camera.get('id') not in observed],
            'relations': (acceptance.get('scene_brief') or {}).get('relations', []),
            'editable_state': program.get('editable_state') or {},
        },
        'acceptance': {'passed': acceptance.get('passed') is True,
                       'enforced': acceptance.get('enforced') is True},
    }



def scene_asset_versions(artifact_root, program, acceptance, owner, engine):
    """Pin unambiguous published versions to the exact meshes frozen by service acceptance."""
    from pathlib import Path
    from sqlalchemy import select
    from database.schema import asset_versions
    from storage.shared_assets import resolve_asset_version

    asset_ids = {obj['asset_id'] for obj in program.get('objects', []) if obj.get('asset_id')}
    if not asset_ids:
        return {}
    with engine.connect() as connection:
        versions = connection.execute(select(asset_versions.c.asset_id, asset_versions.c.asset_version_id).where(
            asset_versions.c.asset_id.in_(asset_ids))).all()
    identities = {}
    for asset_id, version_id in versions:
        identities.setdefault(asset_id, []).append(version_id)
    bound = {}
    frozen = acceptance.get('mesh_versions') or {}
    for asset_id in sorted(asset_ids):
        folder = Path(artifact_root).resolve() / 'generated_assets' / asset_id
        sources = [(Path(name), version) for name, version in frozen.items()
                   if Path(name).parent == folder and Path(name).name in ('asset.glb', 'mesh.json')]
        candidates = identities.get(asset_id, [])
        if len(candidates) != 1 or len(sources) != 1:
            bound[asset_id] = {'status': 'unresolved',
                               'reason': 'asset_version_or_frozen_source_is_ambiguous'}
            continue
        source, version = sources[0]
        try:
            stat = source.stat()
            if list(version[:2]) != [stat.st_size, stat.st_mtime_ns]:
                raise ValueError('Frozen mesh file changed after acceptance')
            row = resolve_asset_version(engine, owner.scope, asset_id, asset_version_id=candidates[0])
            payload = next(item for item in row['manifest'] if item['path'] == source.name)
            if payload['bytes'] != stat.st_size:
                raise ValueError('Frozen mesh does not match its publication')
            bound[asset_id] = {'status': 'bound', 'asset_version_id': row['asset_version_id'],
                               'content_hash': row['content_hash'], 'source_file': str(source),
                               'source_file_version': list(version)}
        except (OSError, ValueError, PermissionError, KeyError, StopIteration) as error:
            bound[asset_id] = {'status': 'unresolved', 'reason': str(error)}
    return bound


def register_program_scene(scene, owner, *, database_url=None):
    """Register a service-verified program instance in the same graph as captured scenes."""
    if owner is None:
        return scene
    from capabilities.scene_library.program_scenes import program_recipe
    from capabilities.task_catalog.registry import resolve_template
    from service_access.access_scope import access_context
    from storage.question_groups import ProductionGraph

    if (scene.get('authority') != 'production-service-task-record' or scene.get('state') != 'accepted'
            or type(scene.get('revision')) is not int or scene['revision'] != 0 or scene.get('native_episodes')
            or not scene.get('capture_token') or not scene.get('world_integrity')):
        raise ValueError('A program scene requires service acceptance and frozen evidence')
    parameters, split = program_recipe(scene['task_id'])
    binding = resolve_template(parameters['profile_id'])
    if (parameters != scene.get('world_parameters') or split != scene.get('split')
            or binding['world_program'] != scene.get('world_program')):
        raise ValueError('Accepted world parameters must match the registered program and profile')

    # Physical output paths can move on replay. Bind identity to the program,
    # source group, parameters and service-verified evidence instead.
    snapshot = {key: scene[key] for key in (
        'scene_id', 'scene_group_id', 'world_program', 'world_parameters', 'world_integrity', 'capture_token', 'split',
    )}
    snapshot['contract_version'] = binding['contract_version']
    acceptance = {'passed': True, 'enforced': True, 'authority': scene['authority'],
                  'capture_token': scene['capture_token'], 'scene_id': scene['scene_id']}
    capabilities = scene_capabilities(snapshot, {'truth_domain': 'parameterized_world'}, acceptance)
    from capabilities.scene_library.program_scenes import program_inventory
    inventory = program_inventory(parameters, scene['scene_group_id'], len(scene['world_integrity']) - 1)
    capabilities.update(world_program=scene['world_program'], input_mode=binding['input_mode'], inventory=inventory)
    with access_context(owner):
        graph = ProductionGraph(owner.root_path, session_id=owner.scope.session_id, database_url=database_url)
        registered = graph.register_scene(scene['task_id'], scene['revision'], snapshot,
                                          capabilities=capabilities, acceptance=acceptance)
    return {**scene, 'scene_version_id': registered['scene_version_id'], 'capabilities': capabilities,
            'inventory': inventory}


def register_accepted_scene(scene, task, owner, *, database_url=None, inventory=None, existing=None):
    """Publish a scene in the plan owner's graph after service acceptance succeeds."""
    if owner is None:
        return scene
    import json
    from pathlib import Path

    from service_access.access_scope import access_context
    from storage.question_groups import ProductionGraph

    directory = Path(scene['source_directory'])
    program = json.loads((directory / 'program.json').read_text(encoding='utf-8'))
    evidence = json.loads((directory / 'capture/evidence.json').read_text(encoding='utf-8'))
    acceptance = task['result']['scene_review']['production_acceptance']
    capabilities = scene_capabilities(program, evidence, acceptance)
    if inventory is not None:
        capabilities['inventory'] = inventory
    elif (scene.get('inventory') or {}).get('probed'):
        capabilities['inventory'] = scene['inventory']
    with access_context(owner):
        graph = ProductionGraph(owner.root_path, session_id=owner.scope.session_id,
                                **({'database_url': database_url} if database_url else {}))
        capabilities['asset_versions'] = scene_asset_versions(
            directory.parent.parent, program, acceptance, owner, graph.engine)
        if existing:
            capabilities = {**(existing['capabilities'] or {}), **capabilities}
        registered = graph.register_scene(
            scene['task_id'], scene['revision'], program,
            **({'baseline_scene_version_id': existing['baseline_scene_version_id']} if existing else {}),
            capabilities=capabilities, acceptance=acceptance,
        )
    saved = registered.get('capabilities') or capabilities
    return {**scene, 'scene_version_id': registered['scene_version_id'],
            'capabilities': saved, 'inventory': saved['inventory']}
