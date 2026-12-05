"""Bind observations and deterministic answers to service-certified inputs."""
import hashlib
import json
import math
import os
from pathlib import Path
import zipfile

from capabilities.dataset_authoring.adapters import BUILTINS, oracle
from capabilities.task_catalog.execution_support import NATIVE_CENTER_COUNT
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import retained_references
from storage.artifacts import read, select
from storage.confined_files import open_read


class MissingObservation(ValueError):
    """The declared frame or its required provenance is not available yet."""


def open_workspace_source(path):
    path = workspace_path(path)
    if os.name == 'posix':
        return open_read(current_access().root_path, path)
    return path.open('rb')


def _matches_rgb(stream, certificate):
    if certificate['sha256']:
        return hashlib.file_digest(stream, 'sha256').hexdigest() == certificate['sha256']
    # Older terminal native jobs can omit a transport digest. Compare the
    # service-owned RGB file directly instead of trusting the submitted archive.
    with Path(certificate['rgb_path']).open('rb') as native:
        while chunk := native.read(1024 * 1024):
            if stream.read(len(chunk)) != chunk:
                return False
        return not stream.read(1)


def _certificate(receipt, ref):
    cert = next((row for row in receipt.get('retained_frames', [])
                 if all(row.get(key) == value for key, value in ref.items())), None)
    if cert is None:
        raise MissingObservation('No certified retained frame matches the declared batch, job and view IDs')
    return cert


def observation_sources(record, base, receipt):
    """Bind each original capture path or exact retained RGB copy and its optional export."""
    provenance = record.get('provenance') or {}
    refs = retained_references(provenance)
    media = record.get('media', [])
    if refs and len(refs) != len(media):
        raise MissingObservation('Retained frame references must align one-for-one with media')
    dependencies, files = set(), set()
    for index, name in enumerate(media):
        path = Path(base) / name
        ref = refs[index] if refs else None
        if ref is None:
            file = path.resolve()
            capture = Path(receipt['source_directory']).resolve() / 'capture'
            if not file.is_relative_to(capture) or str(file) not in receipt.get('artifacts', []):
                raise ValueError('S3 public observations must come from the accepted scene capture or a certified retained frame')
        else:
            cert = _certificate(receipt, ref)
            native = Path(cert['rgb_path'])
            file = native if path == native else workspace_path(path)
            with (native.open('rb') if file == native else open_workspace_source(path)) as stream:
                if os.fstat(stream.fileno()).st_size != cert['size'] or not _matches_rgb(stream, cert):
                    raise ValueError('Public observation bytes differ from the certified retained RGB')
            raw = provenance['retained_frames'][index] if 'retained_frames' in provenance else provenance
            archive_name = raw.get('frame_source_archive', raw.get('zip_path'))
            if archive_name:
                archive = workspace_path(Path(base) / archive_name)
                with open_workspace_source(archive) as stream, zipfile.ZipFile(stream) as bundle:
                    if (bundle.namelist().count('frame.json') != 1 or bundle.namelist().count('rgb.png') != 1
                            or bundle.getinfo('frame.json').file_size > 128 * 1024
                            or bundle.getinfo('rgb.png').file_size != cert['size']
                            or json.loads(bundle.read('frame.json')) != cert['frame']):
                        raise ValueError('Frame archive disagrees with its certified retained frame')
                    with bundle.open('rgb.png') as rgb:
                        if not _matches_rgb(rgb, cert):
                            raise ValueError('Frame archive RGB differs from the certified retained RGB')
                dependencies.add(archive)
            dependencies.update((native, Path(cert['receipt_path'])))
        files.add(file)
    return files, dependencies


