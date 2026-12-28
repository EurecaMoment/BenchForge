"""Bind an authored scene, rendered preview and optional SAM3 refinement evidence."""
import filecmp
import json
import re
from pathlib import Path
from uuid import uuid4

import numpy as np
from PIL import Image

from capabilities.asset_generation.layout import design_directory
from service_access.run_access import require_run
from service_access.access_scope import current_access
from service_access.resource_files import open_owned_resource, read_owned_resource
from storage.files import write_json

_PLAN_ID_FIELDS = ('kind', 'path', 'scene_design_id')
_CAMERA_REVIEW_FIELDS = {'label', 'role', 'allow_external', 'required_object_ids'}


def _json(root, path):
    data, _ = read_owned_resource(path, artifact_root=root, limit=4 * 1024 * 1024)
    return json.loads(data)


def _image(root, path, mode=None):
    with open_owned_resource(path, artifact_root=root) as stream, Image.open(stream) as image:
        if image.width * image.height > 20_000_000:
            raise ValueError('Scene review image exceeds the supported size')
        return np.array(image.convert(mode) if mode else image)


def _sam_result(store, task_id, source):
    if not isinstance(task_id, str) or not re.fullmatch(r'sf_[0-9a-f]{16}\.scene\d+', task_id):
        raise ValueError('Provide a completed SAM3 task ID')
    run = task_id.partition('.')[0]
    require_run(store.repo.engine, run)
    task = next((item for item in store.snapshot(run)['tasks'] if item['id'] == task_id), None)
    if not task or task['state'] != 'SUCCEEDED' or task['unit']['intent'].get('tool') != 'sam3':
        raise ValueError('Both comparison tasks must be completed SAM3 generation tasks')
    directory = store.directory(task_id, task['unit']['revision'])
    result = _json(store.root, directory / 'generation_stage.json')
    if result['tool'] != 'sam3':
        raise ValueError('Invalid SAM3 generation receipt')
    from capabilities.asset_generation.generation import GenerationTools
    # Task-workspace images were frozen by GenerationTools at submission; completed
    # layout references already live in the design task's owned artifact directory.
    snapshot = GenerationTools(store.root, engine=store.repo.engine).source_path(result['parameters']['source_image'])
    with Image.open(snapshot) as image:
        rgb = np.array(image.convert('RGB'))
    if not np.array_equal(rgb, _image(store.root, source, 'RGB')):
        raise ValueError('SAM3 input image has changed since segmentation')
    segments = {}
    attempted = [instance['id'] for instance in result['parameters'].get('instances', [])]
    if not attempted or len(set(attempted)) != len(attempted):
        raise ValueError('Use one SAM3 instance prompt per reviewed object ID on each image')
    for row in result['segments']:
        object_id = row.get('instance_id')
        if object_id is None:
            continue
        if object_id not in attempted or object_id in segments:
            raise ValueError('SAM3 mask has an ambiguous object ID')
        mask_path = directory / 'generation_stage' / 'segmentation' / Path(row['mask']).name
        if mask_path != Path(row['source_path']):
            raise ValueError('SAM3 mask does not belong to the selected task')
        segments[object_id] = mask_path
    return rgb, set(attempted), segments


def _shape(mask):
    y, x = np.nonzero(mask)
    crop = mask[y.min():y.max() + 1, x.min():x.max() + 1]
    width, height = crop.shape[1], crop.shape[0]
    scale = 64 / max(width, height)
    size = max(1, round(width * scale)), max(1, round(height * scale))
    resized = np.array(Image.fromarray(crop).resize(size, Image.Resampling.NEAREST))
    grid = np.zeros((64, 64), dtype=bool)
    x0, y0 = (64 - size[0]) // 2, (64 - size[1]) // 2
    grid[y0:y0 + size[1], x0:x0 + size[0]] = resized
    return grid


