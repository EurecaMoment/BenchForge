"""Freeze and upload a scene layer together with its texture dependencies."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from pathlib import Path

import grpc
from service_access.request_context import RunCancelled
from storage.file_lock import file_lock
from storage.files import safe_path, write_json


# 将可读 USDA 层无损导出为紧凑 USDC，保留同目录贴图引用并降低 gRPC 上传体积。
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


def write_mesh_layer(scene_text, packed_meshes, destination):
    """Populate typed mesh buffers without formatting and reparsing millions of USDA literals."""
    import numpy as np
    from pxr import Sdf

    layer = Sdf.Layer.CreateAnonymous('.usda')
    if not layer.ImportFromString(scene_text):
        raise ValueError('Invalid compiled USD layer')
    for prim_path, attributes in packed_meshes.items():
        for name, values in attributes.items():
            spec = layer.GetAttributeAtPath(prim_path + '.' + name)
            dtype = np.int32 if spec.typeName == Sdf.ValueTypeNames.IntArray else np.float32
            data = np.asarray(values, dtype=dtype, order='C')
            if dtype == np.float32 and not np.isfinite(data).all():
                raise ValueError('USD numbers must be finite')
            spec.default = type(spec.typeName.defaultValue).FromNumpy(data)
    if not layer.Export(str(destination)):
        raise ValueError('OpenUSD could not export the scene as binary USDC')
    return destination


def scene_upload_layers(source, directory, *, max_bytes=512 * 1024 * 1024):
    """Split a large USD into composition layers so identical geometry fits per-file transport limits."""
    from pxr import Sdf
    if source.stat().st_size <= max_bytes:
        return source, []
    destination = directory / 'scene-layered.usda'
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


# 新采集保留源贴图字节，已上传的旧包沿用其冻结清单。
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


# 对场景和侧车文件生成不可变清单，并核验每个 A100 上传回执。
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
