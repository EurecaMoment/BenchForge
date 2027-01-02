"""Validate and write explicitly published sensor observations."""
import math
from pathlib import Path
import re
import subprocess

SCHEMA = 'public-sensor-observations/v2'
from capabilities.task_catalog.execution_support import MOUNT_CONTRACT
CARRIER_MOTIONS = frozenset({'dynamic', 'kinematic_controlled', 'fixed'})
TIME = {'clock': 'episode_sim', 'origin': 'episode_start', 'unit': 's'}
SOURCES = {'imu': 'ideal_physx_derived', 'contact': 'physx_contact_report',
           'rgbd_point_cloud': 'rgbd_backprojection'}
COLUMN_UNITS = {
    'imu': {'timestamp_s': 's', **{f'a{axis}_m_s2': 'm/s2' for axis in 'xyz'},
            **{f'w{axis}_rad_s': 'rad/s' for axis in 'xyz'}},
    'contact': {'timestamp_s': 's', 'body_id': '1', 'other_body_id': '1',
                **{f'{axis}_m': 'm' for axis in 'xyz'}, **{f'n{axis}': '1' for axis in 'xyz'},
                'normal_force_n': 'N', 'separation_m': 'm'},
    'rgbd_point_cloud': {'timestamp_s': 's', **{f'{axis}_m': 'm' for axis in 'xyz'},
                        **{f'{channel}_uint8': '1' for channel in 'rgb'}},
}
IMU_FIELDS = {'specific_force': tuple(f'a{axis}_m_s2' for axis in 'xyz'),
              'angular_velocity': tuple(f'w{axis}_rad_s' for axis in 'xyz')}
FRAMES = {'imu': {'sensor_body'}, 'contact': {'world'}, 'rgbd_point_cloud': {'camera_optical', 'reference'}}
CONTACT_STATUS = {'reported', 'empty', 'not_requested', 'failed', 'truncated'}
MAX_PAGE_BYTES = 256 * 1024 * 1024


def _label(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', value)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def is_sensor_page(name):
    return isinstance(name, str) and name.lower().endswith(('.npy', '.npy.zst'))


def _calibration(value):
    import numpy as np

    if not isinstance(value, dict) or set(value) != {
            'K', 'pixel_center_offset_px', 'T_reference_camera_optical', 'depth_kind', 'image_size_px'}:
        raise ValueError('Public RGB-D calibration must specify source intrinsics, transform, size and depth kind')
    for key, shape in (('K', (3, 3)), ('T_reference_camera_optical', (4, 4)),
                       ('image_size_px', (2,)), ('pixel_center_offset_px', (2,))):
        try:
            array = np.asarray(value[key])
        except (TypeError, ValueError) as error:
            raise ValueError('Malformed RGB-D calibration') from error
        if array.dtype.kind not in 'iuf' or array.shape != shape or not np.isfinite(array).all():
            raise ValueError('Public RGB-D calibration has invalid dimensions or values')
    intrinsic = np.asarray(value['K'])
    transform = np.asarray(value['T_reference_camera_optical'])
    rotation = transform[:3, :3]
    if (intrinsic[0, 0] <= 0 or intrinsic[1, 1] <= 0 or not np.allclose(intrinsic[2], [0, 0, 1])
            or abs(np.linalg.det(intrinsic)) < 1e-12 or not np.allclose(transform[3], [0, 0, 0, 1])
            or not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-4)
            or not np.isclose(np.linalg.det(rotation), 1, atol=1e-4)
            or any(type(side) is not int or side < 1 for side in value['image_size_px'])
            or value['depth_kind'] not in ('axial_depth', 'euclidean_range')):
        raise ValueError('Public RGB-D calibration must describe a metric calibrated pinhole camera')



