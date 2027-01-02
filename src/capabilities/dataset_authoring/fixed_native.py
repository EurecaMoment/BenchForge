"""Use the accepted revision and public bindings to replay spatial measurements."""
import math
from pathlib import Path

import numpy as np

from storage.artifacts import read
from storage.capture_arrays import load_capture_array
from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError
from capabilities.dataset_authoring.replay_cache import cached_file
from service_access.production_receipts import retained_references
from capabilities.data_acquisition.measurements.public_measurements import (
    PublicMeasurementError, calibrated_intrinsics, pixel_center_offset,
)


NATIVE_LAYERS = ('scene.usdc', 'native_geometry.usdc')


def has_native_geometry(receipt):
    """Only count layers inventoried alongside the evidence for this revision."""
    if not receipt.get('source_directory'):
        return False
    folder = Path(receipt['source_directory']) / 'capture'
    files = {Path(name) for name in receipt.get('artifacts') or ()}
    return (folder / 'evidence.json' in files
            and any(folder / layer in files for layer in NATIVE_LAYERS))


class Capture:
    def __init__(self, record, base, receipt):
        self.root = (Path(receipt['source_directory']) / 'capture').resolve()
        self.approved = {Path(name).resolve() for name in receipt['artifacts']}
        self.media = [(Path(base) / name).resolve() for name in record.get('media', ())]
        self.dependencies = set()
        self.measurement_proof = None
        self.record, self.base, self.receipt = record, base, receipt
        self.references = retained_references(record.get('provenance') or {})
        self.views = {}

    def file(self, name):
        file = (self.root / name).resolve()
        if name == 'program.json':
            # New acceptances register the scene program at the revision root.
            program = self.root.parent / name
            if program in self.approved:
                file = program
        if file not in self.approved or (file.parent != self.root and name != 'program.json'):
            raise ValueError('Required field is absent from the accepted capture: ' + name)
        self.dependencies.add(file)
        return file

    def native_stage_file(self):
        """Locate the accepted simulation layer with or without a scene export."""
        for name in NATIVE_LAYERS:
            path = self.root / name
            if path in self.approved:
                export = self.receipt.get('verified_export')
                if export:
                    info = path.stat()
                    if (str(path) != export['file'] or path.resolve() != path
                            or export['version'] != [info.st_size, info.st_mtime_ns]):
                        raise ValueError('The verified native export changed since scene admission')
                return self.file(name)
        raise EvidenceDependencyError(
            'This query needs the accepted native USD from the same capture revision '
            '(scene.usdc or native_geometry.usdc). Use a compatible accepted revision '
            'or capture the missing native geometry.', 'native_scene_geometry')

    def native_stage(self):
        from pxr import Usd

        path = self.native_stage_file()
        return cached_file(path, 'native_stage', lambda: Usd.Stage.Open(str(path)), capacity=4)

    def entities(self):
        file = self.file('evidence.json')
        return cached_file(file, 'native_json', lambda: read(file))['entities']

    def distinct_views(self, indices):
        """Resolve every selected frame, including aliases of retained captures."""
        paths = set()
        retained = set()
        for index in indices:
            self.view(index)
            reference = self.references[index] if self.references else None
            key = tuple(reference.get(name) for name in ('batch_id', 'job_id', 'view_id')) if reference else None
            if self.media[index] in paths or key in retained:
                raise EvidenceDependencyError('Select distinct certified frames for the requested views.',
                                              'public_view_binding', index=index)
            paths.add(self.media[index])
            if key:
                retained.add(key)

    def view(self, index, *, camera_only=False):
        if type(index) is not int or index < 0:
            raise ValueError('Select a zero-based index of a public image')
        if index >= len(self.media):
            raise EvidenceDependencyError(f'Select a zero-based index of a public image. Got {index} for '
                                          f'{len(self.media)} media slots. Use the position in media, '
                                          'independent of the original capture frame number.',
                                          'public_view_binding', index=index, available=len(self.media))
        if index in self.views:
            return self.views[index]
        if self.references and self.references[index]:
            view = self.retained_view(index, camera_only=camera_only)
        else:
            image = self.media[index]
            file = self.file(image.stem + '.json')
            view = cached_file(file, 'native_json', lambda: read(file))
            if view['frame_id'] != image.stem or self.file(view['image']) != image:
                raise ValueError('Camera record must match the public RGB image')
        if not camera_only:
            self.views[index] = view
        return view

    def retained_view(self, index, *, camera_only=False):
        from capabilities.dataset_authoring.evidence_contract import _certificate, observation_sources

        files, dependencies = observation_sources(self.record, self.base, self.receipt)
        self.dependencies.update(files | dependencies)
        cert = _certificate(self.receipt, self.references[index])
        frame = cert['frame']
        matrix = np.asarray(frame['camera_world'], dtype=float)
        calibration = np.asarray(frame.get('K'), dtype=float)
        if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
                or calibration.shape != (3, 3) or not np.isfinite(calibration).all()
                or calibration[0, 0] <= 0 or calibration[1, 1] <= 0):
            raise ValueError('Retained frame needs native calibrated camera pose and intrinsics')
        view = {'frame_id': frame['view_id'], 'image': str(self.media[index]),
                'depth_kind': 'optical_axis_z_m',
                'camera': {'T_world_camera_usd': matrix.T.tolist(),
                           'matrix_layout': 'usd_row_vectors',
                           'convention': 'USD camera -Z forward +Y up',
                           'K': calibration.tolist(), 'pixel_center_offset_px': [.5, .5]},
                '_retained_certificate': cert}
        if camera_only:
            return view
        # A retained frame's native labels and pixels describe visibility in that
        # specific view, rather than the S2 cameras.
        if {'labels.json', 'annotations.npz'} <= cert.get('private_inputs', {}).keys():
            labels = self.retained_file(cert, 'labels.json')
            label_map = cached_file(labels, 'native_json', lambda: read(labels))
            instances = {str(key): (row.get('prim_path') if isinstance(row, dict) else row)
                         for key, row in label_map['instances'].items()}
            view['instance_info'] = {'idToLabels': instances}
            try:
                native_ids = self.array(view, 'instance')
            except KeyError:
                # Older receipts may certify only depth. Camera/depth oracles
                # can use them, while visibility oracles fail explicitly.
                return view
            # Accepted program entities use /World/Scene/Objects while an
            # original certified scene export is often imported as
            # /World/Scene/Scene/Objects. Bind the exact runtime root from the
            # certified authored camera and only map known accepted entity IDs.
            entities = self.entities()
            native_camera = frame.get('native_camera')
            from capabilities.scene_library.registered_episode_receipts import authored_camera_id

            if authored_camera_id(native_camera) and '/Cameras/' in native_camera:
                runtime_root = native_camera.rsplit('/Cameras/', 1)[0]
                prefix = runtime_root + '/Objects/'
                for code, path in instances.items():
                    if isinstance(path, str) and path.startswith(prefix):
                        identifier, separator, remainder = path[len(prefix):].partition('/')
                        if identifier in entities:
                            authored = entities[identifier].get('prim_path', '/World/Scene/Objects/' + identifier)
                            instances[code] = authored + separator + remainder
            codes, counts = np.unique(native_ids, return_counts=True)
            areas = dict(zip(codes.tolist(), counts.tolist()))
            objects = []
            for identifier, entity in entities.items():
                prim = entity.get('prim_path', '/World/Scene/Objects/' + identifier)
                area = sum(areas.get(int(key), 0) for key, value in instances.items()
                           if isinstance(value, str) and (value == prim or value.startswith(prim + '/')))
                if area >= 30:
                    objects.append({'object_id': identifier, 'mask': {'area_px': area}})
            view['objects'] = objects
        return view

    def retained_file(self, cert, name):
        from capabilities.dataset_authoring.evidence_contract import retained_artifact

        path = retained_artifact(cert, name)
        self.dependencies.add(path)
        return path

    def array(self, view, channel):
        if '_retained_certificate' in view:
            cert = view['_retained_certificate']
            path = self.retained_file(cert, 'annotations.npz')
            name = {'depth': 'depth_m', 'range': 'range_m',
                    'instance': 'instance_id', 'semantic': 'semantic_id'}.get(channel, channel)

            def load():
                with load_capture_array(path) as arrays:
                    return arrays[name]

            return cached_file(path, 'native_arrays', load, binding=name, capacity=8)
        name = view['frame_id'] + '_' + channel + '.npy'
        if self.root / (name + '.zst') in self.approved:
            path = self.file(name + '.zst')
            return cached_file(path, 'native_arrays', lambda: load_capture_array(path), capacity=8)
        path = self.file(name)
        return cached_file(path, 'native_arrays', lambda: np.load(path, allow_pickle=False), capacity=8)


