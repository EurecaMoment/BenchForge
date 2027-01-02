"""Resolve typed composition roles against service-certified observations."""
import math
from pathlib import Path

import numpy as np

from capabilities.dataset_authoring.evidence_contract import MissingObservation, observation_sources
from capabilities.dataset_authoring.native_primitives import visible
from capabilities.dataset_authoring.fixed_native import center, transform
from capabilities.dataset_authoring.fixed_temporal import body
from capabilities.dataset_authoring.observation_inputs import references
from capabilities.dataset_authoring.public_sensors import (
    IMU_FIELDS, load_sensor_page, validate_sensor_manifest, validate_sensor_mount,
)
from capabilities.dataset_authoring.replay_cache import cached_file
from capabilities.dataset_authoring.trajectory_evidence import validate_event_evidence
from capabilities.task_catalog.template_program import EpisodeFactUnavailable, matches_type, program_roles
from storage.artifacts import read


def _frozen_file(root, path, version):
    path = Path(path)
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise MissingObservation('Registered native evidence is missing or escaped its scene revision')
    stat = path.stat()
    if [stat.st_size, stat.st_mtime_ns] != version:
        raise ValueError('Registered native evidence changed after delivery')
    return path


def _public_inputs(record):
    presentation = record.get('question_spec') or record.get('question_presentation') or {}
    if 'observation_inputs' in record and 'observation_inputs' not in presentation:
        presentation = {**presentation, 'observation_inputs': record['observation_inputs']}
    return references({**record, 'question_presentation': presentation})


def _window(samples, first, last, contiguous, unavailable):
    if first < 0 or last < first:
        raise ValueError('Provide an increasing inclusive window of nonnegative physics ticks')
    ticks = [tick for tick in samples if first <= tick <= last]
    if not ticks or (contiguous and len(ticks) != last - first + 1):
        raise unavailable('The sensor samples do not cover the requested tick window')
    return ticks


def _point_frame(points, frame, source_frame, calibration):
    if frame not in {'camera_optical', 'world'}:
        raise ValueError('Select camera_optical or world for RGB-D geometry')
    optical = source_frame == 'camera_optical'
    if optical == (frame == 'camera_optical'):
        return points
    matrix = np.asarray(calibration['T_reference_camera_optical'])
    if optical:
        return points @ matrix[:3, :3].T + matrix[:3, 3]
    return (points - matrix[:3, 3]) @ matrix[:3, :3]


class SensorMeasurements:
    def imu_window(self, group, first, last, contiguous):
        return np.asarray([self.imu(tick, group) for tick in self.window(first, last, contiguous)])

    def contact_window(self, first, last, contiguous, body, other):
        return (self.contact_forces(tick, body, other) for tick in self.window(first, last, contiguous))


