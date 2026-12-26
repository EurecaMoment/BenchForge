"""Translate native A100 receipts into the existing capture evidence contract."""
from itertools import product
import json
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np
from PIL import Image

from storage.files import write_json
from storage.capture_arrays import load_capture_array, save_capture_array
from capabilities.capture.quality import assess_view


# Select evidence from downloaded files using only artifact handles owned by the current task.
def resolve_artifact(reference, files):
    """Only job-owned artifact handles can select a downloaded file."""
    if not isinstance(reference, str) or not reference.startswith('artifact://'):
        raise ValueError('Native result did not supply a job artifact handle')
    matches = [item for item in files if item['artifact_id'] == reference.removeprefix('artifact://')]
    if len(matches) != 1:
        raise ValueError('Native result references an artifact absent from its manifest')
    return Path(matches[0]['source_path'])


# Extract entity facts from post-native-simulation transforms and colliders, keeping uploaded geometry records immutable.
def measured_entities(compiled, prims):
    """Use native post-step transforms/colliders; uploaded geometry stays immutable."""
    by_path = {row['path']: row for row in prims}
    entities = {}
    for identity, declared in compiled['entities'].items():
        root = declared['prim_path']
        source = by_path.get(root, {})
        transform = source.get('world_matrix')
        if transform is None:
            raise ValueError('Native inspection omitted entity transform: ' + root)
        parts, boxes, colliders = [], [], []
        for part in declared.get('geometry_parts', []):
            prim = by_path.get(part['prim_path'], {})
            matrix = np.asarray(prim.get('world_matrix'), dtype=float)
            if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
                raise ValueError('Native part transform is absent: ' + part['prim_path'])
            attrs = prim.get('attributes', {})
            if 'PhysicsCollisionAPI' not in prim.get('apis', []) or attrs.get('physics:collisionEnabled') not in ('True', 'true', '1'):
                raise ValueError('Native collider is absent: ' + part['prim_path'])
            colliders.append(part['prim_path'])
            if part['shape'] == 'mesh':
                points = np.asarray(part['vertices'], dtype=float)
            else:
                # The native inspector supplies actual unscaled primitive sizes.
                if part['shape'] == 'box':
                    extent = [float(attrs.get('size', 2))] * 3
                elif part['shape'] == 'sphere':
                    extent = [2 * float(attrs.get('radius', 1))] * 3
                else:
                    extent = [2 * float(attrs.get('radius', 1))] * 2 + [float(attrs.get('height', 2))]
                points = np.asarray(list(product(*[(-value / 2, value / 2) for value in extent])))
            world = points @ matrix[:3, :3] + matrix[3, :3]
            if part['shape'] in ('sphere', 'cylinder'):
                axes = matrix[:3, :3] * (np.asarray(extent) / 2)[:, None]
                radius = (np.linalg.norm(axes, axis=0) if part['shape'] == 'sphere'
                          else np.linalg.norm(axes[:2], axis=0) + np.abs(axes[2]))
                boxes.append((matrix[3, :3] - radius, matrix[3, :3] + radius))
            else:
                boxes.append((world.min(axis=0), world.max(axis=0)))
            parts.append({key: value for key, value in part.items() if key != 'vertices'})
        if not boxes:
            # Imported native assets have their own topology. A catalog envelope
            # cannot certify their measured extent: keep that uncertainty explicit.
            entities[identity] = {**{k: v for k, v in declared.items() if k != 'geometry_parts'},
                'world_transform': transform, 'bounds_status': 'requires_native_asset_bounds',
                'collision': {'paths': [row['path'] for row in prims if row['path'].startswith(root + '/')
                    and 'PhysicsCollisionAPI' in row.get('apis', [])]}}
            continue
        low = np.min([item[0] for item in boxes], axis=0)
        high = np.max([item[1] for item in boxes], axis=0)
        entities[identity] = {**{k: v for k, v in declared.items() if k not in ('geometry_parts', 'mesh_transform')},
            'world_transform': transform, 'world_transform_convention': 'USD row-vector matrix; translation in last row; local to world meters',
            'world_aabb': {'min': low.tolist(), 'max': high.tolist()},
            'current_center': ((low + high) / 2).tolist(), 'settled_center': ((low + high) / 2).tolist(),
            'collision': {'paths': colliders, 'source': 'scene.inspect after physics.step'},
            'geometry_parts': {'source': 'executed_primitive_construction',
                'coordinate_frame': 'entity_local_meters', 'parts': parts}}
    return entities