def pixel_depth(capture, p):
    view = capture.view(0)
    if view['depth_kind'] != 'optical_axis_z_m':
        raise ValueError('The public image needs optical-axis depth in metres')
    pixel = p['pixel']
    if not isinstance(pixel, dict) or not {'row', 'column'} <= pixel.keys():
        raise ValueError('Specify pixel as {"row": i, "column": j} using zero-based coordinates. '
                         'An array does not establish the axis order.')
    row, column = pixel['row'], pixel['column']
    depth, valid = (capture.array(view, key) for key in ('depth', 'valid'))
    if (depth.ndim != 2 or depth.shape != valid.shape or type(row) is not int
            or type(column) is not int or not 0 <= row < depth.shape[0]
            or not 0 <= column < depth.shape[1] or not valid[row, column]):
        raise ValueError('Use a valid public pixel with zero-based row and column')
    value = float(depth[row, column])
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Depth must be positive and finite')
    return {'value': value, 'unit': 'm'}


def entity(entities, identifier):
    if identifier not in entities:
        raise ValueError(f'Unknown native entity {identifier!r}. Use an exact entity ID from the bound '
                         'capture/evidence.json entities. Keep public labels in question_spec.')
    row = entities[identifier]
    if row['id'] != identifier:
        raise ValueError('Entity key and accepted identity differ')
    return row