def validate_sensor_mount(mount, *, require_movable=False):
    fields = {'kind', 'T_body_camera_usd'}
    if isinstance(mount, dict) and 'carrier_motion' in mount:
        fields.add('carrier_motion')
    if (not isinstance(mount, dict) or set(mount) != fields
            or mount.get('kind') != 'rigid_camera_carrier'
            or not isinstance(mount.get('T_body_camera_usd'), list)
            or len(mount['T_body_camera_usd']) != 4
            or any(not isinstance(row, list) or len(row) != 4 or not all(map(_number, row))
                   for row in mount['T_body_camera_usd'])):
        raise ValueError('Public camera carrier needs its native rigid mounting transform')
    if 'carrier_motion' in mount and (not isinstance(mount['carrier_motion'], str)
                                     or mount['carrier_motion'] not in CARRIER_MOTIONS):
        raise ValueError('Unknown native camera carrier motion mode')
    if require_movable and mount.get('carrier_motion') not in {'dynamic', 'kinematic_controlled'}:
        raise ValueError('The sensor camera must share a movable dynamic or kinematic-controlled embodied carrier')
    if require_movable or 'carrier_motion' in mount:
        import numpy as np

        transform = np.asarray(mount['T_body_camera_usd'])
        rotation = transform[:3, :3]
        if (not np.allclose(transform[3], [0, 0, 0, 1], atol=1e-7, rtol=0)
                or not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-5, rtol=0)
                or not np.isclose(np.linalg.det(rotation), 1, atol=1e-5, rtol=0)):
            raise ValueError('An embodied sensor requires a rigid, unscaled camera-to-carrier transform')


def validate_sensor_manifest(value):
    if not isinstance(value, dict) or value.get('schema') != SCHEMA:
        raise ValueError('Expected the public sensor v2 manifest')
    sensor = value.get('sensor')
    if not isinstance(sensor, str) or sensor not in SOURCES:
        raise ValueError('Unsupported public sensor channel')
    fields = {'schema', 'sensor', 'source_kind', 'sensor_id', 'time', 'frame', 'columns', 'pages', 'time_index'}
    if sensor == 'contact':
        fields.add('object_labels')
        labels = value.get('object_labels')
        if not isinstance(labels, list) or not labels or not all(_label(label) for label in labels) or len(set(labels)) != len(labels):
            raise ValueError('Contact object table must contain distinct public labels')
    if sensor == 'rgbd_point_cloud':
        fields.add('calibration')
        _calibration(value.get('calibration'))
    if 'mount' in value:
        validate_sensor_mount(value['mount'])
        fields.add('mount')
    if (set(value) != fields or value['source_kind'] != SOURCES[sensor] or not _label(value['sensor_id'])
            or value['time'] != TIME or not isinstance(value['frame'], str) or value['frame'] not in FRAMES[sensor]):
        raise ValueError('Public sensor manifest has inconsistent source, clock or coordinate frame')
    columns = value['columns']
    if not isinstance(columns, list) or not columns:
        raise ValueError('Public sensor columns must be declared with their units')
    units = COLUMN_UNITS[sensor]
    names = []
    for column in columns:
        if (not isinstance(column, dict) or set(column) != {'name', 'unit'}
                or not isinstance(column['name'], str) or column['name'] not in units
                or units[column['name']] != column['unit']):
            raise ValueError('Unknown public sensor column or incorrect unit')
        names.append(column['name'])
    required = set(units)
    if sensor == 'imu':
        measured = set(names) - {'timestamp_s'}
        groups = [set(group) for group in IMU_FIELDS.values()]
        if not measured or any(measured & group and not group <= measured for group in groups):
            raise ValueError('Public IMU must include a complete specific-force or angular-velocity triad')
        required = {'timestamp_s'}
    if sensor == 'rgbd_point_cloud':
        required -= {f'{char}_uint8' for char in 'rgb'}
    if len(names) != len(set(names)) or not required.issubset(names):
        raise ValueError('Public sensor column contract is incomplete or ambiguous')
    pages = value['pages']
    if (not isinstance(pages, list) or not pages or not all(is_sensor_page(name) for name in pages)
            or len(set(pages)) != len(pages)):
        raise ValueError('Public sensor manifest requires distinct NPY page references')
    samples = value['time_index']
    if not isinstance(samples, list) or not samples:
        raise ValueError('Public sensor manifest has no sampled ticks')
    offsets = [0] * len(pages)
    previous_tick, previous_time = -1, -1.0
    last_page = -1
    keys = {'physics_tick', 'timestamp_s', 'page', 'row_start', 'row_count'}
    if sensor == 'contact':
        keys.add('status')
    for sample in samples:
        if not isinstance(sample, dict) or set(sample) != keys:
            raise ValueError('Malformed public sensor sample index')
        tick, time, page, start, count = (sample[key] for key in (
            'physics_tick', 'timestamp_s', 'page', 'row_start', 'row_count'))
        if (any(type(item) is not int for item in (tick, page, start, count)) or not _number(time)
                or tick <= previous_tick or time <= previous_time or time < 0 or not 0 <= page < len(pages)
                or page < last_page or page > last_page + 1 or start != offsets[page] or count < 0):
            raise ValueError('Public sensor times and page offsets must progress in order')
        if sensor == 'contact':
            status = sample['status']
            if not isinstance(status, str) or status not in CONTACT_STATUS or (status == 'reported') != (count > 0):
                raise ValueError('Contact report status does not match its public rows')
        elif count < 1 or (sensor == 'imu' and count != 1):
            raise ValueError('IMU requires one reading per tick; RGB-D requires nonempty visible points')
        offsets[page] += count
        previous_tick, previous_time, last_page = tick, time, page
    if last_page != len(pages) - 1:
        raise ValueError('A public sensor page is absent from the sample index')