def _retained_input(node, refs, receipt, dependencies, cache):
    """Resolve one oracle input against the same media slot's private native frame."""
    index, name, selector = node['media_index'], node['artifact'], node['selector']
    if type(index) is not int or not 0 <= index < len(refs) or refs[index] is None:
        raise ValueError('Retained oracle input must reference a bound media index')
    cert = _certificate(receipt, refs[index])
    dependencies.add(Path(cert['receipt_path']))
    if name == 'frame.json':
        return select(cert['frame'], selector)
    if name not in cert.get('private_inputs', {}):
        raise ValueError('Retained oracle input must use certified frame calibration, labels or native arrays')
    file = cert['private_inputs'][name]
    path = Path(file['path'])
    if path not in dependencies:
        with path.open('rb') as stream:
            if os.fstat(stream.fileno()).st_size != file['size'] or (
                    file['sha256'] and hashlib.file_digest(stream, 'sha256').hexdigest() != file['sha256']):
                raise ValueError('Retained annotation bytes differ from the native delivery')
        dependencies.add(path)
    if name == 'labels.json':
        if path not in cache:
            cache[path] = read(path)
        return select(cache[path], selector)
    # Read only the required channel. A pixel can be scalar or a normal vector.
    import numpy as np
    parts = selector.split('/')
    if (len(parts) not in (4, 5) or parts[0] or parts[1] not in
            ('depth_m', 'range_m', 'normal_world', 'instance_id', 'semantic_id', 'valid')
            or not all(part.isascii() and part.isdecimal() for part in parts[2:])):
        raise ValueError('Retained array selector must identify /channel/row/column with an optional component')
    key = (path, parts[1])
    if key not in cache:
        with np.load(path, allow_pickle=False) as arrays:
            cache[key] = arrays[parts[1]]
    return cache[key][tuple(map(int, parts[2:]))].tolist()


def _radius_count(native_inputs, parameters):
    radius = parameters['radius']
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Native radius count requires a positive finite radius in metres')
    centers = {}
    for item in native_inputs['objects']:
        identifier, center = item['id'], item['center']
        if (not isinstance(identifier, str) or not identifier or identifier in centers
                or not isinstance(center, list) or len(center) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in center)):
            raise ValueError('Native radius count requires distinct entity IDs and finite 3D centers')
        centers[identifier] = center
    anchor = centers.pop(parameters['anchor'])
    return {'value': sum(math.dist(anchor, center) <= radius for center in centers.values())}


# 验证答案直接来自已验收文件，或可由受支持裁判从全部已验收输入精确重算。
def _camera_depth_order(native_inputs, parameters):
    camera = native_inputs['camera']
    if (camera['id'] != parameters['camera'] or camera['matrix_layout'] != 'usd_row_vectors'
            or camera['depth_kind'] != 'optical_axis_z_m'
            or camera['convention'] != 'USD camera -Z forward +Y up'):
        raise ValueError('Depth comparison requires the designated calibrated USD frame')
    first, second = native_inputs['objects']
    if (first['id'], second['id']) != (parameters['A'], parameters['B']) or first['id'] == second['id']:
        raise ValueError('Depth comparison targets must match the two public object IDs')
    matrix = camera['transform']
    origin = matrix[3][:3]
    forward = [-axis for axis in matrix[2][:3]]
    epsilon = parameters['epsilon']
    if (not math.isclose(math.hypot(*forward), 1.0, abs_tol=1e-5)
            or not math.isfinite(epsilon) or epsilon < 0):
        raise ValueError('Depth ordering requires a unit optical axis and a finite tolerance')
    depths = [sum((value-origin[i])*forward[i] for i,value in enumerate(obj['center'])) for obj in (first,second)]
    if any(not math.isfinite(value) or value <= 0 for value in depths):
        raise ValueError('Both objects must be in front of the selected camera')
    delta = depths[0] - depths[1]
    if abs(delta) <= epsilon:
        return {'label': '相同'}
    return {'label': '更小' if delta < 0 else '更大'}


