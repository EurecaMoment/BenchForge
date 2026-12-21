"""Use the accepted revision and public bindings to replay spatial measurements."""
import math
from pathlib import Path

import numpy as np

from storage.artifacts import read
from storage.capture_arrays import load_capture_array
from capabilities.dataset_authoring.replay_cache import cached_file
from service_access.production_receipts import retained_references


class Capture:
    def __init__(self, record, base, receipt):
        self.root = (Path(receipt['source_directory']) / 'capture').resolve()
        self.approved = {Path(name).resolve() for name in receipt['artifacts']}
        self.media = [(Path(base) / name).resolve() for name in record.get('media', ())]
        self.dependencies = set()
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

    def entities(self):
        file = self.file('evidence.json')
        return cached_file(file, 'native_json', lambda: read(file))['entities']

    def view(self, index):
        if type(index) is not int or not 0 <= index < len(self.media):
            raise ValueError('Select a zero-based index of a public image')
        if index in self.views:
            return self.views[index]
        if self.references and self.references[index]:
            view = self.retained_view(index)
        else:
            image = self.media[index]
            file = self.file(image.stem + '.json')
            view = cached_file(file, 'native_json', lambda: read(file))
            if view['frame_id'] != image.stem or self.file(view['image']) != image:
                raise ValueError('Camera record must match the public RGB image')
        self.views[index] = view
        return view

    def retained_view(self, index):
        source_binding = __import__(
            'capabilities.dataset_authoring.source_binding', fromlist=['_certificate', 'observation_sources']
        )
        _certificate, observation_sources = source_binding._certificate, source_binding.observation_sources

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
            codes, counts = np.unique(native_ids, return_counts=True)
            areas = dict(zip(codes.tolist(), counts.tolist()))
            objects = []
            for identifier, entity in self.entities().items():
                prim = entity.get('prim_path', '/World/Scene/Objects/' + identifier)
                area = sum(areas.get(int(key), 0) for key, value in instances.items()
                           if isinstance(value, str) and (value == prim or value.startswith(prim + '/')))
                if area >= 30:
                    objects.append({'object_id': identifier, 'mask': {'area_px': area}})
            view['objects'] = objects
        return view

    def retained_file(self, cert, name):
        retained_artifact = __import__(
            'capabilities.dataset_authoring.source_binding', fromlist=['retained_artifact']
        ).retained_artifact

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
    matrix = np.asarray(camera['T_world_camera_usd'], dtype=float)
    if (camera['matrix_layout'] != 'usd_row_vectors' or matrix.shape != (4, 4)
            or not np.isfinite(matrix).all()
            or not np.allclose(matrix[:3, :3] @ matrix[:3, :3].T, np.eye(3), atol=1e-6)):
        raise ValueError('Expected a calibrated rigid USD camera transform')
    return matrix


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
    if p['axes'] != '右、上、后':
        raise ValueError('Specify the USD camera axes as right, up, back')
    return dominant_direction(a[:3, :3] @ (b[3, :3] - a[3, :3]),
                              (('左', '右'), ('下', '上'), ('前', '后')))


def camera_angle(capture, p):
    a, b = cameras(capture, p)
    return {'degrees': math.degrees(math.acos(float(np.clip(a[2, :3] @ b[2, :3], -1, 1))))}


def camera_roll(capture, p):
    if p['convention'] != '绕相机后向轴按右手定则':
        raise ValueError('Specify right-handed roll about the camera back axis')
    matrix = transform(capture.view(0)['camera'])
    right, up, back = matrix[:3, :3]
    if abs(back[2]) > 1e-6:
        raise ValueError('This roll template requires zero pitch')
    return {'degrees': math.degrees(math.atan2(float(right[2]), float(up[2])))}


def world_direction(capture, p):
    if p['frame'] != '世界XYZ':
        raise ValueError('This binding uses the scene world XYZ axes')
    entities = capture.entities()
    return dominant_direction(center(entities, p['A']) - center(entities, p['B']),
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
                              (('后', '前'), ('左', '右')))


def displacement(capture, p):
    entities = capture.entities()
    vector = center(entities, p['B']) - center(entities, p['A'])
    return {'vector': vector.tolist(), 'unit': 'm', 'frame': '世界XYZ'}


NATIVE_PROGRAMS = {
    'C02-T01': pixel_depth,
    'C17-T01': camera_roll,
    'C20-T01': camera_position,
    'C21-T01': camera_angle,
    'C24-T01': world_direction,
    'C25-T01': viewer_direction,
    'C60-T01': displacement,
}