def _comparison(root, paths, images, owner, *, prefer_native_owner=False):
    masks = []
    for path, image in zip(paths, images, strict=True):
        mask = _image(root, path, 'L') > 0 if path else None
        if mask is not None and (mask.shape != image.shape[:2] or not mask.any()):
            raise ValueError('SAM3 mask dimensions or foreground disagree with its source')
        masks.append(mask)
    reference, render = masks
    stats = {'reference_mask': str(paths[0]) if paths[0] else None,
             'render_mask': str(paths[1]) if paths[1] else None,
             'visible_pixels': int(owner.sum())}
    if reference is None:
        return stats
    target_fraction = np.count_nonzero(owner & render) / np.count_nonzero(render) if render is not None else 0.
    stats['render_object_fraction'] = round(float(target_fraction), 4)
    if prefer_native_owner and target_fraction < .5 and stats['visible_pixels'] >= 64:
        render = owner
        stats['render_mask_basis'] = 'authored_first_build_pixel_ids'
    elif render is None:
        return stats
    shapes = [_shape(mask) for mask in (reference, render)]
    stats['silhouette_iou'] = round(float(np.sum(shapes[0] & shapes[1]) / np.sum(shapes[0] | shapes[1])), 4)
    colors = [np.median(rgb[mask], axis=0) for rgb, mask in zip(images, (reference, render), strict=True)]
    stats['median_rgb_distance'] = round(float(np.linalg.norm(colors[0] - colors[1])), 2)
    return stats


def review_threejs_views(root, folder, program, manifest, checks, defects):
    """Require a camera-complete authored visual inspection before formal capture."""
    from capabilities.capture.quality import assess_target_exposure, exposure_statistics

    expected = {camera['id']: ('rgb.png' if index == 0 else f'view_{index}.png')
                for index, camera in enumerate(program['cameras'])}
    criteria = ('environment_ok', 'geometry_ok', 'material_ok', 'lighting_ok')
    defect_ids = {row.get('object_id') for row in defects if isinstance(row, dict)}
    visual_masks = manifest.get('views')
    mask_by_camera = {}
    if visual_masks is not None:
        for index, camera in enumerate(program['cameras']):
            prefix = f'view_{index}_' if index else ''
            mask_by_camera[camera['id']] = {'camera_id': camera['id'], 'rgb': expected[camera['id']],
                                            'object_ids': prefix + 'object_ids.png'}
        if visual_masks != list(mask_by_camera.values()):
            return [], [{'code': 'first_build_visual_masks_invalid', 'message':
                         'Published camera masks do not correspond to the frozen SceneProgram.'}]
    id_map = {row['object_id']: row['pixel_id'] for row in manifest.get('objects', [])}
    camera_by_id = {camera['id']: camera for camera in program['cameras']}
    rows = {}
    issues = []
    if not isinstance(checks, list):
        return [], [{'code': 'first_build_visual_checks_missing', 'message':
            'Inspect every published RGB view and supply a visual_checks row with concrete evidence for each camera.'}]
    for row in checks:
        oid = row.get('camera_id') if isinstance(row, dict) else None
        if (oid not in expected or oid in rows or row.get('image') != expected[oid]
                or not isinstance(row.get('observation'), str) or not row['observation'].strip()
                or any(type(row.get(key)) is not bool for key in criteria)
                or not isinstance(row.get('repair_objects'), list)
                or not all(isinstance(key, str) for key in row['repair_objects'])):
            issues.append({'code': 'first_build_visual_check_invalid', 'camera_id': oid,
                           'message': 'Provide one camera-complete visual check for each published RGB view.'})
            continue
        rows[oid] = row
        if any(key not in defect_ids for key in row['repair_objects']):
            issues.append({'code': 'first_build_visual_repair_unbound', 'camera_id': oid,
                           'message': 'Named reconstruction faults must have matching object defects and SAM evidence.'})
        image = _image(root, folder / expected[oid], 'RGB')
        if image.shape[:2] != (manifest['height'], manifest['width']):
            issues.append({'code': 'first_build_view_size', 'camera_id': oid,
                           'message': 'The published RGB canvas differs from the manifest.'})
        exposure = exposure_statistics(image)
        row = {**row, 'exposure': exposure}
        if oid in mask_by_camera:
            mask = _image(root, folder / mask_by_camera[oid]['object_ids'])
            if (mask.ndim != 2 or mask.shape != image.shape[:2] or mask.dtype.kind not in 'iu'
                    or not set(np.unique(mask)).issubset({0, *id_map.values()})):
                issues.append({'code': 'first_build_view_mask_invalid', 'camera_id': oid,
                               'message': 'RGB and object mask do not identify the same rendered view.'})
            else:
                required = camera_by_id[oid].get('required_object_ids', [])
                targets = {key: [id_map[key]] for key in required if key in id_map}
                invisible = [key for key in required if key not in targets or not np.any(mask == id_map[key])]
                row['target_exposure'] = target_exposure = assess_target_exposure(image, mask, targets)
                if invisible:
                    issues.append({'code': 'first_build_target_missing', 'camera_id': oid, 'object_ids': invisible,
                                   'message': 'Required objects are absent from the actual published camera mask.'})
                blocked = [target['object_id'] for target in target_exposure['clipped_targets']
                           if target.get('blocking') and target['object_id'] not in row['repair_objects']]
                if blocked:
                    issues.append({'code': 'first_build_target_clipped', 'camera_id': oid, 'object_ids': blocked,
                                   'message': 'Required object appearance is clipped in the actual published camera.'})
        rows[oid] = row
        if exposure['reason'] or not row['environment_ok'] or not row['lighting_ok'] or (
                (not row['geometry_ok'] or not row['material_ok']) and not row['repair_objects']):
            issues.append({'code': 'first_build_visual_needs_repair', 'camera_id': oid,
                           'message': row['observation'], 'exposure': exposure})
    for oid in expected.keys() - rows.keys():
        issues.append({'code': 'first_build_visual_check_missing', 'camera_id': oid,
                       'message': 'Inspect and report this published camera before submission.'})
    return [rows[key] for key in expected if key in rows], issues


