"""Validate the declared public asset closure before freezing or publishing it."""
import json
from pathlib import Path

from capabilities.dataset_authoring.public_sensors import (
    SCHEMA as PUBLIC_SENSOR_SCHEMA_V2, is_sensor_page, validate_sensor_manifest, validate_sensor_pages,
)
from capabilities.dataset_authoring.replay_cache import cached_file
from storage.artifacts import read


PRIVATE_ASSET_FIELDS = {'answer', 'answers', 'oracle', 'oracle_detail', 'ground_truth', 'gold',
                        'authority', 'private', '_benchforge_derived_answer', 'objects_gt', 'object_gt', 'point_world',
                        'settled_center_m', 'size_xyz_m', 'world_transform'}
PUBLIC_IMAGE_SUFFIXES = {'.bmp', '.jpeg', '.jpg', '.png', '.tif', '.tiff', '.webp'}
PUBLIC_VIDEO_SUFFIXES = {'.avi', '.m4v', '.mkv', '.mov', '.mp4', '.webm'}
PRIVATE_PATH_PARTS = {'answer', 'answers', 'authority', 'gold', 'oracle', 'private', 'sft'}


PUBLIC_SENSOR_SCHEMA = 'public-sensor-observations/v1'
PUBLIC_SENSOR_COLUMNS = {
    'lidar': {'x_m', 'y_m', 'z_m', 'range_m', 'intensity', 'timestamp_s', 'ring'},
    'trajectory': {'timestamp_s', 'x_m', 'y_m', 'z_m', 'qw', 'qx', 'qy', 'qz',
                   'speed_mps', 'heading_deg'},
    'measurements': {'timestamp_s', 'range_m', 'bearing_deg', 'elevation_deg', 'value'},
}


def sensor_page_references(value):
    if value.get('schema') == PUBLIC_SENSOR_SCHEMA_V2:
        validate_sensor_manifest(value)
        return [(name, len(value['columns'])) for name in value['pages']]
    sensor = value.get('sensor')
    columns = value.get('columns')
    pages = value.get('pages')
    if (set(value) != {'schema', 'sensor', 'columns', 'pages'}
            or not isinstance(sensor, str) or sensor not in PUBLIC_SENSOR_COLUMNS
            or not isinstance(columns, list) or not columns
            or any(not isinstance(name, str) or name not in PUBLIC_SENSOR_COLUMNS[sensor] for name in columns)
            or len(set(columns)) != len(columns)
            or not isinstance(pages, list) or not pages
            or any(not isinstance(name, str) or Path(name).suffix.lower() != '.npy' for name in pages)
            or len(set(pages)) != len(pages)):
        raise ValueError('Public sensor manifest requires a supported sensor, numeric columns and distinct NPY pages')
    return [(name, len(columns)) for name in pages]


# Extract public asset references actually consumed by the published RGB-D calibration reader.
def public_asset_references(value):
    """References consumed by the existing published RGB-D calibration reader."""
    references = []
    schema = value.get('schema') if isinstance(value, dict) else None
    if schema == 'public-camera-scale/v1':
        if value.get('local_axes_asset'):
            references.append(value['local_axes_asset'])
        frames = value.get('frames', [])
    elif schema == 'public-camera-sensor/v1':
        frames = [value]
    else:
        return references
    for frame in frames:
        if frame.get('sensor_asset'):
            references.append(frame['sensor_asset'])
        if frame.get('depth'):
            references.extend(frame['depth'][key] for key in ('asset', 'valid_mask'))
        references.extend(frame.get('object_masks', {}).values())
    return references