def load_sensor_page(path):
    """Open the exact declared page and cap the decoded byte count."""
    import io
    import numpy as np

    path = Path(path)
    try:
        if path.suffix.lower() == '.zst':
            with subprocess.Popen(['zstd', '-q', '-dc', '--', str(path)],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
                try:
                    raw = decoder.stdout.read(MAX_PAGE_BYTES + 1)
                    if len(raw) > MAX_PAGE_BYTES:
                        raise ValueError('Decoded public sensor page exceeds its byte limit')
                finally:
                    decoder.stdout.close()
                if decoder.wait():
                    raise ValueError('Invalid Zstandard sensor page')
            page = np.load(io.BytesIO(raw), allow_pickle=False)
        else:
            if path.stat().st_size > MAX_PAGE_BYTES:
                raise ValueError('Public sensor page exceeds its byte limit')
            page = np.load(path, mmap_mode='r', allow_pickle=False)
    except (OSError, EOFError, TypeError) as error:
        raise ValueError('Unreadable public sensor page') from error
    if not isinstance(page, np.ndarray) or page.ndim != 2 or page.dtype.kind not in 'biuf':
        raise ValueError('Public sensor page must be a numeric matrix')
    return page


def validate_sensor_pages(value, paths):
    import numpy as np

    names = [column['name'] for column in value['columns']]
    sensor = value['sensor']
    indexed = [[] for _ in paths]
    for sample in value['time_index']:
        indexed[sample['page']].append(sample)
    for path, samples in zip(paths, indexed, strict=True):
        page = load_sensor_page(path)
        tail = samples[-1]
        if page.shape != (tail['row_start'] + tail['row_count'], len(names)) or not np.isfinite(page).all():
            raise ValueError('Public sensor matrix differs from its declared shape or contains nonfinite data')
        for sample in samples:
            start = sample['row_start']
            actual_times = page[start:start + sample['row_count'], names.index('timestamp_s')]
            if not np.allclose(actual_times, sample['timestamp_s'], rtol=0, atol=1e-7):
                raise ValueError('Public sensor row time differs from its indexed tick time')
        if sensor == 'contact':
            ids = page[:, [names.index('body_id'), names.index('other_body_id')]]
            normals = page[:, [names.index(f'n{axis}') for axis in 'xyz']]
            if (np.any(ids < 0) or np.any(ids >= len(value['object_labels'])) or np.any(ids != np.floor(ids))
                    or not np.allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-3)
                    or np.any(page[:, names.index('normal_force_n')] < 0)):
                raise ValueError('Public contact positions must have mapped bodies, unit normals and nonnegative forces')
        if sensor == 'rgbd_point_cloud':
            for name in set(names) & {f'{channel}_uint8' for channel in 'rgb'}:
                colors = page[:, names.index(name)]
                if np.any((colors < 0) | (colors > 255) | (colors != np.floor(colors))):
                    raise ValueError('RGB-D colors must be integer values in [0, 255]')