def review_first_build(store, value):
    from service_access.access_scope import current_access, workspace_path
    if current_access() is None:
        raise PermissionError('First-build review requires the originating conversation')
    design_id = value['design_task_id']
    require_run(store.repo.engine, design_id.partition('.')[0])
    design = design_directory(store, {'mode': 'reference', 'design_task_id': design_id})
    layout = _json(store.root, design / 'layout_reference.json')
    if layout.get('instance_analysis', {}).get('status') != 'deferred_until_first_scene_render':
        raise ValueError('Select the code-first design reference used for this build')
    manifest_path = workspace_path(value['first_build_manifest_path'])
    manifest = _json(store.root, manifest_path)
    if not isinstance(manifest, dict) or manifest.get('schema') != 'benchforge.pbr-first-build/v1':
        raise ValueError('Expected a BenchForge first-build manifest')
    required = ('scene_id', 'program', 'camera_id', 'camera', 'rgb', 'object_ids', 'width', 'height', 'objects')
    missing = [field for field in required if field not in manifest]
    if missing:
        raise ValueError(
            f"First-build manifest missing {', '.join(missing)}. "
            "Submit the renderer's original manifest.json beside camera.json, rgb.png and object_ids.png. "
            "For separate view directories use the one matching the reviewed RGB and SAM3 render."
        )
    threejs = manifest.get('renderer') == 'threejs'
    folder = manifest_path.parent
    program = manifest['program']
    if isinstance(program, str):
        if program != 'scene_program.json':
            raise ValueError('First-build manifest must bind its adjacent SceneProgram')
        program = _json(store.root, folder / program)
    if manifest['scene_id'] != program['scene_id']:
        raise ValueError('First-build SceneProgram identity mismatch')
    binding = (layout.get('scene_design') or {}).get('source')
    plan_sources = [source for source in program.get('provenance', {}).get('sources', [])
                    if isinstance(source, dict) and source.get('kind') == 'scene_plan']
    if (not binding or len(plan_sources) != 1
            or any(plan_sources[0].get(key) != binding.get(key) for key in _PLAN_ID_FIELDS)):
        raise ValueError('First-build SceneProgram must reference the same S1 design as the FLUX layout '
                         f"(expected path={(binding or {}).get('path')!r}, "
                         f"scene_design_id={(binding or {}).get('scene_design_id')!r})")
    camera = next((row for row in program['cameras'] if row.get('id') == manifest['camera_id']), None)
    camera_record = manifest['camera']
    if isinstance(camera_record, str):
        if camera_record != 'camera.json':
            raise ValueError('Invalid first-build camera artifact')
        camera_record = _json(store.root, folder / camera_record)
    recorded_camera = camera_record.get('camera', camera_record)
    # View labels and coverage requirements are interpreted from the program.
    # The camera pose, projection and exposure must match the rendered preview.
    declared_camera = camera or {}
    differing = sorted(key for key in declared_camera.keys() | recorded_camera.keys()
                       if key not in _CAMERA_REVIEW_FIELDS and (
                           key not in declared_camera or key not in recorded_camera
                           or declared_camera[key] != recorded_camera[key]))
    if not camera or differing:
        raise ValueError(f"First-build camera disagrees with the SceneProgram "
                         f"({manifest['camera_id']}: {', '.join(differing) or 'missing camera'})")
    reference = design / 'layout_reference.png'
    if manifest['rgb'] != 'rgb.png' or manifest['object_ids'] != 'object_ids.png':
        raise ValueError('Expected adjacent RGB and object-ID files')
    from capabilities.scene_authoring.task_scene_coverage import COVERAGE_SCHEMA, boundary_issues
    coverage = None if threejs else manifest.get('coverage')
    coverage_required = bool(threejs or program.get('rooms') or
                             layout['instance_analysis'].get('environment_coverage_required'))
    if coverage_required and not threejs and (coverage or {}).get('schema') != COVERAGE_SCHEMA:
        raise ValueError('Render the complete SceneProgram with builder.require_environment_coverage() '
                         'and submit the new manifest for review')
    check_environment = bool(coverage or coverage_required)
    environment_issues = boundary_issues(program) if check_environment else []
    asset_issues = []
    if not threejs and check_environment and (coverage or {}).get('schema') == COVERAGE_SCHEMA:
        from capabilities.scene_authoring.validation.first_build_assets import inspect_asset_design
        asset_issues = inspect_asset_design(store.root, program, manifest, access=current_access(),
                                            engine=store.repo.engine)
    if environment_issues:
        coverage = {**(coverage or {}), 'passed': False, 'issues': environment_issues}
    elif coverage_required:
        from capabilities.scene_authoring.task_scene_render import replay_coverage
        source = _json(store.root, folder / 'render_source.json')
        if source.get('scene_id') != program['scene_id']:
            raise ValueError('Coverage replay geometry belongs to another scene')
        coverage = replay_coverage(folder, source, program, manifest['width'], manifest['height'])
    environment_failed = bool(coverage) and coverage.get('passed') is not True
    if environment_failed or asset_issues:
        return {
            'status': 'environment_needs_repair' if environment_failed else 'assets_need_repair',
            'environment_coverage': coverage,
            'asset_issues': asset_issues,
            'approved_refinements': [],
        }
    visual_checks = None
    if threejs:
        visual_checks, visual_issues = review_threejs_views(root=store.root, folder=folder, program=program,
            manifest=manifest, checks=value.get('visual_checks'), defects=value.get('defects') or [])
        if visual_issues:
            return {'status': 'visual_needs_repair', 'visual_checks': visual_checks,
                    'visual_issues': visual_issues, 'approved_refinements': [], 'environment_coverage': coverage}
    sam_ids = value.get('reference_sam_task_id'), value.get('render_sam_task_id')
    use_sam = any(sam_ids) or not threejs or bool(value.get('defects'))
    if use_sam:
        rgb_ref, prompted_ref, reference_masks = _sam_result(store, sam_ids[0], reference)
        rgb_build, prompted_build, build_masks = _sam_result(store, sam_ids[1], folder / 'rgb.png')
    else:
        rgb_build = _image(store.root, folder / 'rgb.png', 'RGB')
    from capabilities.capture.quality import exposure_statistics
    preview_exposure = exposure_statistics(rgb_build)
    if preview_exposure['reason']:
        raise ValueError(f"First-build RGB is {preview_exposure['reason']}. Re-render the authored scene "
                         "before comparing object silhouettes and materials.")
    ids = _image(store.root, folder / 'object_ids.png')
    if ids.ndim != 2 or ids.shape != rgb_build.shape[:2] or ids.shape != (manifest['height'], manifest['width']):
        raise ValueError('First-build RGB, object IDs and camera canvas disagree')
    rows = manifest.get('objects', manifest.get('object_table', []))
    mapping = {row['object_id']: row['pixel_id'] for row in rows if row.get('object_id') is not None}
    objects = {row['id'] for row in program['objects']}
    if set(mapping) != objects or len(set(mapping.values())) != len(objects) or 0 in mapping.values():
        raise ValueError('Object-ID image table must identify each authored object exactly once')
    if not set(np.unique(ids)).issubset({0, *mapping.values()}):
        raise ValueError('Object-ID image contains unknown labels')
    comparisons = {}
    if use_sam:
        if sam_ids[0] == sam_ids[1]:
            raise ValueError('Reference and render comparison need two distinct SAM3 tasks')
        if prompted_ref != prompted_build or not prompted_ref <= objects:
            raise ValueError('Compare the same authored object IDs on the two images')
        comparisons = {oid: _comparison(store.root, (reference_masks.get(oid), build_masks.get(oid)),
                       (rgb_ref, rgb_build), ids == mapping[oid],
                                        prefer_native_owner=bool(coverage and coverage.get('schema') == COVERAGE_SCHEMA))
                       for oid in sorted(prompted_ref)}
    defects = value.get('defects')
    if not isinstance(defects, list):
        raise ValueError('Provide a defects list, including an empty list for an accepted first build')
    approved = {}
    for defect in defects:
        oid, reason = defect.get('object_id'), defect.get('reason')
        stats = comparisons.get(oid)
        if oid in approved or not isinstance(reason, str) or not reason.strip() or not stats:
            raise ValueError('Each refinement needs a unique compared object ID and an observed defect')
        if ((stats.get('render_mask_basis') != 'authored_first_build_pixel_ids'
             and stats.get('render_object_fraction', 0) < .5) or
                'silhouette_iou' not in stats or
                (stats['silhouette_iou'] > .80 and stats['median_rgb_distance'] < 50)):
            raise ValueError(f'{oid}: the two masks do not establish a correct-object shape or appearance discrepancy')
        approved[oid] = {'object_id': oid, 'reason': reason, 'source_mask': stats['reference_mask']}
    review_id = uuid4().hex
    result = {'review_id': review_id, 'design_task_id': design_id, 'scene_id': program['scene_id'],
              'camera_id': camera['id'], 'source_image': str(reference), 'comparisons': comparisons,
              'approved_refinements': list(approved.values()),
              'first_build_exposure': preview_exposure,
              **({'renderer': 'threejs', 'visual_checks': visual_checks} if threejs else {}),
              **({'environment_coverage': coverage} if coverage else {}),
              'reference_sam_task_id': sam_ids[0],
              'render_sam_task_id': sam_ids[1], 'first_build_manifest_path': str(manifest_path)}
    from capabilities.asset_generation.generation import GenerationTools
    tools = GenerationTools(store.root, engine=store.repo.engine)
    first_imports = {}
    first_registered = {}
    for row in manifest.get('mesh_imports', []):
        if row['object_id'] not in objects:
            raise ValueError('First-build mesh import has no authored object ID')
        if row.get('asset_id'):
            from capabilities.asset_generation.asset_access import registered_asset_path, registered_asset_record

            identity = row['asset_id']
            record = registered_asset_record(store.root, identity, access=current_access(), engine=store.repo.engine)
            original = record.get('provenance', {}).get('input', {}).get('path')
            candidate = workspace_path(str(folder / row['mesh']))
            canonical = registered_asset_path(store.root, identity, 'asset.glb', access=current_access(), engine=store.repo.engine)
            sources = [canonical, Path(original)] if original else [canonical]
            if (not candidate.is_relative_to(folder) or not any(
                    source.is_file() and filecmp.cmp(candidate, source, shallow=False) for source in sources)):
                raise ValueError(f"{row['object_id']}: preview GLB does not match the registered asset")
            first_registered[row['object_id']] = identity
            continue
        mesh = Path(row['request']['source_mesh'])
        if not mesh.is_absolute():
            # Renderer paths may be relative to its task cwd or manifest directory.
            local_mesh = folder / mesh
            mesh = local_mesh if local_mesh.is_file() else workspace_path(str(mesh))
        mesh = workspace_path(str(mesh))
        if not mesh.is_relative_to(folder) or mesh.suffix.lower() != '.glb':
            raise ValueError('First-build mesh import must come from its own render directory')
        first_imports[row['object_id']] = str(tools.source_path(str(mesh)))
    if threejs and not (folder / 'threejs_source.json').is_file():
        raise ValueError('Three.js first-build review requires the original publication source receipt')
    if threejs:
        from capabilities.threejs.capture import freeze_project

        project = design / 'first_build_reviews' / review_id / 'threejs'
        result['threejs_capture'] = freeze_project(
            store.root, folder, project, manifest, source)
        if manifest.get('program') == 'scene_program.json':
            result['capture_scene_program_path'] = str(folder / 'scene_program.json')
    write_json(design / 'first_build_reviews' / (review_id + '.json'),
               {**result, 'program': program, 'first_build_imports': first_imports,
                'first_build_registered_assets': first_registered})
    return result