# Verify only the explicitly declared public asset whitelist, inspect contents, and prevent leakage of private ground truth.
def validate_public_assets(files, private_source=None, cache=None):
    """Validate the explicit whitelist only; never discover additional files."""
    files = tuple(Path(entry) for entry in files)
    approved = set(files)
    private_source = Path(private_source).resolve() if private_source else None
    versions = {}
    sensor_pages = {}
    referenced_arrays = set()
    public_sensor_bundles = []
    for file in files:
        if not file.is_file() or not file.stat().st_size:
            raise ValueError('Missing or empty declared public asset: ' + str(file))
        stat = file.stat()
        version = (str(file), stat.st_size, stat.st_mtime_ns)
        versions[file] = version
        if (file == private_source or file.suffix.lower() in ('.usd', '.usda', '.usdc') or
            PRIVATE_PATH_PARTS & {part.casefold() for part in file.parts} or
            file.name.casefold() in ('authority.jsonl', 'gold.jsonl', 'sft.jsonl')):
            raise ValueError('Private source/authority/native scene cannot be a public asset')
        if file.suffix.lower() != '.json':
            continue
        if stat.st_size > 2 * 1024 * 1024:
            raise ValueError('Public asset JSON exceeds the supported size')
        # Recursively inspect public JSON, rejecting it if private answers or object ground truth fields are found.
        def no_private_fields(node):
            if isinstance(node, dict):
                if PRIVATE_ASSET_FIELDS & {str(key).casefold() for key in node}:
                    raise ValueError('Public asset contains private answer or object-truth fields')
                for child in node.values():
                    no_private_fields(child)
            elif isinstance(node, list):
                for child in node:
                    no_private_fields(child)

        cached = cache.get(version) if cache is not None else None
        if cached is None:
            value = read(file)
            no_private_fields(value)
            schema = value.get('schema') if isinstance(value, dict) else None
            manifest = value if schema == PUBLIC_SENSOR_SCHEMA_V2 else None
            if schema in (PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2):
                references = sensor_page_references(value)
            else:
                references = [(ref, None) for ref in public_asset_references(value)]
            if cache is not None:
                cache[version] = (references, manifest)
        else:
            references, manifest = cached
        pages = []
        for reference, width in references:
            if not isinstance(reference, str) or not reference:
                raise ValueError('Public calibration has an invalid attachment reference')
            path = Path(reference)
            if path.is_absolute() or '..' in path.parts or '\\' in reference or ':' in reference:
                raise ValueError('Public calibration attachments must stay relative to their bundle')
            target = (file.parent / path).resolve()
            target.relative_to(file.parent)
            if target not in approved:
                raise ValueError('Public attachment is absent from the declared asset closure: ' + reference)
            if is_sensor_page(target.name):
                referenced_arrays.add(target)
            if manifest is not None:
                if any(target == page for page in pages):
                    raise ValueError('Public sensor page path aliases another declared page')
                pages.append(target)
            elif width is not None:
                if target in sensor_pages and sensor_pages[target] != width:
                    raise ValueError('Public sensor page has conflicting column declarations')
                sensor_pages[target] = width
        if manifest is not None:
            public_sensor_bundles.append((file, manifest, pages))
    if any(is_sensor_page(file.name) and file not in referenced_arrays for file in files):
        raise ValueError('Public NPY assets require a declared sensor or calibration manifest')
    for manifest_file, manifest, pages in public_sensor_bundles:
        binding = tuple(versions[path] for path in pages)
        cached_file(manifest_file, 'public_sensor_bundle',
                    lambda: validate_sensor_pages(manifest, pages), binding=binding)
    if any(version[1:] != (file.stat().st_size, file.stat().st_mtime_ns) for file, version in versions.items()):
        raise ValueError('Public asset changed during validation')
    if sensor_pages:
        import numpy as np

        for path, width in sensor_pages.items():
            def check_page():
                page = np.load(path, mmap_mode='r', allow_pickle=False)
                if page.ndim != 2 or not len(page) or page.shape[1] != width or page.dtype.kind not in 'biuf':
                    raise ValueError('Public sensor page must be a nonempty numeric matrix matching its declared columns')
            cached_file(path, 'public_sensor_page', check_page, binding=width)
    return versions


def sensor_files(manifest_path, approved, read_bytes):
    from capabilities.dataset_authoring.observation_inputs import public_file

    manifest = json.loads(read_bytes(manifest_path, limit=2 * 1024 * 1024))
    if not isinstance(manifest, dict) or manifest.get('schema') not in (PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2):
        raise ValueError('Sensor observation requires a public sensor manifest')
    pages = [public_file(manifest_path.parent, name) for name, _ in sensor_page_references(manifest)]
    if not set(pages) <= approved:
        raise ValueError('Sensor page is absent from declared public assets')
    validate_public_assets([manifest_path, *pages])
    return manifest, pages


def _read_json(path, read_bytes):
    limit = 2 * 1024 * 1024
    if path.stat().st_size > limit:
        raise ValueError('Public observation JSON exceeds the supported size')
    return json.loads(read_bytes(path, limit=limit))


def public_json_bundle(path, approved, read_bytes):
    from capabilities.dataset_authoring.observation_inputs import public_file

    value = _read_json(path, read_bytes)
    if not isinstance(value, dict) or value.get('schema') in {
            PUBLIC_SENSOR_SCHEMA, PUBLIC_SENSOR_SCHEMA_V2}:
        raise ValueError('Public JSON observations require a JSON object; sensor manifests use a sensor representation')
    files = []
    seen = {path.resolve()}

    def visit(document, parent):
        for name in public_asset_references(document):
            file = public_file(parent, name)
            if file not in approved:
                raise ValueError('Calibration attachment is absent from the declared public assets')
            if file in seen:
                continue
            seen.add(file)
            files.append(file)
            if file.suffix.lower() == '.json':
                child = _read_json(file, read_bytes)
                visit(child, file.parent)

    visit(value, path.parent)
    validate_public_assets([path, *files])
    return value, files