class PublicSensor(SensorMeasurements):
    """Open exactly the registered delivery and resolve its indexed samples by tick."""

    unavailable = MissingObservation

    def __init__(self, root, publication, assets, evaluated_assets, dependencies):
        versions = publication['versions']
        path = _frozen_file(root, publication['manifest'], versions[publication['manifest']])
        if path not in evaluated_assets:
            raise MissingObservation('Bind the registered sensor manifest to a public evaluation input')
        manifest = cached_file(path, 'declared_sensor_manifests', lambda: read(path))
        validate_sensor_manifest(manifest)
        if manifest['sensor'] != publication['sensor']:
            raise ValueError('Public sensor kind differs from the registered delivery')
        self.manifest = manifest
        self.pages = []
        for name in manifest['pages']:
            page = (path.parent / name).resolve()
            if page not in assets or str(page) not in versions:
                raise MissingObservation('Include every registered page of the public sensor manifest')
            self.pages.append(_frozen_file(root, page, versions[str(page)]))
        self.samples = {row['physics_tick']: row for row in manifest['time_index']}
        self.columns = {column['name']: index for index, column in enumerate(manifest['columns'])}
        dependencies.update([path, *self.pages])

    def rows(self, tick, *, require_complete=False):
        sample = self.samples.get(tick)
        if sample is None:
            raise MissingObservation('No public sensor sample matches the certified physics tick')
        if require_complete and sample.get('status') not in {'empty', 'reported'}:
            raise MissingObservation('Contact measurement requires a complete native contact report')
        path = self.pages[sample['page']]
        page = cached_file(path, 'composed_sensor_page', lambda: load_sensor_page(path), capacity=8)
        start, count = sample['row_start'], sample['row_count']
        rows = page[start:start + count]
        if (rows.shape != (count, len(self.columns)) or not np.isfinite(rows).all()
                or not np.allclose(rows[:, self.columns['timestamp_s']], sample['timestamp_s'], rtol=0, atol=1e-7)):
            raise ValueError('Public sensor page disagrees with its certified tick index')
        return rows

    def window(self, first, last, contiguous):
        return _window(self.samples, first, last, contiguous, MissingObservation)

    def imu(self, tick, group):
        if group not in IMU_FIELDS:
            raise ValueError('Select specific_force or angular_velocity for the IMU measurement')
        columns = IMU_FIELDS[group]
        if not set(columns) <= self.columns.keys():
            raise MissingObservation('Selected IMU measurement was not published')
        row, = self.rows(tick)
        return [float(row[self.columns[name]]) for name in columns]

    def points(self, tick, frame):
        points = self.rows(tick)[:, [self.columns[f'{axis}_m'] for axis in 'xyz']]
        return _point_frame(points, frame, self.manifest['frame'], self.manifest['calibration'])

    def contact_labels(self, rows):
        labels = np.asarray(self.manifest['object_labels'])
        ids = rows[:, [self.columns['body_id'], self.columns['other_body_id']]]
        if np.any(ids < 0) or np.any(ids >= len(labels)) or np.any(ids != np.floor(ids)):
            raise ValueError('Contact report contains an unmapped public object')
        return labels[ids.astype(np.intp)]

    def contact_forces(self, tick, first, second):
        labels = self.manifest['object_labels']
        if first == second or first not in labels or second not in labels:
            raise ValueError('Select two different object labels in the public contact report')
        rows = self.rows(tick, require_complete=True)
        left, right = self.contact_labels(rows).T
        matching = ((left == first) & (right == second)) | ((left == second) & (right == first))
        forces = rows[matching, self.columns['normal_force_n']]
        if np.any(forces < 0):
            raise ValueError('Contact report contains a negative normal force')
        return forces

    def contact_body_ids(self, tick):
        return sorted(set(self.contact_labels(self.rows(tick, require_complete=True)).ravel().tolist()))


class EpisodeSensor(SensorMeasurements):
    """Read the public measurements paired with committed checkpoints in this execution."""

    unavailable = EpisodeFactUnavailable

    def __init__(self, episode, kind):
        self.kind = kind
        self.samples = {}
        previous = -1
        for checkpoint in episode.get('checkpoints', ()):
            tick = checkpoint['physics_tick']
            if type(tick) is not int or tick <= previous:
                raise ValueError('Retained sensor checkpoints must have increasing unique physics ticks')
            previous = tick
            if kind in checkpoint['sensors']:
                self.samples[tick] = checkpoint['sensors'][kind]

    def _sample(self, tick):
        if tick not in self.samples:
            raise EpisodeFactUnavailable(f'No retained {self.kind} sample at physics tick {tick}')
        return self.samples[tick]

    def window(self, first, last, contiguous):
        return _window(self.samples, first, last, contiguous, EpisodeFactUnavailable)

    def imu(self, tick, group):
        fields = {'specific_force': 'specific_force_body_m_s2', 'angular_velocity': 'angular_velocity_body_rad_s'}
        if group not in fields:
            raise ValueError('Select specific_force or angular_velocity for the IMU measurement')
        reading = self._sample(tick).get(fields[group])
        if reading is None:
            raise EpisodeFactUnavailable(f'No retained IMU {group} at physics tick {tick}')
        if not matches_type(reading, 'vector3'):
            raise ValueError('Retained IMU measurements require a finite body-frame vector')
        return reading

    def rgbd(self, tick):
        sample = self._sample(tick)
        return None, EpisodeRGBD(sample), tick

    def _contacts(self, tick):
        sample = self._sample(tick)
        if sample['status'] not in {'empty', 'reported'}:
            raise EpisodeFactUnavailable(f'No complete retained contact report at physics tick {tick}')
        return sample

    def contact_body_ids(self, tick):
        return sorted({point[key] for point in self._contacts(tick)['points'] for key in ('body', 'other_body')})

    def contact_forces(self, tick, first, second):
        sample = self._contacts(tick)
        labels = sample['object_labels']
        if first == second or first not in labels or second not in labels:
            raise ValueError('Select two different object labels in the public contact report')
        pair = {first, second}
        forces = np.asarray([point['normal_force_n'] for point in sample['points']
                             if {point['body'], point['other_body']} == pair])
        if forces.dtype.kind not in 'iuf' or not np.isfinite(forces).all() or np.any(forces < 0):
            raise ValueError('Contact report contains an invalid normal force')
        return forces


