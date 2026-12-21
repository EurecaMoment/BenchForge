"""Resolve explicitly declared public observations without reading private evidence."""
import math
import mimetypes
from pathlib import Path, PurePosixPath


CHANNEL_ALIASES = {'rgb_marked': 'rgb', 'contact_records': 'contact', 'contacts': 'contact',
                   'point_cloud': 'rgbd_point_cloud'}
SENSOR_CHANNELS = frozenset({'imu', 'contact', 'rgbd_point_cloud'})


def observation_channels(channels):
    if not isinstance(channels, (tuple, list)) or any(not isinstance(name, str) for name in channels):
        raise ValueError('observation_requirements.channels must be a list of channel names')
    return {CHANNEL_ALIASES.get(name, name) for name in channels}


def sensor_channels(channels):
    return observation_channels(channels) & SENSOR_CHANNELS


def validate(entries, media_count, assets):
    if not isinstance(entries, list) or not entries:
        raise ValueError('observation_inputs must be a nonempty list')
    seen = set()
    for ref in entries:
        if (not isinstance(ref, dict) or
                set(ref) - {'source', 'index', 'label', 'representation', 'timestamp_s'}):
            raise ValueError('Invalid observation_inputs entry')
        source = ref.get('source')
        index = ref.get('index')
        label = ref.get('label')
        representation = ref.get('representation')
        if (source not in ('media', 'assets') or type(index) is not int or
                not 0 <= index < (media_count if source == 'media' else len(assets)) or
                not isinstance(label, str) or not label.strip() or
                representation not in ('image', 'sensor_table', 'sensor_files')):
            raise ValueError('Invalid public observation reference, label or representation')
        if 'timestamp_s' in ref:
            timestamp = ref['timestamp_s']
            if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or timestamp < 0:
                raise ValueError('Observation timestamp_s must be finite and nonnegative')
        if representation != 'image' and (
                source != 'assets' or Path(assets[index]).suffix.lower() != '.json'):
            raise ValueError('Sensor observations must reference a public JSON manifest')
        if representation == 'image' and source == 'assets' and not image_type(assets[index]):
            raise ValueError('Image observation must reference a public raster image')
        if (source, index) in seen:
            raise ValueError('Duplicate public observation reference')
        seen.add((source, index))


def image_type(name):
    mime = mimetypes.guess_type(name)[0]
    if mime in {'image/png', 'image/jpeg', 'image/webp', 'image/bmp', 'image/gif', 'image/tiff'}:
        return mime
    return None


def row_files(row, field):
    files = row.get(field, [])
    return [files] if isinstance(files, str) else files


def references(row):
    presentation = row.get('question_presentation') or {}
    media = row_files(row, 'media')
    assets = row_files(row, 'assets')
    declared = presentation.get('observation_inputs')
    display = presentation.get('image_display')
    if declared is not None:
        validate(declared, len(media), assets)
        return declared
    if display is not None:
        return [{**ref, 'representation': 'image'} for ref in display['evaluation']]
    labels = presentation.get('media_labels', [])
    return [{'source': 'media', 'index': index, 'representation': 'image',
             'label': labels[index] if index < len(labels) else f'Image {index + 1}'}
            for index in range(len(media))]


def public_file(root, relative):
    if not isinstance(relative, str) or '\\' in relative:
        raise ValueError('Public observations require a package-relative path')
    name = PurePosixPath(relative)
    if name.is_absolute() or not name.parts or '..' in name.parts or ':' in relative:
        raise ValueError('Public observation is outside its package')
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Public observation is outside its package')
    return path
