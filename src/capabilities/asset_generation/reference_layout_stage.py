"""Build an editable, image-derived starting layout for scene authoring."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
import json
from pathlib import Path
import zlib

import numpy as np
from PIL import Image
from PIL import ImageDraw

from capabilities.scene_authoring.geometry.reference_layout import analyze_reference_layout, ground_camera_pose, scene_camera_calibration
from capabilities.asset_generation.mesh_appearance import CrossedTreeCards
from capabilities.asset_generation.layout_layers import MAX_LAYERS, image_instances, instance_sources, crop_instance, _complete_at_border
from service_access.openai_client import completion
from capabilities.asset_generation.layout_draft import draft_program, is_floor
from capabilities.scene_authoring.validation.asset_policy import layout_representation
from storage.files import write_json
from service_access.progress import record_progress
from service_access.request_context import RunCancelled, check_cancelled


_DEFAULT_LAYOUT_CAMERA = {
    'position': [0, -8, 4], 'target': [0, 0, 1.2], 'up': [0, 0, 1],
    'focal_length_mm': 24, 'horizontal_aperture_mm': 36,
}


# Sort by image bounding box area and score, and suppress duplicate detection boxes.
def _select_detections(segments, prompt, count, excluded=()):
    candidates = []
    for segment in segments:
        if 'instance_id' in segment or segment.get('text_prompt', segment.get('label')) != prompt:
            continue
        box = segment.get('box')
        if not isinstance(box, list) or len(box) != 4:
            continue
        x0, y0, x1, y1 = box
        if not all(type(value) in (int, float) and np.isfinite(value) for value in box):
            continue
        area = max(0, x1 - x0) * max(0, y1 - y0)
        if area <= 0:
            continue
        score = segment.get('score', 0)
        score = float(score) if type(score) in (int, float) and np.isfinite(score) else 0.0
        candidates.append((score * area, segment))
    candidates.sort(key=lambda row: row[0], reverse=True)

    selected = []
    for _, candidate in candidates:
        x0, y0, x1, y1 = candidate['box']
        duplicate = False
        for prior in (*excluded, *selected):
            px0, py0, px1, py1 = prior['box']
            intersection = max(0, min(x1, px1) - max(x0, px0)) * max(0, min(y1, py1) - max(y0, py0))
            union = ((x1 - x0) * (y1 - y0) + (px1 - px0) * (py1 - py0) - intersection)
            if union and intersection / union > 0.65:
                duplicate = True
                break
        if not duplicate:
            selected.append(candidate)
        if len(selected) == count:
            break
    return selected


# Scale depth arrays to original image size by valid pixel weights, avoiding NaN contamination in interpolation results.
def _align_depth(depth, image_size):
    width, height = image_size
    values = np.asarray(depth, dtype=np.float32)
    if values.ndim == 3 and values.shape[0] == 1:
        values = values[0]
    if values.ndim != 2 or not values.size:
        raise ValueError('FastDA3 output must be a nonempty 2D depth array')
    finite = np.isfinite(values) & (values > 0)
    if not finite.any():
        raise ValueError('FastDA3 output contains no finite positive metric depth')
    if values.shape == (height, width):
        return np.where(finite, values, np.nan), {'source_size': [values.shape[1], values.shape[0]],
                                                  'resampled': False}
    valid = finite.astype(np.float32)
    weighted = np.where(finite, values, 0).astype(np.float32)
    def resize(array):
        return np.asarray(Image.fromarray(array, mode='F').resize(
            (width, height), Image.Resampling.BILINEAR), dtype=np.float32)
    resized_weight = resize(valid)
    resized_values = resize(weighted)
    aligned = np.full((height, width), np.nan, dtype=np.float32)
    usable = resized_weight > 0.5
    aligned[usable] = resized_values[usable] / resized_weight[usable]
    if not np.isfinite(aligned).any():
        raise ValueError('FastDA3 depth could not be aligned to the source image')
    return aligned, {'source_size': [values.shape[1], values.shape[0]], 'resampled': True,
                     'method': 'validity-weighted bilinear resampling'}


# Overlay SAM3 masks and object boxes to provide layout evidence images for visual inspection.
def _write_overlay(image_path, proposals, output):
    with Image.open(image_path) as image:
        base = image.convert('RGBA')
    overlay = Image.new('RGBA', base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for row in proposals:
        seed = zlib.crc32(row['object_id'].encode('utf-8'))
        color = (64 + seed % 160, 64 + (seed >> 8) % 160, 64 + (seed >> 16) % 160)
        mask = row['mask'] > 0
        layer = np.zeros((base.height, base.width, 4), dtype=np.uint8)
        layer[mask] = (*color, 80)
        overlay = Image.alpha_composite(overlay, Image.fromarray(layer, mode='RGBA'))
        draw = ImageDraw.Draw(overlay)
        box = [round(value) for value in row['box']]
        draw.rectangle(box, outline=(*color, 255), width=3)
        label = row['object_id'] + ' · ' + row['label']
        draw.text((box[0] + 3, max(0, box[1] - 16)), label, fill=(*color, 255),
                  stroke_width=1, stroke_fill=(0, 0, 0, 220))
    Image.alpha_composite(base, overlay).convert('RGB').save(output, format='PNG')


# Register a TRELLIS mesh for a single visible instance, preserving the asset access scope of the current task.
def _reconstruct_instance(tools, image, mask_path, item, asset_work, stop, seed, *, context=None, model=None):
    spec = {
        'label': item['label'], 'prompt': item['label'],
        'source_image': str(image), 'source_mask': str(mask_path), 'seed': seed,
    }
    requirements = {key: item[key] for key in ('longest_dimension_range_m', 'requires_articulation', 'support')
                    if key in item}
    if 'segmentation_prompt' in item:
        requirements['prompt'] = item['segmentation_prompt']
    if 'reference_evidence' in item:
        requirements['reference_evidence'] = item['reference_evidence']
    if 'trellis_profile' in item:
        spec['trellis_profile'] = item['trellis_profile']
    if item.get('explicit_trellis_profile'):
        spec['explicit_trellis_profile'] = True
    if getattr(tools, 'access', None) is None:
        return tools.generate_asset(spec, asset_work, stop)
    return tools.generate_asset(spec, asset_work, stop, reuse_requirements=requirements,
                                review_context=context, review_model=model)


# Invoke SAM3 and FastDA3 in parallel to establish object masks and metric depth evidence on the same image.
def _run_image_analysis(tools, image, spec, work, stop, executor):
    from capabilities.asset_generation.generation import generation_defaults

    segmentation = work / 'segmentation'
    depth_output = work / 'depth'
    boxed = [item for item in spec['objects'] if 'box' in item]
    prompts = list(dict.fromkeys(item.get('segmentation_prompt', item['label'])
                                 for item in spec['objects'] if 'box' not in item))
    sam_defaults = generation_defaults('sam3')
    depth_defaults = generation_defaults('depth')
    requests = {
        'sam3': ({'image': str(image), 'output_dir': str(segmentation),
                  'confidence': sam_defaults.get('threshold', 0.2), 'prompts': prompts},
                 work / 'sam3'),
        'depth': ({'image': str(image), 'output_dir': str(depth_output),
                   'input_size': depth_defaults.get('process_res', 1024)},
                  work / 'depth_worker'),
    }
    if boxed:
        with Image.open(image) as reference:
            requests['sam3'][0]['instances'] = image_instances(boxed, reference.size)
    companion_views = [row for row in spec.get('reference_images', []) if row['role'] == 'same_layout']
    if companion_views:
        depth_request = requests['depth'][0]
        image_paths = [str(image), *(row['source_image'] for row in companion_views)]
        depth_request['images'] = image_paths
        cameras = [spec.get('camera'), *(row.get('camera') for row in companion_views)]
        if all(cameras):
            calibration = []
            for path, camera in zip(image_paths, cameras, strict=True):
                with Image.open(path) as rgb:
                    calibration.append(scene_camera_calibration(camera, rgb.size))
            depth_request['multiview_intrinsics'] = [row['intrinsics_px'] for row in calibration]
            depth_request['multiview_extrinsics'] = [
                np.linalg.inv(row['camera_to_world']).tolist() for row in calibration
            ]
    if not prompts:
        del requests['sam3'][0]['prompts']
    depth_request, depth_directory = requests['depth']
    depth_future = executor.submit(tools.execute, 'depth', depth_request, depth_directory, stop)
    sam_request, sam_directory = requests['sam3']
    try:
        sam_result = tools.execute('sam3', sam_request, sam_directory, stop)
    except Exception:
        depth_future.cancel()
        raise
    return sam_result, depth_future, segmentation


def _inspect_crops(group, folder, stop, context, model, *, partial=False):
    ids = [row['object_id'] for row, _, _ in group]
    labels = [row['label'] for row, _, _ in group]
    single = len(ids) == 1
    contract = ('{"missing_parts":""} for this one attached crop. '
                if single else
                '{"objects":[{"object_id":"...","missing_parts":""}]}, one entry for each exact ID. ')
    prompt = ('Inspect each isolated object crop in order. Return only JSON ' + contract +
              'Report clearly severed or missing functional parts, a truncated silhouette or disconnected '
              'fragments that prevent single-image 3D reconstruction. An intact object seen from one '
              'side, a thin pole and ordinary texture variation need no repair. '
              'Use an empty string for a usable crop. '
              + json.dumps(list(zip(ids, labels)), ensure_ascii=False))
    try:
        result = completion(prompt, folder, [src for _, src, _ in group], 1500,
                            stop=stop, context=context, model=model, bounded_review=True)
    except json.JSONDecodeError:
        if partial:
            return {}
        raise
    if single and isinstance(result, dict) and isinstance(result.get('missing_parts'), str):
        return {ids[0]: result['missing_parts'].strip()}
    rows = result.get('objects') if isinstance(result, dict) else result
    found, duplicates = {}, set()
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('object_id'), str):
                continue
            identity = row['object_id']
            if identity not in ids:
                continue
            if identity in found:
                duplicates.add(identity)
            if isinstance(row.get('missing_parts'), str):
                found[identity] = row['missing_parts'].strip()
    for identity in duplicates:
        found.pop(identity)
    if not partial and set(found) != set(ids):
        raise ValueError('Crop inspection did not identify every supplied object')
    return found


def interrupted_reconstruction(result):
    """Recognize older estimates published during stage shutdown."""
    return any(row.get('detail', '').startswith('BenchForge run canceled during ')
               for row in result.get('reconstruction_errors', []))


def _retained_layout_matches(tools, result):
    from capabilities.asset_generation.reconstruction_review import retained_visual_match

    for obj in result.get('objects', []):
        reuse = obj.get('asset_source', {}).get('accepted_visual_reconstruction')
        if reuse and (getattr(tools, 'access', None) is None or not retained_visual_match(
                tools.root, tools.access, tools.engine, obj, {
                    'asset_version_id': reuse['asset_version_id'], 'accepted_visual_reconstruction': reuse})):
            return False
    return True


# Run reference layout analysis using reusable production receipts, register grids, and output per-object placement suggestions.
def prepare_reference_layout(tools, image, spec, directory, stop, *, crop_model=None, context=None):
    image = Path(image).resolve(strict=True)
    directory = Path(directory).resolve()
    work = directory / 'reference_layout'
    work.mkdir(parents=True, exist_ok=True)
    objects = spec['objects']
    contract = {'image': {'path': str(image), 'bytes': image.stat().st_size,
                          'mtime_ns': image.stat().st_mtime_ns},
                'objects': objects, 'camera': spec.get('camera'), 'seed': spec.get('seed', 42)}
    if spec.get('reference_images'):
        contract['reference_images'] = spec['reference_images']
    contract_path = work / 'contract.json'
    if contract_path.is_file() and json.loads(contract_path.read_text(encoding='utf-8')) != contract:
        raise ValueError('reference layout inputs changed; create a new design task')
    write_json(contract_path, contract)
    result_path = work / 'layout_estimate.json'
    if result_path.is_file():
        cached_result = json.loads(result_path.read_text(encoding='utf-8'))
        if (cached_result.get('status') == 'ready' and not interrupted_reconstruction(cached_result)
                and _retained_layout_matches(tools, cached_result)):
            return cached_result
    check_cancelled(stop, 'reference layout')

    record_progress(directory, 'reference_layout', phase='segment_and_depth')
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='layout-depth') as executor:
        sam_result, depth_future, segmentation_dir = _run_image_analysis(
            tools, image, spec, work, stop, executor)
        return _complete_layout(tools, image, spec, directory, work, stop, crop_model, context,
                                result_path, sam_result, depth_future, segmentation_dir)


def _complete_layout(tools, image, spec, directory, work, stop, crop_model, context,
                     result_path, sam_result, depth_future, segmentation_dir):
    objects = spec['objects']
    with Image.open(image) as reference:
        image_size = reference.size

    detections = sam_result.get('segments', [])
    proposals = []
    missing = []
    used_ids = set()
    assigned_detections = []
    for item in objects:
        prompt = item.get('segmentation_prompt', item['label'])
        if 'box' in item:
            selected = [row for row in detections if row.get('instance_id') == item['object_id']][:1]
        else:
            selected = _select_detections(detections, prompt, item['count'], assigned_detections)
        assigned_detections.extend(selected)
        if len(selected) < item['count']:
            missing.append({'object_id': item['object_id'], 'expected': item['count'],
                            'detected': len(selected), 'segmentation_prompt': prompt})
        for index, detection in enumerate(selected, 1):
            object_id = item['object_id'] if item['count'] == 1 else f"{item['object_id']}_{index}"
            if object_id in used_ids:
                raise ValueError(f'layout instance identifier collides after count expansion: {object_id}')
            used_ids.add(object_id)
            mask_path = segmentation_dir / detection['mask']
            if mask_path.is_symlink() or not mask_path.is_file():
                raise ValueError(f'SAM3 mask is unavailable for {object_id}')
            with Image.open(mask_path) as source_mask:
                if source_mask.size != image_size:
                    raise ValueError(f'SAM3 mask dimensions differ from source image for {object_id}')
                mask = np.asarray(source_mask.convert('L'))
            representation, reason = layout_representation(item)
            proposals.append({**{key: item[key] for key in ('occluded_by', 'support', 'dynamic', 'mass_kg',
                              'static_friction', 'dynamic_friction', 'restitution',
                              'longest_dimension_range_m', 'reference_evidence', 'trellis_profile') if key in item},
                              'object_id': object_id, 'group_id': item['object_id'],
                              'label': item['label'], 'segmentation_prompt': prompt,
                              'score': detection.get('score'), 'box': detection['box'],
                              'reference_box': [v / axis for v, axis in zip(detection['box'], image_size * 2)],
                              'mask_path': str(mask_path), 'mask': mask,
                              'representation': representation, 'representation_reason': reason,
                              'requires_articulation': item['requires_articulation'],
                              'seed': item.get('seed', spec.get('seed', 42))})

    if task_layout := spec.get('task_layout'):
        from capabilities.asset_generation.task_layout import geometry_guard

        # Only direct SAM3 mask reversals block reconstruction. DA3 depth is
        # retained for full correspondence and placement once it completes.
        observed = [
            {'object_id': row['object_id'],
             'mask': {'source_path': row['mask_path'], 'bbox_xyxy_px': row['box']}}
            for row in proposals
        ]
        guard = geometry_guard(task_layout, objects, {'image_size': image_size, 'objects': observed,
                                'reference_image': str(image), 'camera_assumption': {'camera': spec['camera']}})
        write_json(directory / 'task_layout_correspondence.json', guard)
        if guard['geometry_guard']['status'] == 'blocked':
            _write_overlay(image, proposals, work / 'layout_estimate_overlay.png')
            raise ValueError('Generated reference reverses a required spatial relation; '
                             'read task_layout_correspondence.json and choose a revised design.')

    from capabilities.asset_generation.trellis_profiles import select_profile

    support_ids = {row.get('support') for row in proposals}
    trellis_rows = [item for item in proposals if item['representation'] == 'trellis']
    for row in trellis_rows:
        if 'trellis_profile' in row:
            row['explicit_trellis_profile'] = True
        elif row.get('reference_evidence'):
            row['trellis_profile'] = select_profile(row, supports_objects=row['object_id'] in support_ids)
    record_progress(directory, 'reference_layout', phase='reconstruct_objects',
                    trellis_objects=len(trellis_rows), native_objects=len(proposals) - len(trellis_rows))
    reconstruction_errors = []
    def build(row, source, mask, inspection):
        check_cancelled(stop, 'reconstruction')
        object_id = row['object_id']
        directory = work / 'assets' / object_id
        asset_source = row['asset_source']
        border_dir = work / 'layers' / str(asset_source['layer']) / ('outpaint_' + object_id)
        if asset_source.get('reference_extent_mask'):
            directory /= 'completed_view'
            border_dir = directory / 'border'
        # Outpainting only changes the appearance input; the pose still uses the original SAM3 mask.
        completed = None
        if asset_source['layer'] < MAX_LAYERS:
            completed = _complete_at_border(tools, asset_source['image'], asset_source['mask'], row,
                                            border_dir, stop, spec.get('seed', 42))
        if completed:
            source, mask = crop_instance(*completed, directory / 'crop_outpaint')
            asset_source.update(crop=str(source), border_completion=str(completed[0]))
            directory /= 'outpaint'
            missing = None if crop_model else ''
        elif inspection is not None:
            missing = inspection.result().get(object_id)
        else:
            missing = None if crop_model else ''
        if missing is None:
            review_folder = work / 'crop_checks_single' / row['object_id']
            missing = _inspect_crops([(row, source, mask)], review_folder, stop, context, crop_model)[row['object_id']]
        if not missing:
            try:
                return _reconstruct_instance(tools, source, mask, row, directory, stop, row['seed'],
                                             context=context, model=crop_model)
            except CrossedTreeCards:
                missing = ('Show a single freestanding tree in a three-quarter view with a distinct trunk '
                           'and a full, rounded crown. Remove all flat backdrop cards and ground patches.')
        directory = directory / 'silhouette_repair'
        fixed = _complete_at_border(tools, source, mask, row, directory, stop,
                                    row['seed'], missing_parts=missing)
        if not fixed:
            raise ValueError('FLUX repair has no SAM3 mask matching the observed object: ' + missing)
        source, mask = crop_instance(*fixed, directory / 'crop')
        if crop_model:
            remaining = _inspect_crops([(row, source, mask)], directory / 'check', stop, context, crop_model)[row['object_id']]
            if remaining:
                raise ValueError('Repaired crop is still incomplete: ' + remaining)
        row['asset_source'].update(original_crop=row['asset_source']['crop'], crop=str(source),
                                   repaired_mask=str(mask), missing_parts=missing, diffusion_completed=True)
        return _reconstruct_instance(tools, source, mask, row, directory, stop, row['seed'],
                                             context=context, model=crop_model)

    pending = {}
    with (ThreadPoolExecutor(max_workers=2, thread_name_prefix='layout-crop-review') as reviewers,
          ThreadPoolExecutor(max_workers=3, thread_name_prefix='layout-trellis') as executor):
        inspections = []
        def submit_layer(batch):
            if depth_future.done():
                depth_future.result()
            for offset in range(0, len(batch), 6):
                group = batch[offset:offset + 6]
                inspection = None
                if crop_model and len(group) > 1:
                    folder = work / 'crop_checks' / group[0][0]['object_id']
                    inspection = reviewers.submit(_inspect_crops, group, folder, stop, context,
                                                  crop_model, partial=True)
                    inspections.append(inspection)
                for row, source, mask in group:
                    pending[executor.submit(build, row, source, mask, inspection)] = row

        try:
            sources, layers = instance_sources(
                tools, image, proposals, work, stop, spec.get('seed', 42), submit_layer)
            for future in as_completed(pending):
                row = pending[future]
                try:
                    registration = future.result()
                except RunCancelled:
                    raise
                except Exception as exc:
                    check_cancelled(stop, 'layout reconstruction')
                    row['reconstruction_status'] = 'failed'
                    row['reconstruction_error'] = str(exc)[:500]
                    reconstruction_errors.append({'object_id': row['object_id'], 'detail': str(exc)[:500]})
                else:
                    row['asset_id'] = registration['asset_id']
                    row['asset_geometry'] = registration.get('geometry', {})
                    row['asset_source']['decision'] = registration.get('reference_asset_decision', {
                        'action': 'registered', 'asset_id': registration['asset_id']})
                    if reused := registration.get('accepted_visual_reconstruction'):
                        row['asset_source']['accepted_visual_reconstruction'] = reused
                    row['reconstruction_status'] = 'registered'
        finally:
            for future in (*pending, *inspections):
                future.cancel()
    check_cancelled(stop, 'layout reconstruction')
    for row in trellis_rows:
        if row['object_id'] not in sources:
            row['reconstruction_status'] = 'unresolved_occlusion'
            reconstruction_errors.append({'object_id': row['object_id'],
                                         'detail': 'No complete instance grounded in the sketch within five layers'})

    depth_result = depth_future.result()
    depth, depth_alignment = _align_depth(
        np.load(depth_result['depth'], allow_pickle=False), image_size)
    if depth_result.get('multiview'):
        depth_alignment['multiview'] = depth_result['multiview']
    aligned_depth_path = work / 'depth_aligned.npy'
    np.save(aligned_depth_path, depth, allow_pickle=False)

    camera = dict(spec.get('camera') or _DEFAULT_LAYOUT_CAMERA)
    projection = {'camera': camera}
    camera_source = 'provided layout.camera' if spec.get('camera') else 'default virtual scene camera'
    if not spec.get('camera') and depth_result.get('intrinsics') is not None:
        coordinates = depth_result.get('intrinsics_coordinates')
        if coordinates == 'processed_image':
            processed_width, processed_height = depth_alignment['source_size']
            sx, sy = image_size[0] / processed_width, image_size[1] / processed_height
        elif coordinates in ('source_image', 'original_image'):
            sx = sy = 1.
        else:
            raise ValueError('Cannot project DA3 intrinsics in unknown image coordinates')
        intrinsics = np.diag([sx, sy, 1.]) @ np.asarray(depth_result['intrinsics'], dtype=float)
        world_pose = scene_camera_calibration(camera, image_size)['camera_to_world']
        camera['focal_length_mm'] = camera['horizontal_aperture_mm'] * float(intrinsics[0, 0]) / image_size[0]
        camera_source = 'FastDA3 estimated intrinsics on the sketch, with a virtual world pose'
        floor = max((row for row in proposals if is_floor(row)), key=lambda r: np.count_nonzero(r['mask']), default=None)
        if floor is not None:
            pose = ground_camera_pose(depth, floor['mask'] > 0, intrinsics)
            if pose is not None:
                position = pose[:3, 3]
                camera.update(position=position.tolist(), target=(position + pose[:3, 2]).tolist(),
                              up=(-pose[:3, 1]).tolist())
                world_pose = pose.tolist()
                camera_source = 'FastDA3 sketch intrinsics and camera height/orientation from the SAM3 floor mask'
        projection = {'intrinsics_px': intrinsics, 'camera_to_world': world_pose}
    geometry_inputs = []
    for row in proposals:
        value = {'object_id': row['object_id'], 'label': row['label'], 'mask': row['mask']}
        if row.get('asset_source', {}).get('reference_extent_mask'):
            with Image.open(row['asset_source']['reference_extent_mask']) as mask:
                value['extent_mask'] = np.asarray(mask.convert('L'))
        bounds = row.get('asset_geometry', {}).get('bounds')
        if row.get('asset_id') and bounds:
            value.update(asset_id=row['asset_id'], mesh_bounds=bounds)
        geometry_inputs.append(value)

    if geometry_inputs:
        estimate = analyze_reference_layout(
            depth, geometry_inputs, image_size,
            depth_type=depth_result['depth_type'], units=depth_result['units'], **projection)
        estimate_by_id = {row['object_id']: row for row in estimate['objects']}
    else:
        estimate = {'schema': 'benchforge.reference-layout/v1', 'authority':
                    'SAM3 masks and FastDA3 predicted depth; estimates only, not GT',
                    'image_size': list(image_size), 'camera': {'source': 'not projected',
                    'world_pose_available': False}, 'metric_scale': {'available': True,
                    'source': 'FastDA3 estimated metric depth'}, 'objects': [],
                    'limits': ['No expected objects were detected by SAM3.']}
        estimate_by_id = {}

    overlay_path = work / 'layout_estimate_overlay.png'
    _write_overlay(image, proposals, overlay_path)

    for row in proposals:
        estimate_row = estimate_by_id.get(row['object_id'], {})
        row.pop('mask', None)
        row['mask'] = {**estimate_row.get('mask', {}), 'source_path': row.pop('mask_path'),
                       'bbox_xyxy_px': row['box']}
        row['depth'] = estimate_row.get('depth', {})
        row['position_estimate'] = {
            key: estimate_row[key] for key in (
                'camera_position_m', 'camera_bearing_deg', 'world_position_m', 'projected_size_m',
                'trellis_fit', 'base_z_if_supported_by_ground_m') if key in estimate_row
        }
        if row.get('asset_id'):
            row['mesh_asset_id'] = row.pop('asset_id')
        row.pop('asset_geometry', None)

    failures = []
    if missing:
        failures.append('SAM3 did not find every requested instance')
    if reconstruction_errors:
        failures.append('TRELLIS reconstruction failed for some detected objects')
    result = {
        **estimate,
        'status': 'partial' if failures else 'ready',
        'gt_source': False,
        'reference_image': str(image),
        'overlay_path': str(overlay_path),
        'depth_evidence': {'source_path': str(depth_result['depth']),
                           'aligned_path': str(aligned_depth_path),
                           'depth_type': depth_result['depth_type'],
                           'units': depth_result['units'], 'alignment': depth_alignment},
        'sam3': {'model': sam_result.get('model'), 'detected_instances': len(detections),
                 'source_path': str(segmentation_dir)},
        'camera_assumption': {'source': camera_source, 'camera': camera},
        'objects': proposals,
        'layers': layers,
        'scene_program_draft': draft_program(proposals, camera, spec.get('title', 'Reference layout'),
                                          image_size=image_size),
        'missing_objects': missing,
        'reconstruction_errors': reconstruction_errors,
        'next_action': 'Use these coordinates and registered asset IDs as the SceneProgram starting point. Preserve the reference camera and relative layout; locally correct collisions, support or severely damaged geometry using evidence.',
        'limitations': [
            'SAM3 masks, FastDA3 metric depth and projected dimensions are predictions, not simulator truth.',
            'A generated reference has no measured camera calibration; default-camera world coordinates are an explicit layout assumption.',
            'Image projections do not identify support contacts, hidden geometry or articulated function.',
            'TRELLIS meshes are reconstructed visual assets with unmeasured physical scale; fit sizes are starting estimates.',
        ],
    }
    check_cancelled(stop, 'layout evidence publication')
    write_json(result_path, result)
    return result