def load_review(store, design_id, review_id):
    if not isinstance(review_id, str) or not re.fullmatch(r'[a-f0-9]{32}', review_id):
        raise ValueError('Invalid first_build_review_id')
    design = design_directory(store, {'mode': 'reference', 'design_task_id': design_id})
    return _json(store.root, design / 'first_build_reviews' / (review_id + '.json'))


def bind_reviewed_generation(store, parameters):
    design_id = parameters.get('design_task_id')
    review_id = parameters.get('first_build_review_id')
    if not design_id and not review_id:
        return
    if not design_id or not review_id:
        raise ValueError('Reviewed refinement requires both design_task_id and first_build_review_id')
    review = load_review(store, design_id, review_id)
    allowed = {row['object_id']: row for row in review['approved_refinements']}
    if Path(parameters['source_image']).resolve() != Path(review['source_image']).resolve():
        raise ValueError('Reviewed refinement must use the original design reference')
    for item in parameters['objects']:
        row = allowed.get(item['object_id'])
        if not row or item['source_mask'] != row['source_mask']:
            raise ValueError('Refinement object and mask must match an approved first-build defect')
        if item.get('remesh') or item.get('trellis_profile') not in {None, 'standard', 'native1024', 'detail'}:
            raise ValueError('Reviewed refinement uses native TRELLIS PBR generation with the original mask')


