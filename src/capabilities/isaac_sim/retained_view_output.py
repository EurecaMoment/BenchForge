"""Package original native artifacts with the calibration and identity of their new frame."""
from io import BytesIO
import json
import math
from pathlib import Path
from shutil import copyfileobj
import zipfile

import numpy as np
from PIL import Image

from capabilities.isaac_sim.evidence import resolve_artifact
from capabilities.isaac_sim.incremental_capture import validate_native_render
from storage.capture_arrays import open_capture_array
from storage.files import safe_path


CHANNELS = ('depth_m', 'range_m', 'normal_world', 'instance_id', 'semantic_id', 'valid')
RETAINED_CHANNELS = ('rgb', *CHANNELS)


def frame_output(root, files, frame, request, identity):
    rgb = resolve_artifact(frame['image'], files)
    arrays = resolve_artifact(frame['annotations']['arrays'], files)
    labels = resolve_artifact(frame['annotations']['labels'], files)
    size = identity['size']
    if frame.get('resolution') != [size, size]:
        raise ValueError('Rendered resolution differs from the requested view')
    with Image.open(rgb) as image:
        if image.format != 'PNG' or image.size != (size, size):
            raise ValueError('Native RGB dimensions disagree with the frame')
    # Read each NPY header without unpacking or re-encoding the native pixel arrays.
    with open_capture_array(arrays) as stream, zipfile.ZipFile(stream) as archive:
        for channel in CHANNELS:
            with archive.open(channel + '.npy') as stream:
                version = np.lib.format.read_magic(stream)
                if version not in ((1, 0), (2, 0)):
                    raise ValueError('Unsupported native annotation array format')
                header = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
                shape, _, dtype = header(stream)
                expected = (size, size, 3) if channel == 'normal_world' else (size, size)
                if shape != expected or dtype.hasobject:
                    raise ValueError('Native annotation dimensions or dtype are invalid: ' + channel)
    if not isinstance(json.loads(labels.read_bytes()).get('instances'), dict):
        raise ValueError('Native instance label map is absent')
    matrix = np.asarray(frame['camera_world'], dtype=float)
    fov = float(frame['fov_degrees'])
    camera = request['camera']
    requested_fov = math.degrees(2 * math.atan(camera['horizontal_aperture_mm'] / (2 * camera['focal_length_mm'])))
    direction = np.subtract(camera['target'], camera['position'])
    direction /= np.linalg.norm(direction)
    if (matrix.shape != (4, 4) or not np.isfinite(matrix).all() or not 0 < fov < 180
            or not math.isclose(fov, requested_fov, rel_tol=1e-4, abs_tol=1e-3)
            or not np.allclose(matrix[:3, 3], camera['position'], atol=1e-4)
            or not np.allclose(-matrix[:3, 2], direction, atol=1e-4)):
        raise ValueError('Native camera readout does not match the requested pose and optics')
    samples = frame.get('spp', frame.get('rt_subframes', frame.get('samples_per_pixel')))
    mode = identity.get('render_mode')
    if mode:
        validate_native_render(frame, size, identity['spp'], render_mode=mode)
    if mode != 'hybrid' and samples != identity['spp']:
        raise ValueError('Native sampling receipt differs from the requested quality')
    focal = size / (2 * math.tan(math.radians(fov) / 2))
    calibration = {**identity, 'request_id': request['request_id'], 'view_id': frame['view_id'],
        'requested_camera': camera, 'camera_world': matrix.tolist(), 'fov_degrees': fov,
        'resolution': [size, size], 'K': [[focal, 0, size / 2], [0, focal, size / 2], [0, 0, 1]],
        'pixel_center_offset_px': [.5, .5],
        'camera_convention': 'camera-to-world, column vectors, USD camera -Z forward and +Y up',
        'native_camera': frame['camera'],
        **({'sensor_mount': frame['sensor_mount']} if frame.get('sensor_mount') else {}),
        'native_render': {key: frame[key] for key in ('renderer', 'render_backend', 'native_rtx',
                         'render_mode', 'path_bounces', 'requested_spp', 'samples_per_pixel', 'spp',
                         'rt_subframes', 'annotation_backend') if key in frame}}
    return {'frame': calibration, 'files': {name: path.relative_to(root).as_posix() for name, path in
            (('rgb.png', rgb), ('annotations.npz', arrays), ('labels.json', labels))}}


def view_archive(root, output, *, destination=None):
    data = BytesIO() if destination is None else destination
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_STORED) as archive:
        for name, relative in output['files'].items():
            path = safe_path(Path(root), relative, must_exist=True)
            if name == 'annotations.npz' and path.suffix == '.zst':
                with open_capture_array(path) as source, archive.open(name, 'w', force_zip64=True) as target:
                    copyfileobj(source, target)
            else:
                archive.write(path, name)
        archive.writestr('frame.json', json.dumps(output['frame'], allow_nan=False).encode())
    if destination is None:
        return data.getvalue()
