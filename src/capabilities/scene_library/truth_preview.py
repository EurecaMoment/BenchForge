"""Read registered simulator arrays and produce a bounded visual preview."""

import base64
from io import BytesIO
from pathlib import Path
import re

CHANNELS = {
    'depth': ('depth', 'depth_m'),
    'range': ('range', 'range_m'),
    'normal': ('normal_world', 'normal_world'),
    'instance': ('instance', 'instance_id'),
    'semantic': ('semantic', 'semantic_id'),
    'valid': ('valid', 'valid'),
}
LAYER_NAME = r'(depth|range|normal|instance|semantic|valid)'
SNAPSHOT_LAYER = re.compile(r'(capture/view_\d+)\.(layer|raw)-' + LAYER_NAME + r'\.json')
EPISODE_LAYER = re.compile(r'(registered_trajectories/trajectory-[0-9a-f]{32})/frame_(\d+)\.layer-' + LAYER_NAME + r'\.json')
MAX_PREVIEW_EDGE = 640


def snapshot_layer_path(frame, name):
    suffix, _ = CHANNELS[name]
    for extension in ('.npy.zst', '.npy'):
        candidate = frame.with_name(f'{frame.stem}_{suffix}{extension}')
        if candidate.resolve() == candidate.absolute() and candidate.is_file():
            return candidate
    return None


def id_labels(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, label in value.items():
        if isinstance(label, dict):
            label = next((label[k] for k in ('label', 'semantic_label', 'class', 'prim_path')
                          if isinstance(label.get(k), str)), '')
        if label and isinstance(label, str):
            result[str(key)] = label
    return result


def layer_preview(channel, array, validity=None, labels=None):
    import numpy as np
    from PIL import Image

    dimensions = 3 if channel == 'normal' else 2
    if array.ndim != dimensions or (dimensions == 3 and array.shape[2] != 3):
        raise ValueError('Unexpected shape for the recorded layer')
    height, width = array.shape[:2]
    if min(width, height) < 1 or (validity is not None and validity.shape != (height, width)):
        raise ValueError('Layer dimensions disagree with the recorded validity mask')
    step = max(1, (max(width, height) + MAX_PREVIEW_EDGE - 1) // MAX_PREVIEW_EDGE)
    sample = array[::step, ::step]
    valid = validity[::step, ::step].astype(bool) if validity is not None else np.ones(sample.shape[:2], dtype=bool)
    details = {'width': width, 'height': height}
    if channel in ('depth', 'range'):
        valid &= np.isfinite(sample) & (sample > 0)
        # Use the source array to set the scale, including pixels omitted in the thumbnail.
        source_valid = np.isfinite(array) & (array > 0)
        if validity is not None:
            source_valid &= validity.astype(bool)
        values = array[source_valid]
        low, high = (float(values.min()), float(values.max())) if values.size else (0., 0.)
        normalized = np.zeros(sample.shape, dtype=np.float32)
        if high > low:
            normalized[valid] = (sample[valid] - low) / (high - low)
        # Blue to yellow, with black reserved for invalid pixels.
        colors = np.array([[45, 84, 203], [32, 185, 168], [250, 220, 90]])
        rgb = np.stack([np.interp(normalized, (0, .5, 1), colors[:, axis]) for axis in range(3)], axis=-1)
        if values.size:
            details['scale'] = [low, high]
    elif channel == 'normal':
        valid &= np.isfinite(sample).all(axis=-1) & np.any(sample != 0, axis=-1)
        rgb = (np.clip(np.nan_to_num(sample), -1, 1) + 1) * 127.5
    elif channel == 'valid':
        valid = sample.astype(bool)
        rgb = np.full((*sample.shape, 3), (235, 244, 250), dtype=np.uint8)
    else:
        valid &= sample > 0
        ids = sample.astype(np.uint32)
        # Assign colors from IDs so the same ID stays the same color across views.
        hues = ids * np.uint32(2654435761)
        rgb = np.stack([48 + ((hues >> bit) & 255) * 207 // 255 for bit in (0, 8, 16)], axis=-1)
        visible, first = np.unique(ids[valid], return_index=True)
        shown_colors = rgb[valid][first[:200]]
        details['legend'] = [{'id': int(i), 'label': (labels or {}).get(str(i), ''), 'rgb': color.tolist()}
                             for i, color in zip(visible[:200], shown_colors)]
    rgb[~valid] = 0
    buffer = BytesIO()
    Image.fromarray(rgb.astype(np.uint8)).save(buffer, format='PNG', compress_level=3)
    details['image'] = 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
    return details


def snapshot_layer(frame, channel, metadata, raw):
    source = snapshot_layer_path(frame, channel)
    if source is None:
        return {'error': 'This view has no recorded layer', 'status_code': 404}
    if raw:
        return {'source_path': str(source), 'content_type': 'application/octet-stream'}
    from storage.capture_arrays import load_capture_array

    validity = snapshot_layer_path(frame, 'valid')
    labels = id_labels(metadata.get(channel + '_info', {}).get('idToLabels'))
    return {'data': layer_preview(channel, load_capture_array(source),
                                  load_capture_array(validity) if validity and channel != 'valid' else None, labels)}


def episode_file(base, artifact):
    file = Path(artifact.get('path', ''))
    if (not file.is_relative_to(base) or file.resolve() != file or not file.is_file()
            or [file.stat().st_size, file.stat().st_mtime_ns] != artifact.get('version')):
        return None
    return file


def episode_layer(base, frame, channel, read_json):
    import numpy as np

    inputs = frame.get('private_inputs', {})
    archive = episode_file(base, inputs.get('annotations.npz', {}))
    if archive is None:
        return {'error': 'The recorded arrays are unavailable', 'status_code': 404}
    _, key = CHANNELS[channel]
    labels_source = episode_file(base, inputs.get('labels.json', {}))
    labels = read_json(labels_source) if labels_source and channel in ('instance', 'semantic') else {}
    from storage.capture_arrays import load_capture_array

    with load_capture_array(archive) as arrays:
        if key not in arrays:
            return {'error': 'This sample has no recorded layer', 'status_code': 404}
        validity = arrays['valid'] if 'valid' in arrays and channel != 'valid' else None
        data = layer_preview(channel, arrays[key], validity,
                             id_labels(labels.get('instances' if channel == 'instance' else 'classes')))
    return {'data': data}