class EpisodeRGBD:
    unavailable = EpisodeFactUnavailable

    def __init__(self, sample):
        self.manifest = {'calibration': sample['calibration']}
        self.camera_points = np.asarray(sample['points_camera_optical_m'])
        if self.camera_points.shape == (0,):
            self.camera_points = np.empty((0, 3))
        if (self.camera_points.ndim != 2 or self.camera_points.shape[1] != 3
                or self.camera_points.dtype.kind not in 'iuf' or not np.isfinite(self.camera_points).all()):
            raise ValueError('Retained RGB-D samples require finite camera-optical points')

    def points(self, _tick, frame):
        return _point_frame(self.camera_points, frame, 'camera_optical', self.manifest['calibration'])


class ComposedEvidence:
    def __init__(self, capture, template, program):
        self.capture = capture
        self.record = capture.record
        self.parameters = self.record['parameters']
        files, dependencies = observation_sources(self.record, capture.base, capture.receipt)
        capture.dependencies.update(files | dependencies)
        evaluation = _public_inputs(self.record)
        self.evaluated_media = {ref['index']: ref for ref in evaluation
                                if ref['source'] == 'media' and ref['representation'] == 'image'}
        assets = [(Path(capture.base) / name).resolve() for name in self.record.get('assets', ())]
        self.assets = set(assets)
        self.evaluated_assets = {assets[ref['index']] for ref in evaluation
                                 if ref['source'] == 'assets' and ref['representation'] != 'image'}
        self.roles = {}
        self.episode = None
        self.trajectory = None
        required_roles = program_roles(program)
        roles = {name: role for name, role in template['evidence_roles'].items() if name in required_roles}
        for name, role in roles.items():
            self.roles[name] = self._resolve(role)
        self._validate_sensor_alignment(roles)

    def _validate_sensor_alignment(self, roles):
        imu = next((self.roles[name] for name in roles if roles[name]['kind'] == 'imu'), None)
        if imu is None:
            return
        episode, trajectory = self._registered_episode()
        mount = episode['sensor_mount']
        for name, role in roles.items():
            kind, value = role['kind'], self.roles[name]
            if kind == 'contacts' and value.manifest.get('mount') != mount:
                raise ValueError('Contact and IMU must use the same certified carrier')
            if kind not in {'view', 'rgbd'}:
                continue
            view = value[0] if kind == 'rgbd' else value
            sample = self._trajectory_view(trajectory, view)
            frame = view['view']['_retained_certificate']['frame']
            installed = frame.get('sensor_mount')
            indexed = imu.samples.get(sample['step'])
            if (not isinstance(installed, dict) or installed.get('carrier_path') != episode['sensor_carrier_path']
                    or any(installed.get(key) != value for key, value in mount.items() if key != 'kind')
                    or not indexed or not math.isclose(indexed['timestamp_s'], sample['timestamp_sim'],
                                                      rel_tol=0, abs_tol=1e-7)):
                raise MissingObservation('Selected RGB and IMU must share a registered carrier and physics tick')

    def _registered_episode(self):
        if self.episode is None:
            identifier = self.record['provenance'].get('native_episode_id')
            matches = [row for row in self.capture.receipt.get('native_episodes', ())
                       if row['id'] == identifier and row['succeeded']]
            if len(matches) != 1 or not identifier:
                raise MissingObservation('Bind the evidence role to a successful, registered native trajectory')
            episode, = matches
            revision = self.capture.root.parent
            path = _frozen_file(revision, episode['path'], episode['version'])
            trajectory = cached_file(path, 'composed_native_trajectory', lambda: read(path))
            if trajectory.get('camera_observation_sequence'):
                from capabilities.scene_library.camera_observation_sequence import TEMPLATES

                if self.record.get('template_id') not in TEMPLATES:
                    raise ValueError('Independent camera observations cannot certify composed physical routes or actions')
            if (trajectory.get('schema') not in {'benchforge.registered-native-trajectory/v1',
                                                 'benchforge.registered-native-trajectory/v2'}
                    or trajectory.get('id') != identifier or trajectory['dt'] != episode['dt']
                    or not math.isfinite(episode['dt']) or episode['dt'] <= 0):
                raise ValueError('Expected the registered trajectory and its native clock')
            self.capture.dependencies.add(path)
            self.episode, self.trajectory = episode, trajectory
        return self.episode, self.trajectory

    def _view(self, role):
        index = self.parameters.get(role['parameter'])
        if type(index) is not int or index not in self.evaluated_media:
            raise MissingObservation('View roles must select a public evaluation image by media index')
        view = self.capture.view(index)
        ref = self.capture.references[index] if self.capture.references else None
        return {'view': view, 'reference': ref, 'path': self.capture.media[index],
                'public_pose': self.evaluated_media[index].get('camera_pose')}

    def _sensor(self, kind, *, view=None):
        episode, _ = self._registered_episode()
        root = Path(episode['path']).parent
        publications = [item for item in episode.get('public_sensors', ())
                        if item['sensor'] == kind and Path(item['manifest']) in self.evaluated_assets]
        if view is not None:
            reference = view['reference']
            if not reference or reference['batch_id'] != episode['id']:
                raise MissingObservation('RGB-D roles must bind the RGB frame of their registered sensor delivery')
            publications = [item for item in publications if any(
                (source.get('job_id'), source.get('view_id')) == (reference['job_id'], reference['view_id'])
                for source in item['sources'])]
        if len(publications) != 1:
            raise MissingObservation(f'Bind exactly one evaluated, certified {kind} delivery for this role')
        publication, = publications
        sensor = PublicSensor(root, publication, self.assets, self.evaluated_assets, self.capture.dependencies)
        for source in publication['sources']:
            for artifact in (source, source.get('rgb')):
                if artifact and 'path' in artifact:
                    self.capture.dependencies.add(_frozen_file(root, artifact['path'], artifact['version']))
        if kind == 'imu':
            mount = episode.get('sensor_mount')
            if not isinstance(mount, dict) or sensor.manifest.get('mount') != mount:
                raise MissingObservation('Mounted IMU must match the registered camera carrier')
            validate_sensor_mount(mount, require_movable=True)
        return sensor

    def _resolve(self, role):
        kind = role['kind']
        if kind == 'scene':
            return self.capture.entities()
        if kind == 'view':
            return self._view(role)
        if kind == 'rgbd':
            view = self._view(role)
            sensor = self._sensor('rgbd_point_cloud', view=view)
            if len(sensor.samples) != 1:
                raise ValueError('RGB-D role must bind one certified frame and its matching point cloud')
            tick, = sensor.samples
            native = self._trajectory_view(self._registered_episode()[1], view)
            if (native['step'] != tick or not math.isclose(sensor.samples[tick]['timestamp_s'],
                                                           native['timestamp_sim'], rel_tol=0, abs_tol=1e-7)):
                raise ValueError('RGB-D data and public RGB image differ in physics tick')
            frame = view['view']['_retained_certificate']['frame']
            calibration = sensor.manifest['calibration']
            if (calibration['K'] != frame['K'] or calibration['image_size_px'] != frame['resolution']
                    or calibration['pixel_center_offset_px'] != frame['pixel_center_offset_px']
                    or not np.allclose(calibration['T_reference_camera_optical'],
                                       np.asarray(frame['camera_world']) @ np.diag([1, -1, -1, 1]),
                                       atol=1e-7, rtol=0)):
                raise ValueError('RGB-D cloud calibration disagrees with the original public RGB frame')
            return view, sensor, tick
        if kind in {'imu', 'contacts'}:
            return self._sensor('contact' if kind == 'contacts' else 'imu')
        episode, trajectory = self._registered_episode()
        if kind == 'trajectory':
            return trajectory
        if kind == 'event':
            record = {**self.record, 'question_spec': {'observation_inputs': _public_inputs(self.record)}}
            validate_event_evidence(record, episode, role['contract'])
            evidence = episode['event']['evidence']
            file = _frozen_file(Path(episode['path']).parent, evidence['path'], evidence['version'])
            self.capture.dependencies.add(file)
            event = cached_file(file, 'composed_native_event', lambda: read(file))
            if (event.get('schema') != 'benchforge.native-trajectory-event/v1'
                    or event.get('episode_id') != episode['id']
                    or any(event.get(key) != episode['event'].get(key) for key in
                           ('contract', 'ticks', 'onset_tick', 'confirmed_tick', 'observations'))):
                raise ValueError('Event data disagrees with the registered trajectory event index')
            return event
        raise ValueError(f'Unsupported static evidence role {kind}')

    @staticmethod
    def _trajectory_view(trajectory, selected):
        reference = selected['reference']
        if not reference or reference['batch_id'] != trajectory['id']:
            raise MissingObservation('View must come from the selected native trajectory')
        matches = [row for row in trajectory['trajectory'] if row['jobs'].get('sensor_capture') == reference['job_id']]
        if len(matches) != 1:
            raise MissingObservation('Native trajectory needs a unique sample for the selected public frame')
        return matches[0]

    @staticmethod
    def _camera_pose(selected):
        public = selected['public_pose']
        if public is None:
            raise MissingObservation('Metric camera operations require camera_pose on each selected public image')
        native = transform(selected['view']['camera'])
        if not np.allclose(public['position_world_m'], native[3, :3], rtol=0, atol=1e-9):
            raise ValueError('Public camera position differs from the accepted capture calibration')
        if 'forward_world' in public and not np.allclose(public['forward_world'], -native[2, :3], rtol=0, atol=1e-9):
            raise ValueError('Public camera forward direction differs from the accepted capture calibration')
        return public

    @classmethod
    def _camera_position(cls, selected):
        return cls._camera_pose(selected)['position_world_m']

    @classmethod
    def _baseline(cls, first, second):
        if first['path'] == second['path'] or (first['reference'] and first['reference'] == second['reference']):
            raise ValueError('Choose two different certified views for a camera baseline')
        return math.dist(cls._camera_position(first), cls._camera_position(second))

    @classmethod
    def _entity_depth(cls, selected, entities, identifier):
        if selected['reference']:
            raise ValueError('Accepted scene centers require a view from the same accepted scene capture')
        pose = cls._camera_pose(selected)
        forward = pose.get('forward_world')
        point = pose.get('entity_centers_world_m', {}).get(identifier)
        if forward is None or point is None:
            raise MissingObservation('Metric axis depth requires the public camera forward direction and selected entity center')
        if not np.allclose(point, center(entities, identifier), rtol=0, atol=1e-9):
            raise ValueError('Public entity center differs from the accepted capture')
        depth = float((np.asarray(point) - pose['position_world_m']) @ np.asarray(forward))
        if depth <= 0:
            raise ValueError('Select an entity in front of the calibrated camera')
        return depth

    @staticmethod
    def _pixel(rgbd, pixel, *, world=False):
        _, sensor, tick = rgbd
        calibration = sensor.manifest['calibration']
        points = sensor.points(tick, 'camera_optical')
        row, column = pixel['row'], pixel['column']
        width, height = calibration['image_size_px']
        if (type(row) is not int or type(column) is not int
                or not 0 <= row < height or not 0 <= column < width):
            raise ValueError('Use a valid zero-based public pixel')
        # Match the public cloud to a pixel using the exact source calibration.
        positive = points[:, 2] > 0
        points = points[positive]
        uv = points @ np.asarray(calibration['K']).T
        target = np.array([column, row]) + calibration['pixel_center_offset_px']
        points = points[np.all(np.isclose(uv[:, :2] / uv[:, 2, None], target, rtol=0, atol=1e-5), axis=1)]
        if len(points) != 1:
            raise sensor.unavailable(
                'Pixel must identify one valid point in the certified cloud')
        point, = points
        if not world:
            return float(point[2])
        transform_world = np.asarray(calibration['T_reference_camera_optical'])
        return (point @ transform_world[:3, :3].T + transform_world[:3, 3]).tolist()

    @staticmethod
    def _cloud_points(rgbd, frame='camera_optical', *, require_points=False):
        _, sensor, tick = rgbd
        points = sensor.points(tick, frame)
        if require_points and not len(points):
            raise sensor.unavailable('RGB-D geometry requires valid points')
        return points

    @classmethod
    def _box_count(cls, rgbd, frame, lower, upper):
        if any(lo >= hi for lo, hi in zip(lower, upper)):
            raise ValueError('RGB-D box bounds must increase on every axis')
        points = cls._cloud_points(rgbd, frame)
        return int(np.count_nonzero(np.all((points >= lower) & (points <= upper), axis=1)))

    @staticmethod
    def _event_time(event, role):
        tick = event['ticks'][role]
        rows = [row for row in event['timeline'] if row['tick'] == tick]
        if len(rows) != 1:
            raise MissingObservation('Native event boundary does not have a synchronized clock reading')
        return rows[0]['timestamp_s']

    @staticmethod
    def _pair_force(sensor, tick, first, second):
        forces = sensor.contact_forces(tick, first, second)
        if not len(forces):
            raise sensor.unavailable(
                'A maximum normal force needs a reported contact point')
        return float(forces.max())

    def operators(self):
        return {
            'scene_entity_ids': lambda entities: sorted(entities),
            'scene_entity_center_m': lambda entities, identifier: center(entities, identifier).tolist(),
            'visible_entity_ids': lambda selected, entities: sorted(
                name for name in entities if visible(selected['view'], name)),
            'view_camera_center_m': self._camera_position,
            'view_camera_baseline_m': self._baseline,
            'view_entity_axis_depth_m': self._entity_depth,
            'trajectory_view_tick': lambda trajectory, view: self._trajectory_view(trajectory, view)['step'],
            'trajectory_view_time_s': lambda trajectory, view: self._trajectory_view(trajectory, view)['timestamp_sim'],
            'trajectory_view_body_center_m': lambda trajectory, view, identifier: body(
                self._trajectory_view(trajectory, view), identifier).tolist(),
            'event_tick': lambda event, role: event['ticks'][role],
            'event_time_s': self._event_time,
            **self.sensor_operators(),
        }

    @classmethod
    def sensor_operators(cls):
        return {
            'episode_rgbd_at': lambda sensor, tick: sensor.rgbd(tick),
            'view_pixel_depth_m': cls._pixel,
            'view_pixel_world_point_m': lambda rgbd, pixel: cls._pixel(rgbd, pixel, world=True),
            'rgbd_point_count': lambda rgbd: len(cls._cloud_points(rgbd)),
            'rgbd_centroid_m': lambda rgbd, frame: cls._cloud_points(rgbd, frame, require_points=True).mean(axis=0).tolist(),
            'rgbd_extent_m': lambda rgbd, frame: np.ptp(cls._cloud_points(rgbd, frame, require_points=True), axis=0).tolist(),
            'rgbd_count_in_box': cls._box_count,
            'imu_specific_force_m_s2': lambda sensor, tick: sensor.imu(tick, 'specific_force'),
            'imu_angular_velocity_rad_s': lambda sensor, tick: sensor.imu(tick, 'angular_velocity'),
            'imu_window_mean': lambda sensor, group, first, last, contiguous: sensor.imu_window(
                group, first, last, contiguous).mean(axis=0).tolist(),
            'imu_window_peak_magnitude': lambda sensor, group, first, last, contiguous: float(
                np.linalg.norm(sensor.imu_window(group, first, last, contiguous), axis=1).max()),
            'contact_body_ids': lambda sensor, tick: sensor.contact_body_ids(tick),
            'contact_pair_count': lambda sensor, tick, first, second: len(sensor.contact_forces(tick, first, second)),
            'contact_pair_max_force_n': cls._pair_force,
            'contact_pair_window_ticks': lambda sensor, first, last, contiguous, body, other: sum(
                bool(len(forces)) for forces in sensor.contact_window(first, last, contiguous, body, other)),
            'contact_pair_window_peak_force_n': lambda sensor, first, last, contiguous, body, other: max(
                float(forces.max(initial=0)) for forces in sensor.contact_window(first, last, contiguous, body, other)),
        }