def center(entities, identifier):
    xyz = np.asarray(entity(entities, identifier)['current_center'], dtype=float)
    if xyz.shape != (3,) or not np.isfinite(xyz).all():
        raise ValueError('Expected a settled centre in world metres')
    return xyz


def transform(camera):
    matrix = np.asarray(camera.get('T_world_camera_usd'), dtype=float)
    if (camera.get('matrix_layout') != 'usd_row_vectors' or matrix.shape != (4, 4)
            or not np.isfinite(matrix).all()
            or not np.allclose(matrix[:, 3], [0, 0, 0, 1], atol=1e-6, rtol=0)
            or np.linalg.det(matrix[:3, :3]) <= 0
            or not np.allclose(matrix[:3, :3] @ matrix[:3, :3].T, np.eye(3), atol=1e-6, rtol=0)):
        raise ValueError('Expected a calibrated rigid USD camera transform')
    return matrix


def optical_rotation(camera):
    # USD stores row vectors with +Y up, -Z forward. Optical rays use +Y down, +Z forward.
    return transform(camera)[:3, :3].T @ np.diag([1., -1., -1.])


def center_projections(capture, index, identifiers):
    """Project certified native centers and describe the distinct surface sample."""
    view = capture.view(index)
    camera = view['camera']
    matrix = transform(camera)
    intrinsics = calibrated_intrinsics(camera['K'])
    entities = capture.entities()
    try:
        offset = pixel_center_offset(camera)
    except PublicMeasurementError:
        offset = None
    depth = valid = instance = labels = None
    if offset is not None and view.get('depth_kind') == 'optical_axis_z_m':
        try:
            depth, valid = (capture.array(view, key) for key in ('depth', 'valid'))
            if depth.ndim != 2 or depth.shape != valid.shape:
                depth = valid = None
        except (ValueError, KeyError, FileNotFoundError):
            depth = valid = None
        if depth is not None:
            try:
                instance = capture.array(view, 'instance')
                labels = view['instance_info']['idToLabels']
                if instance.shape != depth.shape or instance.dtype.kind not in 'ui' or not isinstance(labels, dict):
                    instance = labels = None
            except (ValueError, KeyError, FileNotFoundError):
                instance = labels = None
    if depth is not None:
        height, width = depth.shape
    else:
        # The accepted image defines the projection viewport even without a depth channel.
        from PIL import Image
        with Image.open(capture.file(view['image'])) as image:
            width, height = image.size
    rows = []
    for identity in identifiers:
        row = {'object_id': identity}
        rows.append(row)
        try:
            location = center(entities, identity)
        except (KeyError, ValueError, TypeError):
            row['status'] = 'missing_native_center'
            continue
        optical = (matrix[:3, :3] @ (location - matrix[3, :3])) * [1, -1, -1]
        if optical[2] <= 0:
            row['status'] = 'behind_camera'
            continue
        uv = (intrinsics @ optical)[:2] / optical[2]
        if not np.isfinite(uv).all() or not (0 <= uv[0] < width and 0 <= uv[1] < height):
            row['status'] = 'outside_view'
            continue
        row['center_observation'] = {'pixel_uv': uv.tolist(), 'axial_depth_m': float(optical[2]),
                                     'source': 'projected_native_aabb_center'}
        if depth is None:
            row['status'] = 'surface_depth_unavailable'
            continue
        x, y = np.floor(uv - offset + .5).astype(int)
        if not (0 <= x < width and 0 <= y < height):
            row['status'] = 'outside_pixel_grid'
            continue
        row['pixel'] = {'row': int(y), 'column': int(x)}
        value = float(depth[y, x])
        if not valid[y, x] or not math.isfinite(value) or value <= 0:
            row['status'] = 'missing_surface_depth'
            continue
        same_object = None
        if instance is not None:
            label = labels.get(str(int(instance[y, x])))
            prim = entities[identity].get('prim_path', '/World/Scene/Objects/' + identity)
            same_object = isinstance(label, str) and (label == prim or label.startswith(prim + '/'))
        row['status'] = ('visibility_unverified' if same_object is None else
                         'visible' if same_object else 'occluded_or_outside_silhouette')
        row['surface_observation'] = {'pixel_uv': [float(x + offset[0]), float(y + offset[1])],
                                      'axial_depth_m': value, 'matches_object': same_object,
                                      'source': 'native_rgbd_surface'}
    return rows