def validate_source_binding(template, record, base, receipt, answer):
    """Return every source that must remain unchanged after S3 validation.

    An accepted answer file is usable directly. A separately authored annotation
    must declare a supported deterministic oracle and bind every input leaf to
    an accepted JSON file and selector; copied answers and literal inputs fail.
    """
    approved = {Path(name).resolve() for name in receipt.get('artifacts', [])}
    provenance = record.get('provenance') or {}
    source = Path(provenance['path'])
    source = source.resolve() if source.is_absolute() else (Path(base) / source).resolve()
    if source in approved:
        return {source}
    derivation = provenance.get('derivation') or {}
    if (derivation.get('schema') == 'benchforge.native-derivation/v1'
            and derivation.get('oracle') == 'native-mesh-axis/v1'):
        from capabilities.dataset_authoring.native_axis import validate_mesh_axis
        return {source, *validate_mesh_axis(template, record, receipt, derivation.get('entity_id'), answer)}
    if derivation.get('schema') == 'benchforge.native-derivation/v1' and derivation.get('oracle') == 'native-mesh-size-order/v1':
        from capabilities.dataset_authoring.native_axis import validate_mesh_size_order
        return {source, *validate_mesh_size_order(template, record, receipt, answer)}
    native_count = template['id'] == 'C11-T01' and derivation.get('oracle') == NATIVE_CENTER_COUNT
    camera_depth_order = template['id'] == 'C05-T01' and derivation.get('oracle') == 'native-camera-depth-order/v1'
    builtin = template['id'] in BUILTINS and derivation.get('oracle') == 'builtin-template/v1'
    if derivation.get('schema') != 'benchforge.native-derivation/v1' or not (builtin or native_count or camera_depth_order):
        raise ValueError('Answer source is not covered by the service acceptance and has no supported native derivation')
    dependencies = {source}
    refs = retained_references(provenance)
    cache = {}

    # 递归解析派生裁判输入，每个叶子必须引用已验收JSON字段。
    def resolve(node):
        if isinstance(node, dict) and set(node) == {'media_index', 'artifact', 'selector'}:
            return _retained_input(node, refs, receipt, dependencies, cache)
        if isinstance(node, dict) and set(node) == {'path', 'selector'}:
            path = Path(node['path'])
            path = path.resolve() if path.is_absolute() else (Path(base) / path).resolve()
            if path not in approved:
                raise ValueError('Derived answer inputs must be covered by the service acceptance')
            dependencies.add(path)
            return select(read(path), node['selector'])
        if isinstance(node, dict) and node:
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list) and node:
            return [resolve(value) for value in node]
        raise ValueError('Every derived oracle input must reference an accepted native JSON field')

    try:
        native_inputs = resolve(derivation.get('inputs'))
        if camera_depth_order:
            selected_view = next((ref for ref in record.get('media', []) if Path(ref).stem == record['parameters']['camera']), None)
            expected_camera = Path(receipt['source_directory']).resolve()/'capture'/(record['parameters']['camera'] + '.json')
            camera_nodes = derivation['inputs']['camera'].values()
            if not selected_view or any(Path(node['path']).resolve() != expected_camera for node in camera_nodes):
                raise ValueError('Optical-depth truth must use the public image’s calibrated native observation')
            expected_fields = {'id':'/frame_id','matrix_layout':'/camera/matrix_layout','depth_kind':'/depth_kind',
                               'convention':'/camera/convention','transform':'/camera/T_world_camera_usd'}
            if {key:node.get('selector') for key,node in derivation['inputs']['camera'].items()} != expected_fields:
                raise ValueError('Optical-depth oracle requires the certified camera frame and transform')
            for node in derivation['inputs']['objects']:
                center=node['center']
                entity_id=resolve(node['id'])
                entity_path=Path(receipt['source_directory']).resolve()/'capture/evidence.json'
                if (Path(center['path']).resolve()!=entity_path
                        or center.get('selector')!=f'/entities/{entity_id}/current_center'):
                    raise ValueError('Depth comparison object center must match the accepted entity ID')
            replayed = _camera_depth_order(native_inputs, record['parameters'])
        elif native_count:
            replayed = _radius_count(native_inputs, record['parameters'])
        else:
            replayed = oracle(template['id'], native_inputs)
    except (KeyError, IndexError, TypeError, ZeroDivisionError) as error:
        raise ValueError('Accepted native fields do not satisfy this template oracle') from error
    if replayed != answer:
        raise ValueError('Derived answer does not match replay from accepted native inputs')
    return dependencies