# Aggregate native rigid body linear and angular velocities, reporting stable states and simulation timestamps via explicit thresholds.
def physics_summary(observation, steps, dt):
    bodies = observation.get('bodies', [])
    speeds = [float(np.linalg.norm(body['linear_velocity_world_m_s'])) for body in bodies]
    angular = [float(np.linalg.norm(body['angular_velocity_world_rad_s'])) for body in bodies]
    return {'steps': int(steps), 'dt': dt, 'stable': all(value <= .03 for value in speeds)
            and all(value <= .1 for value in angular), 'dynamic_bodies': len(bodies),
            'max_speed_m_s': max(speeds, default=0), 'max_angular_speed_rad_s': max(angular, default=0),
            'physics_tick': observation.get('physics_tick'), 'device': observation.get('device'),
            'cpu_fallback': observation.get('cpu_fallback'),
            'basis': 'native rigid body velocities measured after settling. Static geometry is assessed by bounds and support checks'}


def render_metadata(frame, capture=None):
    """Preserve the renderer's actual backend, including per-frame CPU fallback."""
    keys = ('renderer', 'render_backend', 'native_rtx', 'cpu_fallback', 'replicator', 'path_bounces',
            'render_mode', 'requested_spp', 'raster_strategy', 'render_timings_ms', 'rgb_denoise',
            'geometry_only', 'image_kind', 'camera_library_abi', 'primary_surface_visibility')
    result = {key: value for source in (capture or {}, frame)
              for key, value in source.items() if key in keys}
    if 'spp' in frame:
        result['samples_per_pixel'] = frame['spp']
    if 'resolution' in frame:
        result['resolution'] = frame['resolution']
    return result


def common_render_metadata(frames):
    """Summarize only settings shared by every retained native frame."""
    values = [frame.get('render_settings', {}) for frame in frames]
    if not values:
        return {}
    common = {key: value for key, value in values[0].items()
              if all(key in row and row[key] == value for row in values[1:])}
    if any(row != values[0] for row in values[1:]):
        common['varies_by_frame'] = True
    return common