def cameras(capture, p):
    if p['A'] == p['B']:
        raise ValueError('Use two distinct public views')
    return [transform(capture.view(p[key])['camera']) for key in ('A', 'B')]


def dominant_direction(delta, labels, *, epsilon=1e-6):
    axes = sorted(range(len(delta)), key=lambda i: abs(delta[i]), reverse=True)
    axis = axes[0]
    a, b = abs(delta[axis]), abs(delta[axes[1]])
    if a <= epsilon or a - b <= epsilon:
        raise ValueError('The dominant direction is ambiguous')
    return {'label': labels[axis][int(delta[axis] > 0)]}


def camera_position(capture, p):
    a, b = cameras(capture, p)
    if p['axes'] not in (f'{historic.right}{historic.list_separator}{historic.up}{historic.list_separator}{historic.back}', 'right, up, back'):
        raise ValueError('Specify the USD camera axes as right, up, back')
    return dominant_direction(a[:3, :3] @ (b[3, :3] - a[3, :3]),
                              (('left', 'right'), ('down', 'up'), ('in front', 'behind')))


def camera_angle(capture, p):
    a, b = cameras(capture, p)
    return {'degrees': math.degrees(math.acos(float(np.clip(a[2, :3] @ b[2, :3], -1, 1))))}


def camera_roll(capture, p):
    if p['convention'] not in (historic.right_hand_rule, 'right-hand rule about the camera back axis'):
        raise ValueError('Specify right-handed roll about the camera back axis')
    matrix = transform(capture.view(0)['camera'])
    right, up, back = matrix[:3, :3]
    if abs(back[2]) > 1e-6:
        raise ValueError('This roll template requires zero pitch')
    return {'degrees': math.degrees(math.atan2(float(right[2]), float(up[2])))}


