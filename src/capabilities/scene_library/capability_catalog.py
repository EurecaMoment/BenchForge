"""Project scene capabilities from accepted native observations and authored candidates."""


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
    return {
        'schema': 'benchforge.scene-capabilities/v1', 'scene_id': program.get('scene_id'),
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


def register_accepted_scene(scene, task, owner, *, database_url=None):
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
    with access_context(owner):
        graph = ProductionGraph(owner.root_path, session_id=owner.scope.session_id,
                                **({'database_url': database_url} if database_url else {}))
        registered = graph.register_scene(
            scene['task_id'], scene['revision'], program,
            capabilities=capabilities, acceptance=acceptance,
        )
    return {**scene, 'scene_version_id': registered['scene_version_id'],
            'capabilities': capabilities}