def record_reviewed_asset(store, parameters, asset, task_id):
    """Bind even a reused registered asset to this completed object reconstruction."""
    design = design_directory(store, {'mode': 'reference', 'design_task_id': parameters['design_task_id']})
    directory = design / 'first_build_reviews' / parameters['first_build_review_id'] / 'assets'
    write_json(directory / asset['object_id'] / (asset['asset_id'] + '.json'),
               {'object_id': asset['object_id'], 'asset_id': asset['asset_id'], 'task_id': task_id})


def _threejs_program(program):
    """Translate authoring metadata and color literals at the Three.js boundary."""
    value = {key: item for key, item in program.items() if key not in {'summary', 'revision_history'}}
    provenance = value.get('provenance')
    sources = provenance.get('sources') if isinstance(provenance, dict) else None
    plan = next((row for row in sources if isinstance(row, dict) and row.get('kind') == 'scene_plan'), {}) if isinstance(sources, list) else {}
    for field, key in (('scene_design_id', 'scene_design_id'), ('scene_plan', 'path')):
        if field in value and value[field] == plan.get(key):
            value.pop(field)
    if isinstance(lights := value.get('lights'), list):
        def light_color(row):
            color = row.get('color') if isinstance(row, dict) else None
            if isinstance(color, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', color):
                def linear(channel):
                    srgb = int(channel, 16) / 255
                    return srgb / 12.92 if srgb <= .04045 else ((srgb + .055) / 1.055) ** 2.4

                return {**row, 'color': [linear(color[i:i + 2]) for i in (1, 3, 5)]}
            return row
        value['lights'] = [light_color(row) for row in lights]
    if isinstance(cameras := value.get('cameras'), list):
        room_rows = value.get('rooms')
        rooms = {row['id'] for row in room_rows if isinstance(row, dict) and isinstance(row.get('id'), str)} if isinstance(room_rows, list) else set()
        value['cameras'] = [
            {key: item for key, item in row.items() if key != 'room_id'}
            if isinstance(row, dict) and isinstance(row.get('room_id'), str) and row['room_id'] in rooms
            else row for row in cameras
        ]
    return value


def _register_reviewed_mesh(root, review_dir, review_id, object_row, original_mesh):
    from capabilities.asset_generation.generation import GenerationTools
    from capabilities.asset_generation.generation import _file_record
    from capabilities.asset_generation.publication import _published
    from capabilities.asset_generation.mesh_input import validate_mesh_input
    from storage.file_lock import file_lock
    from storage.files import safe_path
    from capabilities.scene_authoring.contracts.scene_program import SCENE_OBJECT_ID

    if not re.fullmatch(SCENE_OBJECT_ID, object_row['id']):
        raise ValueError('Reviewed object needs a valid SceneProgram ID')
    tools = GenerationTools(root)
    source = tools.source_path(original_mesh)
    validate_mesh_input(source)
    if source.suffix.lower() != '.glb':
        raise ValueError('Reviewed Three.js geometry must use GLB')
    work = safe_path(review_dir, f"{review_id}/mesh_imports/{object_row['id']}")
    if tools.access:
        inputs = tools.root / '.generation-inputs' / tools.access.scope.workspace_id
        if source.is_relative_to(inputs):
            relative = source.relative_to(inputs).with_suffix('')
            work = safe_path(tools.root, f'.reviewed-mesh-imports/{tools.access.scope.workspace_id}/{relative}')
    with file_lock(work / 'registration.lock'):
        record = _published(tools, {'label': object_row['label']}, work, source, 'y_up',
                            {'tools': ['mesh_import'], 'input': _file_record(source), 'source_frame': 'y_up'},
                            'imported', authored_glb=True)
    return record['asset_id']


def reviewed_program_document(root, design, review_id):
    """Use the already-frozen authored program when the caller requests no changes."""
    if not isinstance(review_id, str) or not re.fullmatch(r'[a-f0-9]{32}', review_id) or design is None:
        raise ValueError('A SceneProgram path or an approved Three.js design and review is required')
    path = Path(design) / 'first_build_reviews' / (review_id + '.json')
    review = _json(root, path)
    if not review.get('threejs_capture'):
        raise ValueError('This review did not freeze a Three.js project; supply scene_program_path')
    if review.get('approved_refinements'):
        raise ValueError('Bind the approved object replacements in scene_program_path')
    program = review['program']
    return {'schema': 'benchforge.program-submission/v1', 'source_path': str(path),
            'source_bytes': len(json.dumps(program, ensure_ascii=False).encode()),
            'authority': 'reviewed Three.js program; not GT', 'program': program}


def validate_review_program(root, design, review_id, program, *, prepare_imports=False):
    if not isinstance(review_id, str) or not re.fullmatch(r'[a-f0-9]{32}', review_id):
        raise ValueError('Invalid first_build_review_id')
    review_dir = design / 'first_build_reviews'
    review = _json(root, review_dir / (review_id + '.json'))
    first = review['program']
    threejs = review.get('renderer') == 'threejs'
    if threejs:
        first = _threejs_program(first)
        program_fields = _threejs_program(program)
        if prepare_imports:
            program.clear()
            program.update(program_fields)
    else:
        program_fields = program
    if (design / 'layout_reference.json').is_file():
        layout = _json(root, design / 'layout_reference.json')
        if (program.get('rooms') or first.get('rooms')
                or layout.get('instance_analysis', {}).get('environment_coverage_required')):
            from capabilities.scene_authoring.task_scene_coverage import COVERAGE_SCHEMA
            environment = review.get('environment_coverage') or {}
            if environment.get('schema') != COVERAGE_SCHEMA or environment.get('passed') is not True:
                raise ValueError('Re-run first-build coverage and asset review for the corrected program')
    # Revision labels and notes describe publication. The source binding and
    # all scene fields, including the cameras, still identify the reviewed build.
    def scene_fields(value):
        fields = {key: item for key, item in value.items() if key not in ('objects', 'provenance', 'assumptions')}
        if threejs:
            fields['cameras'] = [
                {key: item for key, item in camera.items() if key not in {'label', 'required_object_ids'}}
                for camera in fields['cameras']
            ]
        provenance = {key: item for key, item in value.get('provenance', {}).items()
                      if key not in ('revision', 'notes')}
        if 'sources' in provenance:
            provenance['sources'] = [
                {key: item.get(key) for key in _PLAN_ID_FIELDS}
                if isinstance(item, dict) and item.get('kind') == 'scene_plan' else item
                for item in provenance['sources']
                if not (isinstance(item, dict) and item.get('kind') == 'first_build_review'
                        and item.get('review_id') == review_id)
            ]
        return {**fields, 'provenance': provenance}

    base_fields = scene_fields(first)
    revised_fields = scene_fields(program_fields)
    if base_fields != revised_fields:
        raise ValueError('Object refinement must preserve the SceneProgram camera, scene and environment')
    if threejs:
        for original_camera, new_camera in zip(first['cameras'], program_fields['cameras'], strict=True):
            targets = new_camera.get('required_object_ids', [])
            if 'required_object_ids' in original_camera and (not isinstance(targets, list) or any(
                    target not in targets for target in original_camera['required_object_ids'])):
                raise ValueError('Formal camera coverage must keep the reviewed required objects')
    current = {row['id']: row for row in program['objects']}
    if len(current) != len(program['objects']) or set(current) != {row['id'] for row in first['objects']}:
        raise ValueError('Object refinement must preserve original authored IDs')
    approved = {row['object_id'] for row in review['approved_refinements']}
    # Changing a PBR representation never changes placement, dimensions, physical properties or semantic role.
    visual = {'kind', 'parts', 'generation', 'asset_id', 'mesh_transform', 'appearance', 'material_id',
              'color', 'render_representation'}
    pending_imports = []
    for original in first['objects']:
        oid = original['id']
        revised = current[oid]
        registered = review.get('first_build_registered_assets', {}).get(oid)
        requires_import = registered or oid in review.get('first_build_imports', {})
        if oid not in approved and original == revised and not requires_import:
            continue
        if ({k: v for k, v in original.items() if k not in visual}
                != {k: v for k, v in revised.items() if k not in visual}):
            raise ValueError(f'{oid}: refinement must preserve original object identity and placement')
        asset_id = revised.get('asset_id')
        if (prepare_imports and review.get('threejs_capture') and oid not in approved
                and asset_id is None and revised.get('kind') == 'mesh'):
            if registered:
                revised['asset_id'] = registered
                asset_id = registered
            elif original_mesh := review.get('first_build_imports', {}).get(oid):
                pending_imports.append((revised, original_mesh))
                continue
        if revised.get('kind') != 'mesh' or not re.fullmatch(r'asset_[a-f0-9]{16}', str(asset_id)):
            raise ValueError(f'{oid}: expected a registered mesh from the matching object job')
        if oid in approved:
            association = review_dir / review_id / 'assets' / oid / (asset_id + '.json')
            if not association.is_file() or _json(root, association).get('object_id') != oid:
                raise ValueError(f'{oid}: submitted asset is not the approved reconstruction for this object')
        elif registered:
            if asset_id != registered:
                raise ValueError(f'{oid}: expected the registered asset used in the first build')
        else:
            # Complex first-build meshes are registered for Isaac without model reconstruction.
            original_mesh = review.get('first_build_imports', {}).get(oid)
            if not original_mesh:
                raise ValueError(f'{oid}: an object without a defect must retain its authored representation')
            from capabilities.asset_generation.asset_access import registered_asset_path, registered_asset_record
            registration = registered_asset_record(root, asset_id, access=current_access())
            imported_from = registration.get('provenance', {}).get('input', {}).get('path')
            if registration.get('source') != ['mesh_import'] or imported_from != original_mesh:
                raise ValueError(f'{oid}: required the registered mesh from this same first-build object')
    for row, source in pending_imports:
        row['asset_id'] = _register_reviewed_mesh(root, review_dir, review_id, row, source)
    return frozenset(set(review.get('first_build_imports', ())) - approved) if threejs else frozenset()
