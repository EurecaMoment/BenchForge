"""Sparse optical point detections paired with the same frame's dense native RGB-D."""
from pathlib import Path

import numpy as np


def components(pixels, stride):
    remaining = set(pixels)
    while remaining:
        pending = [remaining.pop()]
        group = set(pending)
        while pending:
            y, x = pending.pop()
            for adjacent in ((y+stride, x), (y-stride, x), (y, x+stride), (y, x-stride)):
                if adjacent in remaining:
                    remaining.remove(adjacent)
                    group.add(adjacent)
                    pending.append(adjacent)
        yield group


def _detections(dense, sparse, calibration, classes, stride):
    camera = np.asarray(calibration['K'])
    projected = dense[:, 1:4] @ camera.T
    pixels = projected[:, :2] / projected[:, 2:] - calibration['pixel_center_offset_px']
    if not np.allclose(pixels, np.rint(pixels), atol=1e-5, rtol=0):
        raise ValueError('Dense measurements must project to calibrated pixel centers')
    x, y = np.rint(pixels).astype(int).T
    selected = (y % stride == 0) & (x % stride == 0)
    if (not selected.any() or selected.all() or sparse.shape != dense[selected].shape
            or not np.allclose(sparse, dense[selected], atol=1e-7, rtol=0)):
        raise ValueError('Published sparse data does not match the frozen dense source and stride')
    rgb = dense[:, 4:7]
    names = ['red', 'green', 'blue']
    if (not isinstance(classes, list) or not classes or not set(classes) <= set(names)
            or len(set(classes)) != len(classes)):
        raise ValueError('Specify distinct dominant-color classes')
    detections = []
    for name in classes:
        channel = names.index(name)
        matches = rgb[:, channel] - np.delete(rgb, channel, axis=1).max(axis=1) >= 64
        lookup = {(int(y[i]), int(x[i])): row for row, i in enumerate(np.flatnonzero(selected)) if matches[i]}
        groups = list(components(lookup, stride))
        retained = set(lookup)
        expected = ((group & retained) for group in components(zip(y[matches], x[matches]), 1))
        # Reject lost, split or merged dense targets, even for apparently empty predictions.
        if sorted(map(sorted, groups)) != sorted(map(sorted, expected)):
            raise ValueError('Sampling changes the identity or number of dense targets')
        for group in sorted(groups, key=min):
            points = sparse[[lookup[pixel] for pixel in group], 1:4]
            lower, upper = points.min(axis=0), points.max(axis=0)
            if len(group) < 4 or np.any(upper - lower <= 1e-6):
                raise ValueError('Sparse measurements cannot identify a nondegenerate visible point box')
            detections.append({'center': ((lower + upper) / 2).tolist(), 'size': (upper - lower).tolist(),
                               'class': name, 'confidence': 1.})
    return {'detections': detections}


def sparse_detections(capture, p):
    from capabilities.dataset_authoring.composed_evidence import PublicSensor, _frozen_file, _public_inputs
    from capabilities.scene_library.sensor_publication import _point_samples

    spec = p['pointcloud']
    stride = spec['pixel_stride']
    if (type(stride) is not int or stride not in (2, 4, 8, 16)
            or spec['boxes'] != 'visible point AABB in camera optical metres'
            or spec['groups'] != '4-connected sampled pixels, dominant channel margin >=64'):
        raise ValueError('Use the frozen sparse optical detection convention')
    record = capture.record
    identifier = record['provenance']['native_episode_id']
    episode, = [row for row in capture.receipt['native_episodes'] if row['id'] == identifier and row['succeeded']]
    assets = [(Path(capture.base) / name).resolve() for name in record['assets']]
    evaluated = {assets[ref['index']] for ref in _public_inputs(record)
                 if ref['source'] == 'assets' and ref['representation'] == 'sensor_files'}
    publication, = [pub for pub in episode['public_sensors']
                    if pub['sensor'] == 'rgbd_point_cloud' and Path(pub['manifest']) in evaluated]
    root = Path(episode['path']).parent
    sensor = PublicSensor(root, publication, assets, evaluated, capture.dependencies)
    source, = publication['sources']
    if source.get('pixel_stride') != stride or not source.get('rgb') or sensor.manifest['frame'] != 'camera_optical':
        raise ValueError('Bind one sparse colored optical sensor delivery')
    for item in (source, source['rgb']):
        capture.dependencies.add(_frozen_file(root, item['path'], item['version']))
    tick, = sensor.samples
    calibration = sensor.manifest['calibration']
    pose = np.asarray(calibration['T_reference_camera_optical']) @ np.diag([1, -1, -1, 1])
    frame = {'frame': {**calibration, 'resolution': calibration['image_size_px'], 'camera_world': pose},
             'private_inputs': {'annotations.npz': source}, 'rgb': source['rgb'], 'physics_tick': tick,
             'view_id': source['view_id'], 'job_id': source['job_id']}
    _, (_, _, dense, _) = _point_samples(frame, {'depth_kind': calibration['depth_kind'], 'include_rgb': True},
                                        sensor.samples[tick]['timestamp_s'])
    return _detections(dense, sensor.rows(tick), calibration, p['classes'], stride)
