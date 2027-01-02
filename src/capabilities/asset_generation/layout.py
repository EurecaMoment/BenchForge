"""Diffusion layout references guide proposals; they never become simulator GT."""
import json
import math
import shutil
import re
from capabilities.scene_authoring.contracts.scene_program import SCENE_OBJECT_ID
from pathlib import Path
from PIL import Image
from storage.files import write_json
from service_access.progress import record_progress
from service_access.request_context import RunContext


_LAYOUT_OBJECT_FIELDS = {
    'object_id', 'label', 'segmentation_prompt', 'count', 'representation',
    'requires_articulation', 'seed', 'trellis_profile',
}
_LAYOUT_CAMERA_FIELDS = {
    'position', 'target', 'up', 'focal_length_mm', 'horizontal_aperture_mm',
}


def _validate_layout_camera(camera):
    if not isinstance(camera, dict) or set(camera) - _LAYOUT_CAMERA_FIELDS:
        raise ValueError('layout.camera accepts position, target, up, focal_length_mm and horizontal_aperture_mm')

    vectors = {}
    for field in ('position', 'target', 'up'):
        if field not in camera:
            continue
        value = camera[field]
        if (not isinstance(value, list) or len(value) != 3 or
                any(type(component) not in (int, float) or not math.isfinite(component)
                    for component in value)):
            raise ValueError(f'layout.camera.{field} must contain three finite numbers')
        vectors[field] = value
    if 'position' not in vectors or 'target' not in vectors:
        raise ValueError('layout.camera requires position and target')
    direction = [target - origin for origin, target in zip(vectors['position'], vectors['target'])]
    if sum(component * component for component in direction) < 1e-16:
        raise ValueError('layout.camera position and target must differ')

    focal = camera.get('focal_length_mm', 24)
    aperture = camera.get('horizontal_aperture_mm', 36)
    for field, value in (('focal_length_mm', focal), ('horizontal_aperture_mm', aperture)):
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'layout.camera.{field} must be positive and finite')

    if 'up' in vectors:
        up = vectors['up']
        cross = [direction[1] * up[2] - direction[2] * up[1],
                 direction[2] * up[0] - direction[0] * up[2],
                 direction[0] * up[1] - direction[1] * up[0]]
        if sum(component * component for component in cross) < 1e-16:
            raise ValueError('layout.camera up must not be parallel to its viewing direction')


# Construct a default design brief based on scene intent, prioritizing explicitly provided layout references.
def default_layout(intent):
    """New scenes begin with a visible design brief; explicit references take priority."""
    return {'mode':'generate','defer_instance_analysis':True,'prompt':'Photorealistic wide establishing view of the requested setting, indoor or outdoor. Show the overall spatial layout, distinct objects, paths and support surfaces. Keep identifiable silhouettes, plausible scale, material texture, lighting and contact shadows. Compose a single coherent view without labels. Scene brief: '+intent['description'][:5000]}


# Normalize object lists in image layouts, completing reproducible segmentation prompts and instance counts.
def _validate_layout_objects(objects):
    if not isinstance(objects, list) or not 1 <= len(objects) <= 128:
        raise ValueError('layout.objects must contain 1..128 object descriptions')
    identities = set()
    total_instances = 0
    normalized = []
    for item in objects:
        if not isinstance(item, dict) or set(item) - _LAYOUT_OBJECT_FIELDS:
            raise ValueError('layout objects accept object_id, label, segmentation_prompt, count, representation, requires_articulation and seed')
        object_id = item.get('object_id')
        label = item.get('label')
        if not isinstance(object_id, str) or not re.fullmatch(SCENE_OBJECT_ID, object_id):
            raise ValueError('layout object_id must be a SceneProgram-compatible identifier')
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 200:
            raise ValueError('layout object label must contain 1..200 characters')
        prompt = item.get('segmentation_prompt', label)
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 300:
            raise ValueError('segmentation_prompt must contain 1..300 characters')
        count = item.get('count', 1)
        if type(count) is not int or not 1 <= count <= 32:
            raise ValueError('layout object count must be 1..32')
        representation = item.get('representation', 'auto')
        if representation not in {'auto', 'trellis', 'native'}:
            raise ValueError('layout representation must be auto, trellis or native')
        requires_articulation = item.get('requires_articulation', False)
        if type(requires_articulation) is not bool:
            raise ValueError('requires_articulation must be a boolean')
        if 'trellis_profile' in item:
            from capabilities.asset_generation.trellis_profiles import profile_settings
            profile_settings(item['trellis_profile'])
        seed = item.get('seed')
        if seed is not None and (type(seed) is not int or not 0 <= seed < 2**32):
            raise ValueError('layout object seed must be an integer from 0 to 2^32-1')
        expanded = ([object_id] if count == 1 else
                    [f'{object_id}_{index}' for index in range(1, count + 1)])
        if identities.intersection(expanded):
            raise ValueError('layout object IDs collide after count expansion')
        identities.update(expanded)
        total_instances += count
        normalized.append({**item, 'object_id': object_id, 'label': label.strip(),
                           'segmentation_prompt': prompt.strip(), 'count': count,
                           'representation': representation,
                           'requires_articulation': requires_articulation})
    if total_instances > 256:
        raise ValueError('layout object inventory may describe at most 256 instances')
    return normalized