def world_direction(capture, p):
    from capabilities.task_catalog.measurement_roles import WORLD_DIRECTION

    if p['frame'] not in (f'{historic.world}XYZ', WORLD_DIRECTION['frame']):
        raise ValueError('This binding uses the scene world XYZ axes')
    entities = capture.entities()
    subject = center(entities, p[WORLD_DIRECTION['subject']])
    reference = center(entities, p[WORLD_DIRECTION['reference']])
    return dominant_direction(subject - reference,
                              (('-X', '+X'), ('-Y', '+Y'), ('-Z', '+Z')))


def viewer_direction(capture, p):
    entities = capture.entities()
    origin, facing, target = [center(entities, p[key]) for key in ('A', 'B', 'C')]
    forward = (facing - origin)[:2]
    norm = np.linalg.norm(forward)
    if norm <= 1e-6:
        raise ValueError('The observer and facing target need distinct ground positions')
    forward /= norm
    right = np.array([forward[1], -forward[0]])
    displacement = (target - origin)[:2]
    return dominant_direction([forward @ displacement, right @ displacement],
                              (('behind', 'in front'), ('left', 'right')))


def displacement(capture, p):
    entities = capture.entities()
    vector = center(entities, p['B']) - center(entities, p['A'])
    return {'vector': vector.tolist(), 'unit': 'm', 'frame': 'world XYZ'}


NATIVE_PROGRAMS = {
    'C02-T01': pixel_depth,
    'C17-T01': camera_roll,
    'C20-T01': camera_position,
    'C21-T01': camera_angle,
    'C24-T01': world_direction,
    'C25-T01': viewer_direction,
    'C60-T01': displacement,
}


def camera_point(capture, view, pixel):
    if (not isinstance(pixel, (list, tuple)) or len(pixel) != 2 or any(type(value) is not int for value in pixel)
            or view['depth_kind'] != 'optical_axis_z_m'):
        raise ValueError('Bind points as [column, row] integer pixel indices on a certified axial-depth frame')
    x, y = pixel
    depth = capture.array(view, 'depth')
    valid = capture.array(view, 'valid')
    if not 0 <= y < depth.shape[0] or not 0 <= x < depth.shape[1] or not valid[y, x]:
        raise ValueError('The reference point needs a valid depth')
    z = float(depth[y, x])
    if not math.isfinite(z) or z <= 0:
        raise ValueError('Depth must be finite and positive')
    offset = view['camera']['pixel_center_offset_px']
    ray = np.linalg.solve(view['camera']['K'], [x + offset[0], y + offset[1], 1])
    camera = transform(view['camera'])
    return (ray * [z, -z, -z]) @ camera[:3, :3] + camera[3, :3]


def instance_mask(capture, view, prim_path):
    codes = [int(code) for code, prim in view['instance_info']['idToLabels'].items()
             if isinstance(prim, str) and (prim == prim_path or prim.startswith(prim_path + '/'))]
    if not codes:
        raise ValueError('The displayed image has no instance samples for the requested prim')
    return np.isin(capture.array(view, 'instance'), codes)


def trajectory_camera(row):
    matrix = np.asarray(row['frame']['camera_world'], dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all() or not np.allclose(matrix[3], [0, 0, 0, 1]):
        raise ValueError('Expected a calibrated column-vector camera pose')
    return matrix


def trajectory_body(row, target):
    matches = [obj for obj in row['bodies'] if obj['prim_path'] == target]
    if len(matches) != 1:
        raise ValueError('The native body must be uniquely identified in every observation')
    position = np.asarray(matches[0]['position_world_m'], dtype=float)
    if position.shape != (3,) or not np.isfinite(position).all():
        raise ValueError('Expected a finite native body position')
    return position