# Save native RGB and annotation arrays, combining camera and object records to form single-frame collection evidence.
def save_frame(frame, files, index, program, output, *, physics_tick=None, dt=None, denoise_rgb=False,
               visual=None, visual_witness=None, targets=(), environment_program=None):
    prefix = output / f'view_{index}'
    image = resolve_artifact(frame['image'], files)
    annotations = frame.get('annotations', {})
    arrays = resolve_artifact(annotations.get('arrays'), files)
    labels_file = resolve_artifact(annotations.get('labels'), files)
    labels = json.loads(labels_file.read_text())
    with load_capture_array(arrays) as data:
        pixels = {name: data[name] for name in
                  ('depth_m', 'semantic_id', 'instance_id', 'normal_world', 'range_m', 'valid')}
    instances, depth = pixels['instance_id'], pixels['depth_m']
    native_coverage_pixels = (depth, pixels['valid']) if environment_program is not None else None
    exposure_instances = instances
    exposure_labels = labels['instances']
    width, height = map(int, frame['resolution'])
    focal = width / (2 * np.tan(np.radians(frame['fov_degrees']) / 2))
    if instances.shape != (height, width) or depth.shape != instances.shape:
        raise ValueError('Native annotations and camera readout disagree')
    with Image.open(image) as opened:
        if opened.size != (width, height):
            raise ValueError('Native image and camera readout disagree')
        if frame.get('geometry_only'):
            if visual is None:
                raise ValueError('Native geometry diagnostic cannot be published as RGB')
            rgb = visual[0]
        else:
            rgb = np.asarray(opened.convert('RGB'))
    visual_alignment = None
    visual_fallback = None
    visual_support = None
    if visual is not None:
        from capabilities.threejs.annotations import visual_annotations
        from capabilities.threejs.capture import VisualAlignmentError, verify_alignment

        rendered_rgb, rendered_ids, rendered_depth, descriptor = visual
        if rendered_rgb.shape != (height, width, 3):
            raise ValueError('Three.js RGB and Isaac camera readout disagree')
        try:
            visual_alignment = verify_alignment(rendered_ids, rendered_depth, descriptor, instances, depth, labels,
                                                same_source=True)
        except VisualAlignmentError as error:
            if (not frame.get('geometry_only') and frame.get('render_mode') == 'hybrid'
                    and frame.get('render_backend') == 'tianshu' and frame.get('cpu_fallback') is False):
                # The validated native frame contains matching RGB and metric labels.
                save_alignment_difference(output, index, error, descriptor, rendered_ids, instances, labels)
                visual_fallback = {'source': 'native_hybrid', 'object_id': error.object_id,
                                   'reason': str(error)}
            else:
                try:
                    if visual_witness is None:
                        raise error
                    _, witness_ids, witness_depth, _ = visual_witness()
                    visual_alignment = verify_alignment(witness_ids, witness_depth, descriptor, instances, depth,
                                                        labels, same_source=True)
                    witness = visual_alignment.get(error.object_id, {})
                    if witness.get('iou', 0) < .97:
                        raise error
                    visual_alignment['geometry_witness'] = {'reason': str(error), 'mode': 'two_sided'}
                except VisualAlignmentError as witness_error:
                    save_alignment_difference(output, index, error, descriptor, rendered_ids, instances, labels)
                    raise VisualAlignmentError(f'view_{index} ({frame["camera"]}): {witness_error}',
                                               witness_error.object_id) from witness_error
        except ValueError as error:
            raise ValueError(f'view_{index} ({frame["camera"]}): {error}') from error
    if visual_alignment is not None:
        native_masks = {}
        for key, item in labels['instances'].items():
            path = item['prim_path'].split('/')
            if path[1:4] == ['World', 'Scene', 'Objects'] and len(path) >= 5:
                native_masks.setdefault(path[4], []).append(int(key))
        measured_instances = instances
        exposure_instances = rendered_ids
        exposure_labels = {str(row['pixel_id']): {'prim_path': '/World/Scene/Objects/' + row['id']}
                           for row in descriptor['objects']}
        pixels, labels = visual_annotations(program, descriptor, rendered_ids, rendered_depth, pixels, labels, focal)
        visual_support = {}
        native_valid = pixels['valid']
        for row in descriptor['objects']:
            shown = rendered_ids == row['pixel_id']
            count = int(np.count_nonzero(shown))
            if count:
                supported = int(np.count_nonzero(shown & native_valid))
                native_mask = np.isin(measured_instances, native_masks.get(row['id'], ()))
                union = np.count_nonzero(shown | native_mask)
                iou = float(np.count_nonzero(shown & native_mask) / union)
                visual_support[row['id']] = {'visible_pixels': count, 'native_supported_pixels': supported,
                                             'native_supported_fraction': supported / count, 'original_iou': iou}
        instances, depth = pixels['instance_id'], pixels['depth_m']
        rgb = rendered_rgb
        Image.fromarray(rgb).save(prefix.with_suffix('.png'))
        native_render_settings = render_metadata(frame)
        frame = {**frame, 'renderer': 'Three.js WebGL', 'render_backend': 'swiftshader',
                 'render_mode': 'threejs', 'native_rtx': False, 'cpu_fallback': True, 'photometry': None}
    elif denoise_rgb:
        from capabilities.isaac_sim.rgb_denoise import cpu_denoiser

        started = perf_counter()
        rgb = cpu_denoiser()(rgb)
        denoise_seconds = perf_counter() - started
        # The worker-owned original remains on the native job manifest.
        frame = {**frame, 'rgb_denoise': 'oidn_cpu'}
        Image.fromarray(rgb).save(prefix.with_suffix('.png'))
    else:
        shutil.copyfile(image, prefix.with_suffix('.png'))
    array_channels = {'depth': 'depth_m', 'semantic': 'semantic_id', 'instance': 'instance_id',
                      'normal_world': 'normal_world', 'range': 'range_m', 'valid': 'valid'}
    for channel, source in array_channels.items():
        save_capture_array(str(prefix) + '_' + channel + '.npy', pixels[source])
    objects = []
    for obj in program['objects']:
        root = '/World/Scene/Objects/' + obj['id']
        ids = [int(key) for key, item in labels['instances'].items()
               if item['prim_path'] == root or item['prim_path'].startswith(root + '/')]
        mask = np.isin(instances, ids)
        ys, xs = np.where(mask)
        if len(xs) < 30:
            continue
        values = depth[mask]
        values = values[np.isfinite(values) & (values > 0)]
        support = visual_support.get(obj['id']) if visual_support is not None else None
        confidence = min(support['native_supported_fraction'], support['original_iou']) if support is not None else 1.0
        objects.append({'object_id': obj['id'], 'label': obj['label'],
            'mask': {'area_px': int(len(xs))},
            'confidence': {'value': confidence}, 'valid_for_question_generation': confidence >= .97,
            **({'native_support': support} if support is not None else {}),
            'depth_z_median': float(np.median(values)) if len(values) else None,
            'bbox_2d': {'xyxy': [int(xs.min()), int(ys.min()), int(xs.max()+1), int(ys.max()+1)]}})
    matrix = np.asarray(frame['camera_world'], dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
        raise ValueError('Native camera matrix is absent')
    camera = {'position': matrix[:3, 3].tolist(), 'up': matrix[:3, 1].tolist(),
        'target': (matrix[:3, 3] - matrix[:3, 2]).tolist(),
        'T_world_camera_usd': matrix.T.tolist(), 'matrix_layout': 'usd_row_vectors',
        'convention': 'USD camera -Z forward +Y up',
        'K': [[focal, 0, width / 2], [0, focal, height / 2], [0, 0, 1]],
        'K_basis': 'native rendered horizontal field of view and readout',
        'projection': 'perspective', 'depth_convention': labels['depth_convention'],
        'render_product_resolution': {'width': width, 'height': height},
        'meters_per_scene_unit': 1.0, 'camera_path': frame['camera'],
        'pixel_center_offset_px': [.5, .5],
        'pixel_coordinates': 'upper-left pixel boundary is (0,0); pixel centers are (u+0.5,v+0.5)',
        'calibration_source': 'same native rendered camera matrix, field of view and readout'}
    quality = assess_view(rgb, depth, objects, photometry=frame.get('photometry'))
    quality['native_view_qa_schema'] = 'benchforge.native-view-qa/v2'
    required_ids = set(program['cameras'][index].get('required_object_ids', [])) if index < len(program['cameras']) else set()
    eligible = {obj['object_id'] for obj in objects if obj['valid_for_question_generation']}
    missing = sorted(required_ids - eligible)
    if missing:
        quality['reasons'].append('required_object_native_mask_unverified')
        quality['unverified_required_objects'] = missing
        quality['passed'] = False
    if targets:
        from capabilities.capture.quality import assess_target_exposure
        target_root = {target: '/World/Scene/Objects/' + target for target in targets}
        target_ids = {target: [int(key) for key, item in exposure_labels.items()
                                if item['prim_path'] == root or item['prim_path'].startswith(root + '/')]
                      for target, root in target_root.items()}
        target_quality = assess_target_exposure(rgb, exposure_instances, target_ids, photometry=frame.get('photometry'))
        quality['target_exposure'] = target_quality
        if target_quality['reason'] in ('target_overexposed', 'target_underexposed'):
            quality['reasons'].append(target_quality['reason'])
            quality['passed'] = False
    result = {'frame_id': f'view_{index}', 'image': f'view_{index}.png',
        'image_size': {'width': width, 'height': height},
        'step_id': physics_tick, 'timestamp_sim': physics_tick * dt if physics_tick is not None and dt is not None else None,
        'camera': camera, 'objects': objects, 'rgb_std': quality['rgb_std'], 'quality': quality,
        'depth_kind': 'optical_axis_z_m', 'depth_unit': 'meter',
        'semantic_info': {'idToLabels': labels['classes']},
        'instance_info': {'idToLabels': {key: item['prim_path'] for key, item in labels['instances'].items()}},
        **({'native_rtx': frame['native_rtx']} if 'native_rtx' in frame else {}),
        'render_settings': render_metadata(frame), 'annotation_backend': labels['backend'], 'array_channels': list(array_channels)}
    if native_coverage_pixels is not None:
        from capabilities.scene_authoring.validation.visual_fidelity import native_view_coverage
        native_depth, native_valid = native_coverage_pixels
        result['native_environment_coverage'] = {
            'schema': 'benchforge.native-view-coverage/v3',
            **native_view_coverage(environment_program, camera, native_depth, valid=native_valid)}
    if visual_alignment is not None:
        result['render_settings'] = {'renderer': 'Three.js WebGL', 'render_backend': 'swiftshader',
                                     'render_mode': 'threejs', 'cpu_fallback': True, 'resolution': [width, height]}
        result['native_render_settings'] = native_render_settings
        if not native_render_settings.get('geometry_only'):
            result['native_rgb_source'] = frame['image']
        else:
            result['native_geometry_source'] = frame['image']
        result['rgb_alignment'] = visual_alignment
        result['native_mask_support'] = visual_support
        if descriptor.get('lighting'):
            result['visual_lighting'] = descriptor['lighting']
    elif denoise_rgb:
        result['native_rgb_source'] = frame['image']
        result['rgb_denoise_seconds'] = denoise_seconds
    if visual_fallback is not None:
        result['native_rgb_source'] = frame['image']
        result['visual_alignment_fallback'] = visual_fallback
    write_json(prefix.with_suffix('.json'), result)
    return result


def save_alignment_difference(output, index, error, descriptor, rendered_ids, instances, labels):
    root = '/World/Scene/Objects/' + error.object_id
    pixel_id = next(row['pixel_id'] for row in descriptor['objects'] if row['id'] == error.object_id)
    native_ids = [int(key) for key, item in labels['instances'].items()
                  if item['prim_path'] == root or item['prim_path'].startswith(root + '/')]
    visual_mask = rendered_ids == pixel_id
    native_mask = np.isin(instances, native_ids)
    difference = np.stack((visual_mask & ~native_mask, visual_mask & native_mask,
                           native_mask & ~visual_mask), axis=-1)
    Image.fromarray(difference.astype(np.uint8) * 255).save(
        output.parent / f'view_{index}-alignment.png')
