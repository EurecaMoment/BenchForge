"""Freeze and upload a scene layer together with its texture dependencies."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import grpc
from capabilities.isaac_sim.compiled_upload import publish_compiled_usd, uses_shared_usd_upload
from service_access.request_context import RunCancelled
from storage.file_lock import file_lock
from storage.files import safe_path, write_json


# Losslessly export the readable USDA layer to compact USDC, preserving texture references in the same directory and reducing gRPC upload size.
def export_binary_usd(source, destination):
    source, destination = Path(source), Path(destination)
    if source.parent.resolve() != destination.parent.resolve() or destination.suffix.lower() != '.usdc':
        raise ValueError('Binary USD must be exported beside its source as a .usdc layer')
    from pxr import Usd

    stage = Usd.Stage.Open(str(source))
    if stage is None:
        raise ValueError('A100 scene compiler did not produce a readable USD layer')
    if not stage.GetRootLayer().Export(str(destination)):
        raise ValueError('OpenUSD could not export the scene as binary USDC')
    return destination


def _mesh_array_data(values, dtype):
    import numpy as np

    data = np.asarray(values, dtype=dtype, order='C')
    if dtype == np.float32 and not np.isfinite(data).all():
        raise ValueError('USD numbers must be finite')
    return data


def write_mesh_layer(scene_text, packed_meshes, destination, *, sublayers=()):
    """Populate typed mesh buffers without formatting and reparsing millions of USDA literals."""
    import numpy as np
    from pxr import Sdf

    layer = Sdf.Layer.CreateAnonymous('.usda')
    if not layer.ImportFromString(scene_text):
        raise ValueError('Invalid compiled USD layer')
    from concurrent.futures import ThreadPoolExecutor
    from tempfile import TemporaryDirectory
    from capabilities.isaac_sim.upload_access import MAX_UPLOAD_BYTES

    # USDC may compress below this estimate. Partition eagerly to avoid encoding
    # the entire stage a second time when the upload would exceed the limit.
    partition = sum(np.asarray(v).size * 4 for attrs in packed_meshes.values()
                    for v in attrs.values()) >= MAX_UPLOAD_BYTES
    children = []
    with TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary)
        for prim_path, attributes in packed_meshes.items():
            for name, values in attributes.items():
                spec = layer.GetAttributeAtPath(prim_path + '.' + name)
                dtype = np.int32 if spec.typeName == Sdf.ValueTypeNames.IntArray else np.float32
                if partition:
                    values = np.asarray(values)
                if partition and values.size * np.dtype(dtype).itemsize >= 1024 * 1024:
                    prefix = 'mesh_array' if destination.name == 'scene.usdc' else destination.stem + '-array'
                    filename = f'{prefix}_{len(children)}.usdc'
                    children.append((staging / filename, str(spec.path), str(spec.typeName),
                                     spec.variability == Sdf.VariabilityUniform, spec.custom, values, dtype))
                    spec.ClearDefaultValue()
                else:
                    data = _mesh_array_data(values, dtype)
                    spec.default = type(spec.typeName.defaultValue).FromNumpy(data)

        # OpenUSD holds the Python GIL during Export. Run separate processes and
        # stage one NumPy buffer per worker so the full scene is never serialized.
        names = [child[0].name for child in children]
        if children:
            def export(child):
                destination, path, type_name, uniform, custom, values, dtype = child
                buffer = destination.with_suffix('.npy')
                data = _mesh_array_data(values, dtype)
                np.save(buffer, data, allow_pickle=False)
                del data
                worker = Path(__file__).with_name('mesh_layer_worker.py')
                env = {**os.environ, 'OPENBLAS_NUM_THREADS': '1'}
                try:
                    subprocess.run([sys.executable, str(worker), str(buffer), str(destination),
                                    path, type_name, str(int(uniform)), str(int(custom))],
                                   check=True, env=env)
                finally:
                    buffer.unlink(missing_ok=True)

            children.sort(key=lambda child: child[5].size, reverse=True)
            with ThreadPoolExecutor(max_workers=4) as workers:
                list(workers.map(export, children))
        layer.subLayerPaths = list(layer.subLayerPaths) + list(sublayers) + names
        root = staging / destination.name
        if not layer.Export(str(root)):
            raise ValueError('OpenUSD could not export the scene as binary USDC')
        for name in names:
            (staging / name).replace(destination.parent / name)
        root.replace(destination)
    return destination


def scene_layer_dependencies(source):
    from pxr import Sdf

    root = source.parent.resolve()
    files, pending, visited = [], [source.resolve()], set()
    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        layer = Sdf.Layer.FindOrOpen(str(path))
        if layer is None:
            raise ValueError('Compiled scene USD cannot be opened')
        for name in reversed(layer.subLayerPaths):
            child = safe_path(path.parent, name, must_exist=True)
            if not child.is_relative_to(root):
                raise ValueError('Compiled scene layer is outside the bundle')
            pending.append(child)
        if path != source.resolve():
            files.append({'relative_path': path.relative_to(root).as_posix(), 'path': path})
    return files


def split_large_layer(source, limit):
    """Move oversized mesh attributes to sibling USD layers, preserving composed values."""
    from pxr import Sdf

    if source.stat().st_size <= limit:
        return scene_layer_dependencies(source)
    layer = Sdf.Layer.FindOrOpen(str(source))
    paths = []
    layer.Traverse(Sdf.Path.absoluteRootPath, paths.append)
    names = list(layer.subLayerPaths)
    for path in paths:
        attr = layer.GetAttributeAtPath(path)
        if not attr or not attr.typeName.isArray or not attr.HasDefaultValue():
            continue
        value = attr.default
        if len(value) < 65536:
            continue
        name = f'mesh_array_{len(names)}.usdc'
        child = Sdf.Layer.CreateAnonymous('.usda')
        prim = Sdf.CreatePrimInLayer(child, path.GetPrimPath())
        target = Sdf.AttributeSpec(prim, attr.name, attr.typeName, attr.variability, attr.custom)
        target.default = value
        if not child.Export(str(source.parent / name)):
            raise ValueError('Could not export geometry attribute: ' + str(path))
        attr.ClearDefaultValue()
        names.append(name)
    layer.subLayerPaths = names
    temporary = source.with_name('scene-partitioned.usdc')
    if not layer.Export(str(temporary)):
        raise ValueError('Could not export partitioned scene')
    temporary.replace(source)
    return scene_layer_dependencies(source)


def scene_upload_layers(source, directory, *, max_bytes=512 * 1024 * 1024):
    """Split a large USD into composition layers so identical geometry fits per-file transport limits."""
    from pxr import Sdf
    destination = directory / 'scene-layered.usda'
    if not destination.exists() and source.stat().st_size <= max_bytes:
        return source, []
    if not destination.exists():
        root = Sdf.Layer.OpenAsAnonymous(str(source))
        objects = root.GetPrimAtPath('/World/Objects')
        if not objects:
            raise ValueError('Cannot partition this USD: missing authored object scope')
        for index, obj in enumerate(list(objects.nameChildren)):
            name = f'object-{index}.usdc'
            part = Sdf.Layer.CreateAnonymous('.usda')
            Sdf.CreatePrimInLayer(part, objects.path)
            if not Sdf.CopySpec(root, obj.path, part, obj.path) or not part.Export(str(directory / name)):
                raise ValueError(f'Could not export scene object {obj.path}')
            if (directory / name).stat().st_size > max_bytes:
                raise ValueError(f'Object {obj.path} exceeds the per-file USD upload limit')
            del objects.nameChildren[obj.name]
            root.subLayerPaths.append(name)
        temp = directory / 'scene-layered.tmp.usda'
        if not root.Export(str(temp)):
            raise ValueError('Could not export composed scene layer')
        temp.replace(destination)
    layers = Sdf.Layer.FindOrOpen(str(destination))
    return destination, [{'relative_path': name, 'path': directory / name} for name in layers.subLayerPaths]


def capture_layer(directory, scene_text, packed_meshes):
    """Reuse an uploaded layer byte-for-byte when resuming a frozen attempt."""
    destination = directory / 'scene.usdc'
    if ((directory / 'asset.json').is_file() or (directory / 'asset-upload-progress.json').is_file()) and destination.is_file():
        # upload_asset_bundle validates the saved bytes against the original receipt.
        return destination
    if packed_meshes is not None:
        return write_mesh_layer(scene_text, packed_meshes, destination)
    source = directory / 'scene.usda'
    source.write_text(scene_text, encoding='utf-8')
    return export_binary_usd(source, destination)


# New collections retain source texture bytes; previously uploaded packages reuse their frozen manifests.
def stage_texture_dependencies(dependencies, directory):
    staged = []
    manifest = next((directory / name for name in ('asset.json', 'asset-upload-progress.json')
                     if (directory / name).is_file()), None)
    frozen = {row['relative_path']: row for row in json.loads(manifest.read_bytes()).get('files', [])} if manifest else {}
    for dependency in dependencies:
        relative = dependency['relative_path']
        source = Path(dependency['source_path'])
        target = safe_path(directory, relative)
        item = {'relative_path': relative, 'path': target}
        if relative in frozen and target.is_file():
            # upload_asset_bundle checks the staged bytes against the upload receipt.
            staged.append(item)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name('.' + target.name + '.part')
        factor = dependency.get('metallic_factor', 1.0)
        try:
            if relative not in frozen or factor == 1:
                from storage.immutable_files import link_or_copy

                link_or_copy(source, target)
                staged.append(item)
                continue
            shutil.copyfile(source, temporary)
            restore_baked = False
            if relative in frozen and factor != 1:
                with temporary.open('rb') as stream:
                    restore_baked = hashlib.file_digest(stream, 'sha256').hexdigest() != frozen[relative]['sha256']
            if restore_baked:
                # Published legacy OmniPBR stages baked the metallic factor into blue.
                import numpy as np
                from PIL import Image

                with Image.open(source) as image:
                    pixels = np.asarray(image).copy()
                    image_format = image.format
                if pixels.ndim != 3 or pixels.shape[2] < 3:
                    raise ValueError('Metallic-roughness texture must contain RGB channels')
                pixels[:, :, 2] = np.rint(
                    pixels[:, :, 2].astype(np.float32) * factor
                ).astype(pixels.dtype)
                Image.fromarray(pixels).save(temporary, format=image_format)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        staged.append(item)
    return staged


# Generate immutable manifests for scenarios and sidecar files, and verify each A100 upload receipt.
def upload_asset_bundle(client, source, directory, dependencies=(), *, stop=None):
    with file_lock(directory / '.asset-upload.lock'):
        return _upload_asset_bundle(client, source, directory, dependencies, stop)


def _upload_asset_bundle(client, source, directory, dependencies, stop):
    receipt = directory / 'asset.json'
    endpoint = client.endpoint
    files = [{'relative_path': source.name, 'path': source}]
    files.extend(dependencies)
    manifest = []
    for item in files:
        path = safe_path(directory, item['relative_path'], must_exist=True)
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        manifest.append({'relative_path': item['relative_path'], 'sha256': digest,
                         'size_bytes': path.stat().st_size})
    manifest.sort(key=lambda row: row['relative_path'])
    if len({row['relative_path'] for row in manifest}) != len(manifest):
        raise ValueError('A100 asset bundle contains duplicate relative paths')
    digest = next(row['sha256'] for row in manifest if row['relative_path'] == source.name)
    if receipt.exists():
        value = json.loads(receipt.read_text())
        previous = value.get('files')
        if previous is None:
            if not dependencies and value.get('sha256') == digest:
                return {key: value[key] for key in ('asset_id', 'relative_path')}
            raise ValueError('Frozen A100 asset receipt predates texture bundle support')
        if value.get('sha256') != digest or previous != manifest or value.get('endpoint', endpoint) != endpoint:
            raise ValueError('Frozen scene asset changed after upload')
        return {key: value[key] for key in ('asset_id', 'relative_path')}

    journal = directory / 'asset-upload-progress.json'
    def new_upload():
        return {'asset_id': 'benchforge-' + uuid.uuid4().hex, 'endpoint': endpoint,
                'files': manifest, 'confirmed': {}}
    state = json.loads(journal.read_text()) if journal.exists() else new_upload()
    if state['files'] != manifest or state['endpoint'] != endpoint:
        raise ValueError('Frozen asset upload manifest or endpoint changed')
    by_name = {row['relative_path']: row for row in manifest}
    # Resolve any ambiguous legacy RPC receipt before staging a large shared file.
    files.sort(key=lambda item: uses_shared_usd_upload(
        client, item['relative_path'], by_name[item['relative_path']]['size_bytes']))
    deadline = time.monotonic() + min(client.job_timeout, 1800)
    retried = rotated = False
    while True:
        write_json(journal, state)
        try:
            for item in files:
                name = item['relative_path']
                expected = by_name[name]
                uploaded = state['confirmed'].get(name)
                if uploaded is None:
                    path = safe_path(directory, name, must_exist=True)
                    if uses_shared_usd_upload(client, name, expected['size_bytes']):
                        from capabilities.isaac_sim.grpc.transport import upload_slot

                        with upload_slot(endpoint, deadline, stop):
                            uploaded = publish_compiled_usd(client.shared_upload_root, path,
                                state['asset_id'], expected, deadline=deadline, stop=stop, link_frozen=True)
                    else:
                        uploaded = client.upload(path, asset_id=state['asset_id'], relative_path=name,
                            sha256=expected['sha256'], deadline=deadline, stop=stop)
                size = uploaded.get('size_bytes')
                if isinstance(size, str) and size.isdecimal():
                    size = int(size)
                if (uploaded.get('asset_id') != state['asset_id'] or uploaded.get('relative_path') != name
                        or uploaded.get('sha256') != expected['sha256'] or type(size) is not int
                        or size != expected['size_bytes']):
                    raise ValueError('A100 asset bundle upload receipt does not match its frozen file')
                if name not in state['confirmed']:
                    state['confirmed'][name] = {**expected, 'asset_id': state['asset_id']}
                    write_json(journal, state)
            break
        except grpc.RpcError as error:
            if stop is not None and stop.is_set():
                raise RunCancelled('Isaac Sim asset upload cancelled') from error
            if time.monotonic() >= deadline:
                raise
            if error.code() == grpc.StatusCode.ALREADY_EXISTS and not rotated:
                # A reply may have been lost. The protocol cannot attest the existing bytes.
                state, rotated = new_upload(), True
            elif error.code() in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) and not retried:
                retried = True
            else:
                raise
    asset_id = state['asset_id']
    value = {'asset_id': asset_id, 'relative_path': source.name, 'endpoint': endpoint,
             'sha256': digest, 'files': manifest}
    write_json(receipt, value)
    journal.unlink(missing_ok=True)
    return {key: value[key] for key in ('asset_id', 'relative_path')}
