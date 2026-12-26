"""Replay camera distance and marked point depths from a certified static view."""
import math
from pathlib import Path

import numpy as np



def validate_native_view(template, record, base, receipt, derivation, answer, *, derive=False):
    from capabilities.dataset_authoring.fixed_native import Capture

    capture = Capture(record, base, receipt)
    frame = derivation.get('frame_id')
    if not isinstance(frame, str) or not frame or Path(frame).name != frame:
        raise ValueError('Specify a capture frame_id for the measured public image')
    view = capture.view(0)
    if view.get('frame_id') != frame:
        raise ValueError('Native view identity does not match the first public image')
    dependencies = capture.dependencies
    parameters = record['parameters']
    if template['id'] == 'C03-T01':
        entity_id = derivation.get('entity_id')
        if not isinstance(entity_id, str) or not entity_id:
            raise ValueError('Specify the measured entity_id')
        entity = capture.entities().get(entity_id)
        if not entity or entity.get('id') != entity_id or parameters.get('object') not in (entity_id, entity.get('label')):
            raise ValueError('Bind the public object to its exact accepted ID or label')
        camera = view['camera']
        if camera.get('matrix_layout') != 'usd_row_vectors':
            raise ValueError('Camera distance needs a calibrated USD row-vector transform')
        origin = np.asarray(camera['T_world_camera_usd'], dtype=float)
        center = np.asarray(entity['current_center'], dtype=float)
        if origin.shape != (4, 4) or center.shape != (3,) or not np.isfinite(origin).all() or not np.isfinite(center).all():
            raise ValueError('Camera transform and object center must be finite world coordinates')
        distance = math.dist(origin[3, :3], center)
        if derive:
            return {'value': distance, 'unit': 'm'}, dependencies
        if (not isinstance(answer, dict) or answer.get('unit') != 'm'
                or type(answer.get('value')) not in (float, int)
                or not math.isclose(answer['value'], distance, rel_tol=1e-12, abs_tol=1e-12)):
            raise ValueError('Camera-to-center answer differs from the accepted three-dimensional distance in metres')
        return dependencies

    if view.get('depth_kind') != 'optical_axis_z_m':
        raise ValueError('Point grouping requires optical-axis depth in metres')
    depth, valid = (capture.array(view, channel) for channel in ('depth', 'valid'))
    if depth.ndim != 2 or depth.shape != valid.shape:
        raise ValueError('Accepted depth and valid-pixel arrays must have matching image dimensions')
    points = parameters.get('points')
    if not isinstance(points, list) or not 4 <= len(points) <= 8:
        raise ValueError('Specify four to eight public points with ID, row and column')
    samples, pixels = {}, set()
    for point in [parameters.get('reference'), *points]:
        if not isinstance(point, dict):
            raise ValueError('Each public point and reference must declare id, row and column')
        key, row, column = (point.get(k) for k in ('id', 'row', 'column'))
        if (not isinstance(key, str) or not key or key in samples or type(row) is not int
                or type(column) is not int or not 0 <= row < depth.shape[0] or not 0 <= column < depth.shape[1]
                or (row, column) in pixels or not valid[row, column]):
            raise ValueError('Point IDs and pixels must be distinct and valid in the selected image')
        z = float(depth[row, column])
        if not math.isfinite(z) or z <= 0 or z in samples.values():
            raise ValueError('C06-T01 requires positive finite, distinct optical-axis depths')
        samples[key] = z
        pixels.add((row, column))
    reference = samples.pop(parameters['reference']['id'])
    ordered = sorted(samples, key=samples.get)
    groups = [[k for k in ordered if samples[k] < reference], [k for k in ordered if samples[k] > reference]]
    if derive:
        return {'groups': groups}, dependencies
    if answer != {'groups': groups}:
        raise ValueError('Ordered depth groups differ from the accepted public pixels')
    return dependencies