# Inspect layout design declarations for types, reference methods, and required fields.
def validate_layout(spec):
    if isinstance(spec, dict) and 'assembly_candidate' in spec:
        key = spec['assembly_candidate']
        if (spec.get('mode') != 'reference' or not spec.get('design_task_id') or spec.get('objects')
                or not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', key)):
            raise ValueError('assembly_candidate identifies a completed CPU assembly template in reference mode')
        validate_layout({field: value for field, value in spec.items() if field != 'assembly_candidate'})
        return spec
    if isinstance(spec, dict) and spec.get('mode') == 'assemble':
        from capabilities.asset_generation.scene_assembly import validate_assembly_layout

        return validate_assembly_layout(spec)
    if not isinstance(spec,dict) or set(spec)-{'mode','prompt','source_image','source_view','seed','design_task_id','objects','camera','capability_targets','reference_images','defer_instance_analysis','first_build_review_id'}:
        raise ValueError('invalid layout guidance fields')
    mode=spec.get('mode')
    if 'design_task_id' in spec:
        task_id = spec['design_task_id']
        if mode != 'reference' or not isinstance(task_id, str) or not re.fullmatch(
                r'sf_[a-f0-9]{16}\.scene\d+', task_id):
            raise ValueError('Use mode=reference and the full completed layout task design_task_id, including its .scene suffix')
        extra = set(spec) - {'mode', 'design_task_id', 'objects', 'camera',
                             'defer_instance_analysis', 'first_build_review_id'}
        if extra:
            raise ValueError('A saved design supplies its own reference and generation settings. '
                             'Remove these fields from layout: ' + ', '.join(sorted(extra)))
    if 'first_build_review_id' in spec and (not spec.get('design_task_id')
            or not re.fullmatch(r'[a-f0-9]{32}', str(spec['first_build_review_id']))):
        raise ValueError('A first-build review must belong to the selected design task')
    if mode not in {'generate','edit','reference'}:raise ValueError('layout mode must be generate, edit or reference')
    if mode!='reference' and (not isinstance(spec.get('prompt'),str) or not 1<=len(spec['prompt'])<=6000):
        raise ValueError('generated or edited layout needs a visual prompt')
    if 'source_image' in spec and (not isinstance(spec['source_image'],str) or not spec['source_image']):
        raise ValueError('layout source_image must be a registered file path')
    if 'source_view' in spec and (type(spec['source_view']) is not int or not 0<=spec['source_view']<=11):
        raise ValueError('layout source_view must be a captured view index 0..11')
    if 'source_image' in spec and 'source_view' in spec:raise ValueError('choose one layout image source')
    if mode=='generate' and ('source_image' in spec or 'source_view' in spec):raise ValueError('generate mode has no source image; use edit')
    if type(spec.get('seed',42)) is not int or not 0<=spec.get('seed',42)<2**32:raise ValueError('invalid layout seed')
    if 'defer_instance_analysis' in spec and type(spec['defer_instance_analysis']) is not bool:
        raise ValueError('defer_instance_analysis must be a boolean')
    if 'capability_targets' in spec and (not isinstance(spec['capability_targets'], list)
            or any(not isinstance(target, str) or not target.strip() for target in spec['capability_targets'])):
        raise ValueError('layout.capability_targets must be a list of nonempty strings')
    if 'reference_images' in spec:
        references = spec['reference_images']
        if not isinstance(references, list) or len(references) > 8:
            raise ValueError('reference_images accepts up to eight supplemental references')
        for reference in references:
            if (not isinstance(reference, dict) or set(reference) - {'source_image', 'role', 'object_id', 'camera'}
                    or not isinstance(reference.get('source_image'), str) or not reference['source_image']
                    or reference.get('role') not in {'appearance', 'same_layout', 'floor_plan', 'object_detail'}):
                raise ValueError('Reference images require a source_image and a supported role')
            if reference['role'] == 'object_detail' and (not isinstance(reference.get('object_id'), str)
                    or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', reference['object_id'])):
                raise ValueError('Object detail references require a valid object ID')
            if 'camera' in reference:
                _validate_layout_camera(reference['camera'])
    if 'objects' in spec: _validate_layout_objects(spec['objects'])
    if 'camera' in spec:
        _validate_layout_camera(spec['camera'])
    return spec


def _layout_reuse_key(contract, context, model):
    if not context or not context.workspace_id or not context.session_id:
        return None
    return {'request': contract, 'workspace': context.workspace_id,
            'session': context.session_id, 'review_model': model.get('model'),
            'provider': context.review_provider, 'effort': context.review_effort}


def _ready_cached_layout(path, key):
    if not path or not path.is_file():
        return None
    cached = json.loads(path.read_text(encoding='utf-8'))
    if cached.get('key') == key and cached.get('estimate', {}).get('status') == 'ready':
        return cached
    return None


# Generate or reuse layout reference images, writing design rationale and status to the current working directory.
def prepare_layout(tools,intent,directory,stop,parent_directory=None,design_directory=None,*,context=None):
    from capabilities.asset_generation.generation import _file_record, _model_registry, generation_defaults
    from capabilities.asset_generation.layout_layers import sketch_inventory
    from capabilities.asset_generation.task_layout import prepare_task_layout, reference_correspondence
    from service_access.configuration import sketch_review_model

    spec=intent.get('layout')
    if spec and spec.get('mode') == 'assemble':
        raise ValueError('Run assemble through benchforge_layout, then bind its completed design_task_id in reference mode')
    inherited=None
    prepared=None
    if spec and spec.get('design_task_id'):
        validate_layout(spec)
        if design_directory is None:raise ValueError('design_task_id must be resolved to a completed layout task')
        original=json.loads((design_directory/'layout_reference.json').read_text())
        if original.get('role')!='design_reference_only' or original.get('gt_source') is not False:
            raise ValueError('prepared reference lacks design-only provenance')
        prepared={'design_task_id':spec['design_task_id'],'reference_receipt':original}
    if spec is None:
        if parent_directory is None:return None
        inherited_image=parent_directory/'layout_reference.png'
        inherited_receipt=parent_directory/'layout_reference.json'
        if not inherited_image.exists() and not inherited_receipt.exists():return None
        if not inherited_image.is_file() or not inherited_receipt.is_file():raise ValueError('parent design reference is incomplete; supply an explicit layout source')
        original=json.loads(inherited_receipt.read_text())
        if original.get('role')!='design_reference_only' or original.get('gt_source') is not False:raise ValueError('parent reference lacks design-only provenance')
        spec={'mode':'reference','source_image':str(inherited_image)}
        inherited={'parent_revision_path':str(parent_directory),'reference_receipt':original}
    validate_layout(spec)
    record_progress(directory,'layout_reference',mode=spec['mode'])
    # A task's quality/engineering retries share one frozen design reference.
    work=directory.parent/'layout';work.mkdir(parents=True,exist_ok=True)
    source=None
    if prepared:source=design_directory/'layout_reference.png'
    elif inherited:source=inherited_image  # Parent path was resolved by the trusted scene lineage.
    elif spec.get('source_image'):source=tools.source_path(spec['source_image'])
    elif spec['mode'] in {'edit','reference'}:
        if parent_directory is None:raise ValueError('layout edit/reference needs source_image or a captured parent scene')
        source=parent_directory/'capture'/f'view_{spec.get("source_view",0)}.png'
        if not source.is_file():raise ValueError('requested layout source view is unavailable')
    scene_design = intent.get('scene_design')
    if prepared or inherited:
        original_design = original.get('scene_design')
        if scene_design and scene_design != original_design:
            raise ValueError('The prepared layout already belongs to a different design; use its source image for a new layout')
        scene_design = original_design
    contract={'spec':spec,'source':_file_record(source) if source else None}
    references = [{**row, 'source_image': str(tools.source_path(row['source_image']))}
                  for row in spec.get('reference_images', [])]
    if references:
        contract['reference_images'] = [
            {**row, 'source': _file_record(Path(row['source_image']))} for row in references
        ]
    if scene_design:
        contract['scene_design'] = scene_design
    contract_file=work/'contract.json'
    if contract_file.exists() and json.loads(contract_file.read_text())!=contract:
        raise ValueError('layout source or request changed; create a new scene task')
    write_json(contract_file,contract)
    image=work/'reference.png';receipt=work/'receipt.json'
    task_layout = None
    task_layout_file = work / 'task_layout.json'
    if task_layout_file.is_file():
        task_layout = json.loads(task_layout_file.read_text(encoding='utf-8'))
    if not receipt.exists():
        selection = {}
        if stop.is_set():raise RuntimeError('layout generation canceled')
        if spec['mode']=='reference':
            with Image.open(source) as source_image:
                source_image.convert('RGB').save(image)
            tool='prepared_design_reference' if prepared else 'inherited_design_reference' if inherited else 'source_image'
        else:
            prompt=spec['prompt']+'\nUse a single coherent view with readable spatial relationships, correct proportions and natural materials. Respect the requested setting and object list. No text labels or numeric measurements.'
            if spec['mode']=='edit':prompt+=' Preserve relevant existing structure and implement the requested layout changes in the supplied view.'
            defaults = generation_defaults('diffusion')
            request = {**defaults, 'prompt': prompt, 'output': str(image), 'seed': spec.get('seed', defaults['seed'])}
            if source:
                request['image']=str(source)
            elif spec.get('defer_instance_analysis'):
                from capabilities.asset_generation.layout_view import photographic_brief

                request['prompt'] = photographic_brief(spec['prompt'], scene_design)
            elif spec['mode'] == 'generate':
                model = sketch_review_model(_model_registry(), context)
                size = (defaults.get('width', 1024), defaults.get('height', 1024))
                record_progress(directory, 'layout_reference', phase='task_layout_candidates')
                task_layout, preview = prepare_task_layout(spec, intent.get('description', ''), work,
                                                           stop, context, model, size, scene_design=scene_design)
                selected = task_layout['selected']
                objects = [{**obj, 'projection': selected['projections'][obj['id']]['box']
                            if selected['projections'][obj['id']] else None}
                           for obj in selected['program']['objects']]
                request.update(width=size[0], height=size[1], image=str(preview))
                request['prompt'] += ('\nTransform the attached geometric sketch into the requested realistic scene. '
                                      'Use the same camera position, view direction, framing, perspective, and relative '
                                      'positions and sizes of every required instance. Replace proxy blocks with '
                                      'recognizable objects and natural materials; remove all sketch labels. '
                                      'Preserve task-specific evidence: ' +
                                      json.dumps(task_layout['capability_targets'], ensure_ascii=False) +
                                      '\nPlanned objects and projected boxes: ' + json.dumps(objects, ensure_ascii=False) +
                                      '\nPreserve the space needed for these relations and trajectories: ' +
                                      json.dumps({'constraints': task_layout['constraints'],
                                                  'trajectories_m': selected['trajectories']}, ensure_ascii=False))
                if scene_design:
                    request['prompt'] += ('\nPreserve the saved scene roles, spatial relations and camera evidence: ' +
                                          json.dumps({key: scene_design[key] for key in
                                                      ('object_roles', 'relations', 'cameras', 'spatial_reference')},
                                                     ensure_ascii=False))
            if spec['mode'] == 'generate' and spec.get('defer_instance_analysis'):
                from capabilities.asset_generation.layout_view import generate_view

                model = sketch_review_model(_model_registry(), context)
                tool, selection = generate_view(tools, request, work, stop, model=model, context=context)
            else:
                generated = tools.execute('diffusion', request, work / 'diffusion', stop)
                tool = generated['model']
        with Image.open(image) as result:
            size = list(result.size)
        if task_layout and size != task_layout['selected']['calibration']['image_size']:
            raise ValueError('FLUX edit changed the fixed-camera reference canvas size')
        write_json(receipt,{'schema':'benchforge_backend.layout-reference/v1','mode':spec['mode'],'tool':tool,'image':'layout_reference.png',
                           'source': contract['source'], 'size': size, 'seed': spec.get('seed', 42), **selection,
                           'role':'design_reference_only','metric_layout_verified':False,'gt_source':False,
                           **({'task_layout': {'file': 'task_layout.json', 'preview_file': 'task_layout_preview.png',
                                              'candidate_count': len(task_layout['candidates']),
                                              'capability_targets': task_layout['capability_targets'],
                                              'checks': task_layout['selected']['checks']}} if task_layout else {}),
                           **({'scene_design': scene_design} if scene_design else {}),
                           **({'inherited_from':inherited} if inherited else {}),
                           **({'prepared_from':prepared} if prepared else {}),
                           'limitations':['Image edits do not prove preservation of existing 3D geometry.',
                                          'SceneProgram and desktop Isaac determine actual dimensions, collisions and GT.',
                                          'Unseen geometry and objects may differ from the design image.']})
    if not image.is_file() or not image.stat().st_size:raise ValueError('layout receipt has no image')
    result=json.loads(receipt.read_text())
    deferred = spec.get('defer_instance_analysis', False)
    if prepared and 'defer_instance_analysis' not in spec:
        deferred = original.get('instance_analysis', {}).get('status') == 'deferred_until_first_scene_render'
    if deferred:
        result['instance_analysis'] = {
            'status': 'deferred_until_first_scene_render',
            'environment_coverage_required': (not prepared or (original.get('instance_analysis') or {}).get(
                'environment_coverage_required', False)),
            'reason': 'Qwen authors and renders the complete first SceneProgram before SAM3 comparison.',
        }
        result['next_action'] = 'author_and_render_first_scene_then_compare_reference_and_render_with_sam3'
        write_json(receipt, result)
        shutil.copy2(image, directory / 'layout_reference.png')
        write_json(directory / 'layout_reference.json', result)
        for filename in ('task_layout.json', 'task_layout_preview.png', 'task_layout_correspondence.json'):
            source_file = work / filename
            if not source_file.is_file() and prepared:
                source_file = design_directory / filename
            if source_file.is_file():
                shutil.copy2(source_file, directory / filename)
        return directory / 'layout_reference.png'
    estimate = None
    source_estimate = design_directory/'layout_estimate.json' if prepared else None
    source_contract_path = (design_directory.parent/'layout'/'reference_layout'/'contract.json'
                            if prepared else None)
    can_reuse_estimate = bool(source_estimate and source_estimate.is_file() and not spec.get('objects'))
    if spec.get('objects') and source_estimate and source_estimate.is_file() and source_contract_path.is_file():
        source_contract = json.loads(source_contract_path.read_text(encoding='utf-8'))
        can_reuse_estimate = (source_contract.get('objects') == spec['objects'] and
                              source_contract.get('camera') == spec.get('camera') and
                              source_contract.get('seed', 42) == spec.get('seed', 42)
                              and not any('trellis_profile' in row for row in spec['objects']))
    # Revisions can submit independent scene jobs against the same frozen design.
    # Compare the caller's hints, before inventory expands them into individual instances.
    cache_path = None
    cached = None
    if prepared and spec.get('objects') and not can_reuse_estimate:
        model = sketch_review_model(_model_registry(), context) or {}
        key = _layout_reuse_key(contract, context, model)
        if key is not None:
            cache_path = design_directory.parent / 'layout' / 'prepared_estimate_cache.json'
            cached = _ready_cached_layout(cache_path, key)
    if cached:
        estimate = cached['estimate']
        result['inventory_model'] = cached['key']['review_model']
        result['estimate_reused_from'] = cached['task_revision']
    elif can_reuse_estimate:
        estimate = json.loads(source_estimate.read_text(encoding='utf-8'))
    elif inherited and (parent_directory/'layout_estimate.json').is_file() and not spec.get('objects'):
        estimate = json.loads((parent_directory/'layout_estimate.json').read_text(encoding='utf-8'))
        overlay = parent_directory/'layout_estimate_overlay.png'
        if overlay.is_file() and not overlay.is_symlink():
            shutil.copy2(overlay, work/'layout_estimate_overlay.png')
    else:
        from capabilities.asset_generation.reference_layout_stage import prepare_reference_layout
        model = sketch_review_model(_model_registry(), context)
        record_progress(directory, 'reference_layout', phase='identify_visible_instances')
        hints = _validate_layout_objects(spec['objects']) if spec.get('objects') else []
        layout_for_estimate = spec
        planned_roles = {row['object_id']: row for row in scene_design['object_roles']} if scene_design else {}
        if task_layout:
            by_id = {hint['object_id'] if hint['count'] == 1 else f"{hint['object_id']}_{index}": hint
                     for hint in hints for index in range(1, hint['count'] + 1)}
            selected = task_layout['selected']
            hints = [{**by_id.get(obj['id'], {}), 'object_id': obj['id'], 'label': obj['label'],
                      'count': 1, 'planned_box': selected['projections'][obj['id']]['box']
                      if selected['projections'][obj['id']] else None}
                     for obj in selected['program']['objects']]
            layout_for_estimate = {**spec, 'camera': selected['program']['cameras'][0],
                                   'task_layout': task_layout}
            for name in ('task_layout.json', 'task_layout_preview.png'):
                shutil.copy2(work / name, directory / name)
            shutil.copy2(image, directory / 'layout_reference.png')
            write_json(directory / 'layout_reference.json', result)
        description = intent.get('description', '')
        if scene_design:
            description = scene_design['summary'] + '\n' + description
        # An admitted reference layout has already frozen its object inventory.
        # Keep those object and asset identities across service restarts.
        frozen_inventory = work / 'reference_layout' / 'contract.json'
        if frozen_inventory.is_file():
            inventory = json.loads(frozen_inventory.read_text(encoding='utf-8'))['objects']
        else:
            inventory = sketch_inventory(image, hints, description, work, stop, context, model,
                                         references=references)
        if references:
            result['reference_images'] = contract['reference_images']
        evidence_file = work / 'reference_instances.json'
        if evidence_file.is_file():
            result['instance_evidence'] = evidence_file.name
            shutil.copy2(evidence_file, directory / evidence_file.name)
        for obj in inventory:
            representation = planned_roles.get(obj['object_id'], {}).get('representation')
            if representation is not None:
                obj['requires_articulation'] = representation == 'articulated_robot'
        fields = _validate_layout_objects([{k: v for k, v in row.items() if k in _LAYOUT_OBJECT_FIELDS}
                                           for row in inventory])
        inventory = [{**row, **normalized} for row, normalized in zip(inventory, fields)]
        try:
            estimate = prepare_reference_layout(
                tools, image, {**layout_for_estimate, 'objects': inventory,
                               'title': intent.get('name', 'Reference layout'),
                               **({'reference_images': references} if references else {})},
                work, stop, crop_model=model, context=context)
        finally:
            guard_file = work / 'task_layout_correspondence.json'
            if task_layout and guard_file.is_file():
                shutil.copy2(guard_file, directory / guard_file.name)
        result['inventory_model'] = (model or {}).get('model')
        if task_layout:
            correspondence = reference_correspondence(task_layout, inventory, estimate)
            if guard_file.is_file():
                geometry = json.loads(guard_file.read_text(encoding='utf-8')).get('geometry_guard')
                if geometry:
                    correspondence['geometry_guard'] = geometry
            write_json(guard_file, correspondence)
            estimate = {**estimate, 'task_layout_correspondence': correspondence,
                        'task_layout': {'capability_targets': task_layout['capability_targets'],
                                        **({'scene_design': scene_design} if scene_design else {}),
                                        'constraints': task_layout['selected']['checks'],
                                        'trajectories_m': task_layout['selected']['trajectories']}}
            result['task_layout']['correspondence_file'] = 'task_layout_correspondence.json'
        if cache_path and estimate.get('status') == 'ready':
            write_json(cache_path, {'key': key, 'estimate': estimate,
                                    'task_revision': str(directory.relative_to(directory.parent.parent))})
    if estimate is not None:
        if 'inventory_model' not in result and (prepared or inherited):
            result['inventory_model'] = original.get('inventory_model')
        estimate_path=directory/'layout_estimate.json'
        if draft := estimate.get('scene_program_draft'):
            if scene_design:
                provenance = draft.setdefault('provenance', {})
                if scene_design['source'] not in provenance.setdefault('sources', []):
                    provenance['sources'].append(scene_design['source'])
            write_json(directory/'scene_program_draft.json', draft)
        write_json(estimate_path, estimate)
        overlay=Path(estimate.get('overlay_path',''))
        if overlay.is_file() and not overlay.is_symlink():
            shutil.copy2(overlay,directory/'layout_estimate_overlay.png')
        result['layout_estimate']={'file':'layout_estimate.json','status':estimate['status'],
                                   'objects':len(estimate['objects']), 'gt_source':False}
        if (prepared or inherited) and original.get('task_layout'):
            result['task_layout'] = original['task_layout']
        write_json(receipt,result)
    for filename in ('task_layout.json', 'task_layout_preview.png', 'task_layout_correspondence.json'):
        source_file = work / filename
        if not source_file.is_file() and (prepared or inherited):
            source_file = (design_directory if prepared else parent_directory) / filename
        if source_file.is_file():
            shutil.copy2(source_file, directory / filename)
    shutil.copy2(image,directory/'layout_reference.png')
    write_json(directory/'layout_reference.json',result)
    return directory/'layout_reference.png'


# Parse and validate the corresponding design task directory from design records.
def design_directory(store, layout):
    task_id = (layout or {}).get('design_task_id')
    if not task_id:
        return None
    validate_layout(layout)
    snapshot = store.snapshot(task_id.split('.')[0])
    task = next((t for t in snapshot['tasks'] if t['id'] == task_id), None)
    if not task or task['unit'].get('workflow') != 'layout':
        raise ValueError('design_task_id must identify a benchforge_layout task')
    if snapshot['state'] != 'SUCCEEDED' or task['state'] != 'SUCCEEDED':
        raise ValueError('design reference is not complete; use status/wait on its existing run')
    directory = store.root / task_id / f"revision_{task['unit']['revision']}"
    if not (directory / 'layout_reference.png').is_file() or not (directory / 'layout_reference.json').is_file():
        raise ValueError('completed design has no reference image/receipt')
    if key := layout.get('assembly_candidate'):
        receipt = json.loads((directory / 'layout_reference.json').read_text(encoding='utf-8'))
        candidate_ids = {row['template_id'] for row in receipt.get('scene_assembly', {}).get('candidates', [])}
        if key not in candidate_ids:
            raise ValueError('assembly_candidate is not a retained draft in the completed CPU assembly')
        if key != receipt.get('assembly_candidate'):
            directory = directory / 'assembly' / key
    return directory


# Validate explicit layout references and their sources; omit references to defer generation to subsequent processes.
def require_prior_reference(store, intent, parent_directory=None):
    """Validate an explicit reference; the pipeline generates omitted references."""
    layout = intent.get('layout')
    design = design_directory(store, layout)
    if intent.get('scene_program_path'):
        return
    if layout and not layout.get('design_task_id'):
        return
    if design and (design / 'layout_estimate.json').is_file():
        return
    if parent_directory and (parent_directory / 'layout_estimate.json').is_file():
        return
    raise ValueError(
        'Image-led scene planning needs layout.objects, or a completed benchforge_layout task '
        'that contains layout_estimate.json. The estimate is the starting placement for SceneProgram.'
    )


# Validate design requests and create recoverable executable layout design tasks.
def start_design_request(store, value, *, scene_design=None):
    if not isinstance(value, dict) or set(value) - {'request_key', 'name', 'description', 'layout', 'context'}:
        raise ValueError('layout request fields: request_key, name, description, optional layout')
    for key, limit in (('request_key', 200), ('name', 200), ('description', 12000)):
        if not isinstance(value.get(key), str) or not 1 <= len(value[key]) <= limit:
            raise ValueError('invalid layout ' + key)
    layout = dict(validate_layout(value.get('layout') or default_layout(value)))
    if scene_design and layout.get('mode') in {'generate', 'edit'} and not layout.get('objects'):
        layout.setdefault('defer_instance_analysis', True)
    if 'source_view' in layout or (
        layout['mode'] not in {'generate', 'assemble'}
        and not layout.get('source_image')
        and not layout.get('design_task_id')
    ):
        raise ValueError('standalone edit/reference needs source_image; copy a prior PNG with evidence and workspace_id')
    if layout.get('design_task_id'):
        design_directory(store, layout)
    intent = {'name': value['name'], 'description': value['description'], 'layout': layout}
    if scene_design:
        intent['scene_design'] = scene_design
    if layout['mode'] == 'assemble':
        from capabilities.asset_generation.scene_assembly import freeze_assembly

        intent['assembly'] = freeze_assembly(intent)
    # Host-attached run identities are passed separately to the storage layer and must not be mixed with layout intents or model parameters.
    context = RunContext.from_request(value.get('context'))
    kwargs = {'context': context} if context is not None else {}
    result = {'run_id': store.submit(value['request_key'], [intent], 'layout', **kwargs), 'state': 'accepted',
              'workflow': 'layout', 'next_action': 'wait_then_inspect_design', 'gt_source': False}
    if scene_design and layout.get('defer_instance_analysis'):
        runtime = ['/run/benchforge-node', '/run/benchforge-threejs/render.mjs']
        result['threejs_authoring'] = {
            'scene_plan_source': scene_design['source'],
            'entry': 'export default async ({THREE, renderer, width}) => ({scene, cameras, program})',
            'preview_argv': [*runtime, 'preview', 'scene.js', 'preview', '768'],
            'publish_argv': [*runtime, 'publish', 'scene.js', 'publish', '768'],
            'next': ('Use benchforge_wait and read layout/reference.png. Write scene.js in benchforge_task_code, '
                     'include scene_plan_source in program.provenance.sources, and put view requirements in '
                     'camera.userData.required_object_ids. Read the preview, fix visible defects together, '
                     'then publish. Use the generated manifest for first-build review. Save pose or projection '
                     'changes in scene.js and publish from that source.'),
        }
    return result


# Execute layout design task, generate reference materials, and save receipts for subsequent scenarios.
def execute_design(store, task, stop):
    from capabilities.asset_generation.generation import GenerationTools
    from service_access.request_context import check_cancelled

    directory = store.directory(task['id'], task['unit']['revision'])
    tools = GenerationTools(store.root, engine=store.repo.engine, task_id=task['id'])
    intent = task['unit']['intent']
    if intent['layout']['mode'] == 'assemble':
        from capabilities.asset_generation.scene_assembly import prepare_assembly

        receipt = prepare_assembly(tools, intent, directory, stop)
        check_cancelled(stop, 'CPU scene assembly completion')
        record_progress(directory, 'complete', role='design_reference_only')
        result = {
            'role': 'design_reference_only', 'gt_source': False, 'simulator_capture': False,
            'scene_layout': {'mode': 'reference', 'design_task_id': task['id']},
            'reference': {'tool': 'benchforge_scene_evidence', 'task_id': task['id'], 'file': 'layout_reference.png'},
            'scene_assembly': {'task_id': task['id'], **receipt['scene_assembly']},
            'receipt': receipt,
            'next_action': 'Preflight the selected SceneProgram drafts, capture in Isaac, and review the native evidence.',
        }
        store.update(task['id'], state='SUCCEEDED', result=result, unit={**task['unit'], 'phase': 'complete'})
        return
    prepare_layout(tools, intent, directory, stop,
                   design_directory=design_directory(store, task['unit']['intent']['layout']),
                   context=RunContext.from_record(task['unit'].get('run_context')))
    receipt = json.loads((directory / 'layout_reference.json').read_text())
    deferred = receipt.get('instance_analysis', {}).get('status') == 'deferred_until_first_scene_render'
    result = {'role': 'design_reference_only', 'gt_source': False, 'simulator_capture': False,
              'reference': {'tool': 'benchforge_scene_evidence', 'task_id': task['id'], 'file': 'layout/reference.png'},
              'scene_layout': {'mode': 'reference', 'design_task_id': task['id']}, 'receipt': receipt,
              'next_action': ('inspect_reference_then_author_and_render_first_scene_with_scene_program_builder'
                              if deferred else
                              'inspect_reference_and_layout_estimate_then_write_scene_program'
                              if receipt.get('layout_estimate') else 'inspect_reference_then_write_scene_program')}
    if (directory / 'task_layout.json').is_file():
        result['task_layout'] = {'task_id': task['id'], 'file': 'task_layout.json',
                                 'preview_file': 'task_layout_preview.png',
                                 'correspondence_file': 'task_layout_correspondence.json'}
    if receipt.get('layout_estimate'):
        result['layout_estimate']={'tool':'benchforge_scene_evidence','task_id':task['id'],
                                   'file':'layout_estimate.json','summary':receipt['layout_estimate']}
    if (directory/'scene_program_draft.json').is_file():
        result['scene_program_draft'] = {'task_id': task['id'], 'file': 'scene_program_draft.json',
                                         'next_action': 'Fit supports and structure, preflight, capture, then inspect native views'}
    check_cancelled(stop, 'design task completion')
    record_progress(directory, 'complete', role='design_reference_only')
    store.update(task['id'], state='SUCCEEDED', result=result, unit={**task['unit'], 'phase': 'complete'})
