"""Derive public sensor bundles from registered native job and frame receipts."""
import json
import math
from pathlib import Path
import zipfile

import numpy as np
from PIL import Image

from capabilities.data_acquisition.measurements.public_measurements import backproject_rgbd
from capabilities.dataset_authoring.public_sensors import (
    COLUMN_UNITS, IMU_FIELDS, MOUNT_CONTRACT, SCHEMA, SOURCES, TIME, _label,
    validate_sensor_manifest, validate_sensor_mount, validate_sensor_pages,
)
from capabilities.isaac_sim.grpc import native_pb2
from capabilities.isaac_sim.grpc.transport import document
from storage.capture_arrays import open_capture_array, save_capture_array
from storage.files import write_json


def validate_public_request(value, *, body_path=None, camera_path=None, mount_contract=None):
    if not isinstance(value, dict) or not value or set(value) - SOURCES.keys():
        raise ValueError('Select at least one supported public sensor channel')
    if mount_contract not in (None, MOUNT_CONTRACT):
        raise ValueError('Unsupported sensor mount contract')
    embodied = mount_contract == MOUNT_CONTRACT
    if embodied and not camera_path:
        raise ValueError('Embodied sensor collection requires its native mounted camera path')
    for sensor, settings in value.items():
        if (embodied or sensor in {'imu', 'contact'}) and not body_path:
            raise ValueError('Public physical sensing requires the native camera carrier body on each track')
        if (embodied or sensor in {'imu', 'contact'}) and camera_path and not camera_path.startswith(body_path.rstrip('/') + '/'):
            raise ValueError('Mount the sensor camera below its native embodied rigid-body carrier')
        if sensor == 'imu' and settings is not True:
            fields = settings.get('fields') if isinstance(settings, dict) else None
            if (not isinstance(fields, list) or not fields or set(settings) != {'fields'}
                    or any(not isinstance(field, str) or field not in IMU_FIELDS for field in fields)
                    or len(set(fields)) != len(fields)):
                raise ValueError('Select all IMU readings with true or declare distinct public IMU triads')
        if sensor == 'contact':
            labels = settings.get('object_labels') if isinstance(settings, dict) else None
            if (not isinstance(labels, dict) or not labels or body_path not in labels
                    or set(settings) != {'object_labels'}
                    or not all(isinstance(path, str) and path.startswith('/World/') and _label(label)
                               for path, label in labels.items())
                    or len(set(labels.values())) != len(labels)):
                raise ValueError('Public contact sensing requires distinct stable object labels for exact native paths')
        if sensor == 'rgbd_point_cloud':
            if (not camera_path or not isinstance(settings, dict) or set(settings) - {'pixel_stride'} != {'depth_kind', 'include_rgb'}
                    or type(settings.get('pixel_stride', 1)) is not int
                    or settings.get('pixel_stride', 1) not in (1, 2, 4, 8, 16)
                    or settings['depth_kind'] not in ('axial_depth', 'euclidean_range')
                    or type(settings['include_rgb']) is not bool):
                raise ValueError('Public RGB-D points require a bound camera and frozen depth and color options')


def _artifact_version(row):
    path = Path(row['path'])
    stat = path.stat()
    if row['version'] != [stat.st_size, stat.st_mtime_ns]:
        raise ValueError('Native RGB-D input changed after it was registered')
    return path


