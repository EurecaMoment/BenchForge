"""Translate verified v2 job artifacts into the existing capture evidence contract."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil

import numpy as np
from PIL import Image

from storage.capture_arrays import load_capture_array, save_capture_array
from capabilities.capture.quality import assess_view
from storage.files import write_json


# Support field reading compatible with both dictionaries and protobuf messages.
def _get(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


# Locate download artifacts uniquely by handle, absolute path suffix, or name, raising errors on ambiguity.
def resolve_artifact(reference, files):
    """Resolve one downloaded file without trusting a server absolute path."""
    if not isinstance(reference, str) or not reference:
        raise ValueError('Isaac Sim result omitted an artifact reference')
    if reference.startswith('artifact://'):
        matches = [item for item in files if item['artifact_id'] == reference.removeprefix('artifact://')]
    else:
        normalized = reference.replace('\\', '/').rstrip('/')
        # Relative paths are the sole identifier: server-side absolute paths ending with them take precedence for exact matches.
        # Avoid ambiguity amplification caused by basename matching of identically named render.png/depth_m.npy files across frames.
        matches = [item for item in files if normalized == item['relative_path']
                   or normalized.endswith('/' + item['relative_path'].lstrip('/'))]
        if not matches:
            # A gateway job can wrap a backend job with another directory ID.
            matches = [item for item in files if '/' in item['relative_path']
                       and normalized.endswith('/' + item['relative_path'].split('/', 1)[1])]
        if not matches:
            matches = [item for item in files if item['name'] == reference]
        if not matches:
            matches = [item for item in files if normalized.endswith('/' + item['name'])]
    if len(matches) != 1:
        raise ValueError('Isaac Sim result references an artifact absent or ambiguous in its manifest')
    return Path(matches[0]['source_path'])


# Extract label names, supporting both server structures: id -> "name" and id -> {"class": "name"}.
def _label_name(value):
    if isinstance(value, dict):
        return str(value.get('class') or value.get('label')
                   or value.get('name') or value)
    return value if isinstance(value, str) else str(value)


# Normalize common structures of server-side semantic labels, ensuring compatibility with legacy classes/instances and flat mappings.
def _labels(labels):
    if not isinstance(labels, dict):
        return {}, {}, None, None
    classes = labels.get('classes') if isinstance(labels.get('classes'), dict) else {}
    instances = labels.get('instances') if isinstance(labels.get('instances'), dict) else {}
    if not classes:
        source = labels.get('idToLabels') or labels.get('labels')
        if not isinstance(source, dict):
            source = {key: value for key, value in labels.items()
                      if isinstance(key, (str, int)) and not isinstance(value, (dict, list))}
        classes = source
    classes = {str(key): _label_name(value) for key, value in classes.items()}
    normalized = {}
    for key, item in instances.items():
        if isinstance(item, dict):
            normalized[str(key)] = str(item.get('prim_path') or item.get('path')
                                       or item.get('label') or item.get('class') or item)
        else:
            normalized[str(key)] = str(item)
    if not normalized:
        normalized = dict(classes)
    depth = labels.get('depth_convention') or labels.get('depthConvention')
    return classes, normalized, depth, labels.get('backend')


# Match object or rigid body identifiers by segmenting label names to avoid merging similar names.
def _label_matches(value, tokens):
    parts = set(re.split(r'[/_.:#\s]+', str(value)))
    return any(token and (token == str(value) or token in parts) for token in tokens)


# Construct camera world matrices under column-vector conventions from world position, target, and up vector.
def _camera_matrix(camera):
    position = np.asarray(camera['position'], dtype=float)
    target = np.asarray(camera['target'], dtype=float)
    up = np.asarray(camera.get('up', [0, 0, 1]), dtype=float)
    backward = position - target
    norm = np.linalg.norm(backward)
    if norm <= 1e-9:
        raise ValueError('Camera position and target must differ')
    backward /= norm
    right = np.cross(up, backward)
    if np.linalg.norm(right) <= 1e-9:
        right = np.cross([0, 1, 0], backward)
    right /= np.linalg.norm(right)
    upward = np.cross(backward, right)
    matrix = np.eye(4)
    matrix[:3, 0], matrix[:3, 1], matrix[:3, 2], matrix[:3, 3] = right, upward, backward, position
    return matrix


# World transformation matrix using quaternion-to-column-vector convention.
def _quaternion_matrix(values):
    if len(values) < 7:
        raise ValueError('Body pose needs seven values')
    x, y, z, w = (float(value) for value in values[3:7])
    norm = math.sqrt(x * x + y * y + z * z + w * w)
    if norm <= 1e-12:
        x, y, z, w = 0.0, 0.0, 0.0, 1.0
    else:
        x, y, z, w = x / norm, y / norm, z / norm, w / norm
    matrix = np.eye(4)
    matrix[:3, :3] = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                      [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                      [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    matrix[:3, 3] = [float(value) for value in values[:3]]
    return matrix


# Write final rigid body poses back to declared entity geometry, reporting post-simulation centers and bounding boxes.
def entities_from_job(program, job, plan):
    poses = {_get(body, 'id'): _get(body, 'pose_xyzw') for body in _get(job, 'bodies', [])}
    body_extents = {}
    for body in plan.get('bodies') or []:
        body_id = body.get('id')
        if 'size' in body:
            size = body['size']
            body_extents[body_id] = np.asarray([size['x'], size['y'], size['z']], dtype=float)
        elif 'radius' in body:
            radius = float(body['radius'])
            body_extents[body_id] = np.asarray([2 * radius] * 3, dtype=float)
    entities = {}
    dynamic = {entity['id']: entity['dynamic'] for entity in plan['entities'].values()}
    for identity, entity in plan['entities'].items():
        body_ids = entity.get('body_ids') or [identity]
        parts, lows, highs = [], [], []
        for body_id in body_ids:
            pose = poses.get(body_id)
            if pose is None:
                raise ValueError('Isaac Sim job omitted the final pose for ' + body_id)
            matrix = _quaternion_matrix(pose)
            # Each part of a composite has its own dimensions; only single rigid-body entities use the entity envelope.
            size = body_extents.get(body_id)
            if size is None:
                size = np.asarray(entity['size'], dtype=float)
            half = np.abs(matrix[:3, :3]) @ (size / 2)
            center = matrix[:3, 3] + matrix[:3, :3] @ np.asarray(entity.get('mesh_local_center', [0, 0, 0]))
            low = center - half
            high = center + half
            lows.append(low)
            highs.append(high)
            parts.append({'body_id': body_id, 'world_transform': matrix.tolist(),
                          'current_center': center.tolist()})
        low, high = np.min(lows, axis=0), np.max(highs, axis=0)
        root = np.eye(4)
        angle = math.radians(float(entity.get('yaw_deg') or 0))
        root[:3, :3] = [[math.cos(angle), -math.sin(angle), 0],
                        [math.sin(angle), math.cos(angle), 0], [0, 0, 1]]
        root[:3, 3] = np.asarray(entity['center'], dtype=float)
        if len(parts) == 1:
            root = np.asarray(parts[0]['world_transform']).copy()
            root[:3, 3] = parts[0]['current_center']
        record = {key: value for key, value in entity.items() if key != 'body_ids'}
        record.update({'body_ids': body_ids,
            'world_transform': root.tolist(),
            'world_transform_convention': 'column vector; translation in last column; local to world meters',
            'world_aabb': {'min': low.tolist(), 'max': high.tolist()},
            'current_center': ((low + high) / 2).tolist(),
            'settled_center': ((low + high) / 2).tolist(),
            'bounds_status': 'declared_geometry_after_simulated_pose',
            'collision': {'paths': body_ids, 'source': 'v2 BodyState final pose'},
            'geometry_parts': {'source': 'v2 BodySpec submission',
                               'coordinate_frame': 'world_meters', 'parts': parts},
            'static_body_semantics': None if dynamic.get(identity) else 'upstream_default'})
        entities[identity] = record
    return entities


# Aggregate final rigid body linear and angular velocities, reporting stable states and simulation timestamps via explicit thresholds.
def physics_summary(job, steps, dt, plan=None):
    bodies = _get(job, 'bodies', [])
    speeds = [math.sqrt(sum(float(value) ** 2 for value in list(_get(body, 'velocity', []))[:3]))
              for body in bodies]
    angular = [math.sqrt(sum(float(value) ** 2 for value in list(_get(body, 'velocity', []))[3:6]))
               for body in bodies]
    dynamic = (sum(1 for entity in plan['entities'].values() if entity['dynamic'])
               if plan else len(bodies))
    return {'steps': int(steps), 'dt': dt,
            'stable': all(value <= .03 for value in speeds)
            and all(value <= .1 for value in angular),
            'dynamic_bodies': dynamic, 'max_speed_m_s': max(speeds, default=0),
            'max_angular_speed_rad_s': max(angular, default=0), 'physics_tick': steps,
            'device': _get(job, 'physics_device') or None,
            'simulation_seconds': _get(job, 'simulation_seconds'),
            'setup_seconds': _get(job, 'setup_seconds'),
            'physics_seconds': _get(job, 'physics_seconds'),
            'basis': 'isaacsim_rpc.v1 final BodyState velocities after simulation'}


# Read .npy or single-array .npz files, preserving the original data types of server-side arrays.
def _load_array(path):
    loaded = load_capture_array(path)
    if hasattr(loaded, 'files'):
        if len(loaded.files) != 1:
            raise ValueError('Isaac Sim annotation archive must contain one array')
        return np.asarray(loaded[loaded.files[0]])
    return np.asarray(loaded)



def instance_annotations(frame, files):
    labels = json.loads(resolve_artifact(frame['instance_labels'], files).read_text())
    paths = {str(key): str(row.get('prim_path') if isinstance(row, dict) else row)
             for key, row in labels['idToLabels'].items()}
    instance = _load_array(resolve_artifact(frame['instance_ids'], files))
    return instance, paths


def snapshot_depth(frame, files, labels, view_id, step):
    depth_convention = _labels(labels)[2]
    if not depth_convention and frame.get('annotations'):
        observation = json.loads(resolve_artifact(frame['annotations'], files).read_text())
        if observation['view_id'] != view_id or observation['frame'] != step:
            raise ValueError('Depth annotation belongs to a different view or frame')
        depth_convention = observation['depth_convention']
    if not depth_convention:
        raise ValueError('Snapshot depth annotation omitted its measurement convention')
    return _load_array(resolve_artifact(frame['depth_m'], files)), depth_convention


# Save RGB, depth, and semantic arrays per frame, generating evidence frame records consistent with downstream consumers.
def frame_evidence(frame, files, camera_index, camera, program, plan, output, *,
                   canonical, physics_tick, dt, job=None, render=None):
    output = Path(output)
    step = int(_get(frame, 'frame', 0))
    frame_id = (f'view_{camera_index}' if canonical
                else f'process_view_{camera_index}_step_{step:06d}')
    prefix = output / frame_id
    image = resolve_artifact(_get(frame, 'image'), files)
    semantic_file = resolve_artifact(_get(frame, 'semantic_ids'), files)
    labels_file = resolve_artifact(_get(frame, 'semantic_labels'), files)
    labels = json.loads(labels_file.read_text())
    classes, _, _, backend = _labels(labels)
    depth, depth_convention = snapshot_depth(frame, files, labels, f'view_{camera_index}', step)
    instance, instances = instance_annotations(frame, files)
    calibration = json.loads(resolve_artifact(frame['camera'], files).read_text())
    if calibration['id'] != f'view_{camera_index}' or calibration['frame'] != step:
        raise ValueError('Camera calibration belongs to a different view or frame')
    semantic = _load_array(semantic_file)
    if semantic.shape != depth.shape or instance.shape != depth.shape:
        raise ValueError('Isaac Sim depth and semantic arrays disagree')
    save_capture_array(str(prefix) + '_depth.npy', depth)
    save_capture_array(str(prefix) + '_semantic.npy', semantic)
    save_capture_array(str(prefix) + '_instance.npy', instance)
    shutil.copyfile(image, str(prefix) + '.png')
    height, width = semantic.shape
    with Image.open(image) as opened:
        if opened.size != (width, height):
            raise ValueError('Isaac Sim image and annotation resolution disagree')
        if opened.size != (plan['render']['size'],) * 2:
            raise ValueError('Snapshot image resolution differs from the requested render size')
        rgb = np.asarray(opened.convert('RGB'))
    objects = []
    for entity in plan['entities'].values():
        names = set(entity.get('body_ids') or [entity['id']])
        prims = [body.prim_path for body in job.bodies if body.id in names]
        ids = [int(key) for key, path in instances.items()
               if any(path == prim or path.startswith(prim + '/') for prim in prims)]
        mask = np.isin(instance, ids)
        ys, xs = np.where(mask)
        if len(xs) < 30:
            continue
        values = depth[mask]
        values = values[np.isfinite(values) & (values > 0)]
        objects.append({'object_id': entity['id'], 'label': entity.get('label'),
            'mask': {'area_px': int(len(xs))}, 'confidence': {'value': 1.0},
            'valid_for_question_generation': True,
            'depth_z_median': float(np.median(values)) if len(values) else None,
            'bbox_2d': {'xyxy': [int(xs.min()), int(ys.min()),
                                 int(xs.max() + 1), int(ys.max() + 1)]}})
    matrix = np.asarray(calibration['usd_camera_to_world'], dtype=float)
    if matrix.shape != (4, 4) or calibration['width'] != width or calibration['height'] != height:
        raise ValueError('Camera calibration does not match captured dimensions')
    quality = assess_view(rgb, depth, objects, photometry=frame.get('photometry'))
    render = render or {}
    native_rtx = bool(job.native_rtx)
    render_settings = {'resolution': [width, height], 'native_rtx': native_rtx,
                       'cpu_fallback': bool(render.get('cpu_fallback', job.cpu_fallback)),
                       'replicator': native_rtx, 'fov_degrees': calibration['fov_y_degrees']}
    for key, value in (('renderer', render.get('renderer') or job.render.renderer),
                       ('render_backend', labels.get('render_backend') or render.get('render_backend') or job.render.backend),
                       ('requested_spp', render.get('requested_spp') or job.render.requested_spp or plan['render']['spp']),
                       ('rt_subframes', render.get('rt_subframes') or job.render.rt_subframes)):
        if value:
            render_settings[key] = value
    for view_render in render.get('frames', []):
        if view_render.get('view_id') == calibration['id']:
            for key in ('renderer', 'render_backend', 'cpu_fallback'):
                if key in view_render:
                    render_settings[key] = view_render[key]
            if view_render.get('spp'):
                render_settings['samples_per_pixel'] = view_render['spp']
    result = {'frame_id': frame_id, 'image': frame_id + '.png',
        'image_size': {'width': width, 'height': height},
        'step_id': step,
        'timestamp_sim': (step * dt if step is not None and dt is not None else None),
        'camera': {'position': matrix[:3, 3].tolist(), 'up': matrix[:3, 1].tolist(),
            'target': (matrix[:3, 3] - matrix[:3, 2]).tolist(),
            'T_world_camera_usd': matrix.T.tolist(), 'matrix_layout': 'usd_row_vectors',
            'convention': 'USD camera -Z forward +Y up',
            'K': calibration['K'], 'K_basis': 'rendered camera',
            'fov_source': 'rendered_camera',
            'declared_fov_degrees': camera.get('fov_degrees'),
            'projection': 'perspective',
            'depth_convention': depth_convention,
            'render_product_resolution': {'width': width, 'height': height},
            'meters_per_scene_unit': 1.0,
            'camera_path': calibration.get('prim_path'), 'view_id': calibration['id'],
            'pixel_center_offset_px': [.5, .5],
            'pixel_coordinates': 'upper-left pixel boundary is (0,0); pixel centers are (u+0.5,v+0.5)',
            'calibration_source': 'simulator_camera_receipt'},
        'objects': objects, 'rgb_std': quality['rgb_std'], 'quality': quality,
        'depth_kind': 'optical_axis_z_m', 'depth_unit': 'meter',
        'semantic_info': {'idToLabels': classes},
        'instance_info': {'idToLabels': instances},
        'native_rtx': native_rtx, 'render_settings': render_settings,
        'annotation_backend': backend or 'isaacsim_rpc.v1',
        'instance_source': 'native_instance_ids',
        'fov_degrees': calibration['fov_y_degrees']}
    write_json(Path(str(prefix) + '.json'), result)
    return result