def _native_rows(client, samples, root, channel, lookup):
    for sample in samples:
        job_id = sample['jobs']['physics_step']
        job, arguments = lookup(job_id, 'physics.step')
        interval = arguments.get('sensor_history', {}).get(channel)
        if interval is None:
            expected_model = ('imu_model', 'ideal_body_frame_specific_force') if channel == 'imu' else (
                'contact_model', 'ovphysx_cpu_last_tick')
            readings = sample['sensors']
            if channel not in readings or readings.get(expected_model[0]) != expected_model[1]:
                raise ValueError('Requested public sensor has no matching native snapshot provenance')
            yield sample['step'], sample['timestamp_sim'], readings[channel], {'job_id': job_id}
            continue
        result = document(job)['result']
        history = result.get('sensor_history', {})
        page = history.get('channels', {}).get(channel, {})
        expected_source = SOURCES['imu' if channel == 'imu' else 'contact']
        steps = sample['steps']
        start_tick, start_time, dt = history.get('start_tick'), history.get('start_time_s'), sample['dt']
        ticks = range(sample['step'] - steps + interval, sample['step'] + 1, interval)
        if (history.get('schema') != 'native-physics-sensor-history/v1'
                or start_tick != sample['step'] - steps or history.get('end_tick') != sample['step']
                or history.get('dt') != dt or not isinstance(start_time, (int, float))
                or not math.isclose(start_time + steps * dt, sample['timestamp_sim'], abs_tol=1e-8)
                or page.get('interval_ticks') != interval or page.get('sample_count') != len(ticks)
                or page.get('first_tick') != ticks[0] or page.get('last_tick') != ticks[-1]
                or page.get('source_kind') != expected_source):
            raise ValueError('Native sensor history is incomplete or its clock does not match this registered episode')
        reference = page.get('page')
        matches = [item for item in job.artifacts if reference == 'artifact://' + item.artifact_id]
        if len(matches) != 1 or not 0 < matches[0].size_bytes <= 64 * 1024 * 1024:
            raise ValueError('Native sensor history has no bounded original artifact')
        current = client.get(job_id)
        if (current.request_id, current.revision, current.state) != (job.request_id, job.revision, job.state):
            raise ValueError('Native sensor job changed before delivery')
        projection = native_pb2.Job(job_id=job_id, request_id=current.request_id, operation=current.operation,
                                    state=current.state, revision=current.revision)
        projection.artifacts.extend(matches)
        expected = client.artifact_checksums(projection, required=False)
        item, = client.download(projection, root / 'native-sensors' / job_id / channel)
        if expected and item['sha256'] != expected[item['artifact_id']]:
            raise ValueError('Native sensor history differs from its original transport artifact')
        path = Path(item['source_path'])
        stat = path.stat()
        source = {'job_id': job_id, 'artifact_id': item['artifact_id'], 'path': str(path),
                  'version': [stat.st_size, stat.st_mtime_ns]}
        with path.open(encoding='utf-8') as stream:
            for tick in ticks:
                line = stream.readline()
                if not line:
                    raise ValueError('Native sensor history artifact is shorter than its index')
                row = json.loads(line)
                timestamp = start_time + (tick - start_tick) * dt
                if (row.get('physics_tick') != tick or row.get('timestamp_s') != timestamp
                        or not isinstance(row.get('readings'), dict)):
                    raise ValueError('Native sensor history page does not match its indexed timestamps')
                yield tick, timestamp, row['readings'], source
            if stream.read(1):
                raise ValueError('Native sensor history page has rows beyond its completed tick range')


def _publish(root, name, sensor, samples, *, calibration=None, frame=None, labels=None, include_rgb=False, columns=None, mount=None):
    columns = list(COLUMN_UNITS[sensor]) if columns is None else columns
    if sensor == 'rgbd_point_cloud' and not include_rgb:
        columns = columns[:4]
    rows, index = [], []
    offset = 0
    sources = {}
    for tick, time, values, source in samples:
        count = len(values)
        row = {'physics_tick': tick, 'timestamp_s': time, 'page': 0, 'row_start': offset, 'row_count': count}
        if sensor == 'contact':
            row['status'] = 'reported' if count else 'empty'
        offset += count
        index.append(row)
        rows.append(np.asarray(values, dtype=np.float64).reshape(count, len(columns)))
        sources[(source['job_id'], source.get('artifact_id'))] = source
    if not rows:
        raise ValueError('Requested public sensor has no native samples')
    target = root / (name + '.npy')
    page = target.with_suffix('.npy.zst')
    manifest = {'schema': SCHEMA, 'sensor': sensor, 'source_kind': SOURCES[sensor], 'sensor_id': name,
                'time': TIME, 'frame': frame, 'time_index': index, 'pages': [page.name],
                'columns': [{'name': name, 'unit': COLUMN_UNITS[sensor][name]} for name in columns]}
    if mount is not None:
        manifest['mount'] = mount
    if calibration is not None:
        manifest['calibration'] = calibration
    if labels is not None:
        manifest['object_labels'] = labels
    validate_sensor_manifest(manifest)
    save_capture_array(target, np.concatenate(rows))
    validate_sensor_pages(manifest, [page])
    manifest_path = root / (name + '.json')
    write_json(manifest_path, manifest)
    return {'sensor': sensor, 'manifest': str(manifest_path), 'assets': [str(manifest_path), str(page)],
            'sources': list(sources.values()),
            'versions': {str(file): [file.stat().st_size, file.stat().st_mtime_ns] for file in (manifest_path, page)}}


def _point_samples(frame, settings, time):
    meta = frame['frame']
    kind = settings['depth_kind']
    shape = meta['resolution']
    # USD camera +Y up and -Z forward, optical +Y down and +Z forward.
    transform = np.asarray(meta['camera_world'], dtype=np.float64) @ np.diag([1, -1, -1, 1])
    calibration = {'K': meta['K'], 'image_size_px': shape,
                   'T_reference_camera_optical': transform.tolist(),
                   'pixel_center_offset_px': meta['pixel_center_offset_px'], 'depth_kind': kind}
    raw = frame['private_inputs']['annotations.npz']
    with open_capture_array(_artifact_version(raw)) as stream, zipfile.ZipFile(stream) as archive:
        key = 'depth_m.npy' if kind == 'axial_depth' else 'range_m.npy'
        with archive.open(key) as depth_stream, archive.open('valid.npy') as valid_stream:
            depth = np.load(depth_stream, allow_pickle=False)
            valid = np.load(valid_stream, allow_pickle=False)
    points, (y, x) = backproject_rgbd(depth, valid, calibration, depth_kind=kind, reference=False)
    stride = settings.get('pixel_stride', 1)
    if stride > 1:
        selected = (y % stride == 0) & (x % stride == 0)
        if not selected.any():
            raise ValueError('Pixel stride removed every valid native point')
        points, y, x = points[selected], y[selected], x[selected]
    values = [np.full(len(points), time), *points.T]
    if settings['include_rgb']:
        with Image.open(_artifact_version(frame['rgb'])) as image:
            rgb = np.asarray(image.convert('RGB'))
        values.extend(rgb[y, x].T)
    source = {**{key: raw[key] for key in ('path', 'version', 'artifact_id')}, 'job_id': frame['job_id'],
              'view_id': frame['view_id'], 'rgb': frame['rgb'] if settings['include_rgb'] else None}
    if stride > 1:
        source['pixel_stride'] = stride
    return calibration, (frame['physics_tick'], time, np.column_stack(values), source)


def publish_sensors(root, request, samples, frames, body_path, client, lookup, *, mount=None, mount_contract=None):
    if mount_contract == MOUNT_CONTRACT:
        validate_sensor_mount(mount, require_movable=True)
        if not body_path:
            raise ValueError('Public embodied sensors require their original native carrier body')
        for frame in frames:
            measured = frame.get('frame', {}).get('sensor_mount') or frame.get('sensor_mount')
            if (not isinstance(measured, dict) or measured.get('carrier_path') != body_path
                    or any(measured.get(key) != mount[key] for key in ('T_body_camera_usd', 'carrier_motion'))):
                raise ValueError('Public sensors and RGB-D frames must use the same verified movable carrier')
    destination = root / 'public-sensors'
    destination.mkdir(parents=True, exist_ok=True)
    publications = []
    if 'imu' in request:
        selection = request['imu']
        fields = list(IMU_FIELDS) if selection is True else selection['fields']
        columns = ['timestamp_s', *(column for field in fields for column in IMU_FIELDS[field])]
        reading_fields = {'specific_force': 'specific_force_body_m_s2',
                          'angular_velocity': 'angular_velocity_body_rad_s'}

        def rows():
            for tick, time, by_body, source in _native_rows(client, samples, root, 'imu', lookup):
                reading = by_body.get(body_path)
                if not isinstance(reading, dict):
                    raise ValueError('Original native IMU has no sampled public body')
                yield tick, time, [[time, *(value for field in fields for value in reading[reading_fields[field]])]], source
        publications.append(_publish(destination, 'imu', 'imu', rows(), frame='sensor_body', columns=columns, mount=mount))
    if 'contact' in request:
        mapping = request['contact']['object_labels']
        labels = sorted(mapping.values())
        ids = {path: labels.index(label) for path, label in mapping.items()}

        def rows():
            for tick, time, by_body, source in _native_rows(client, samples, root, 'contacts', lookup):
                reports = by_body.get(body_path)
                if not isinstance(reports, list):
                    raise ValueError('Native contact body was not sampled at the registered tick')
                values = []
                for row in reports:
                    other = row['other_prim_path']
                    if other not in ids:
                        raise ValueError('A native contact counterpart has no approved public object label')
                    values.append([time, ids[body_path], ids[other], *row['position_world_m'],
                                   *row['normal_world'], row['normal_force_n'], row['separation_m']])
                yield tick, time, values, source
        publications.append(_publish(destination, 'contact', 'contact', rows(), frame='world', labels=labels, mount=mount))
    if 'rgbd_point_cloud' in request:
        if not frames:
            raise ValueError('An RGB-D point cloud requires a delivered native frame')
        times = {sample['step']: sample['timestamp_sim'] for sample in samples}
        settings = request['rgbd_point_cloud']
        for frame in frames:
            tick = frame['physics_tick']
            calibration, sample = _point_samples(frame, settings, times[tick])
            publications.append(_publish(destination, f'rgbd_{tick}', 'rgbd_point_cloud', [sample],
                                         frame='camera_optical', calibration=calibration,
                                         include_rgb=settings['include_rgb'], mount=mount))
    return publications
