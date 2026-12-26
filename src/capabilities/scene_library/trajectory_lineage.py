"""Bind an owned native import to the exact private production export and its members."""
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZipFile

from capabilities.isaac_sim.recovery import published_export_directory
from storage.access_documents import DocumentConflict, read_document, write_document
from storage.files import safe_path


def _member_name(asset_id, relative_path):
    return 'upload-files/' + hashlib.sha256((asset_id + '\0' + relative_path).encode()).hexdigest() + '.json'


def remember_upload(resources, asset):
    """Keep the immutable handle's native receipt independently of the workspace projection."""
    asset_id, relative = asset.get('asset_id'), asset.get('relative_path')
    checksum = asset.get('sha256') or ''
    if not asset_id or not relative or not re.fullmatch('[a-f0-9]{64}', checksum) or 'size_bytes' not in asset:
        return
    data = dict(asset_id=asset_id, relative_path=relative, size=int(asset['size_bytes']), sha256=checksum)
    args = resources.engine, resources.access.scope, resources.namespace, _member_name(asset_id, relative)
    try:
        write_document(*args, data, expected_revision=0)
    except DocumentConflict:
        if read_document(*args)['document'] != data:
            raise ValueError('Immutable native asset member has conflicting upload receipts')


def _matches(stream, size, asset_id, name, resources, assets):
    row = read_document(resources.engine, resources.access.scope, resources.namespace, _member_name(asset_id, name))
    if row:
        doc = row['document']
        return (doc['asset_id'] == asset_id and doc['relative_path'] == name and doc['size'] == size
                and doc['sha256'] == hashlib.file_digest(stream, 'sha256').hexdigest())
    if assets is None:
        raise ValueError('Historical import lacks a private upload receipt. Configure the native asset store for this endpoint.')
    file = safe_path(assets, asset_id + '/' + name, must_exist=True)
    if file.stat().st_size != size:
        return False
    with file.open('rb') as actual:
        while chunk := stream.read(1024 * 1024):
            if actual.read(len(chunk)) != chunk:
                return False
        return not actual.read(1)


def verify_import(client, resources, attempt, identity, arguments, render_backends, asset_roots, *, verified_import=False):
    source = arguments.get('source', {})
    if (set(arguments) - {'source', 'path'} or not arguments.get('path', '').startswith('/World/')
            or not isinstance(source, dict) or set(source) != {'asset_id', 'relative_path'}):
        raise ValueError('Episode import must create a fresh world from one native asset')
    asset_id, entry = source['asset_id'], source['relative_path']
    resources.require('asset', asset_id)
    export = published_export_directory(attempt)
    req, receipt, files = (json.loads(safe_path(export, name, must_exist=True).read_bytes())
                           for name in ('request.json', 'receipt.json', 'artifacts/files.json'))
    session = identity['session_id']
    if (req['endpoint'] != client.endpoint or req['request_id'] != receipt['request_id']
            or req['payload']['extension'] != {'operation': 'scene.export', 'arguments': {'format': 'usdz', 'session_id': session}}
            or receipt['state'] != 'SUCCEEDED' or receipt['operation'] != 'extension.scene.export'
            or receipt['result']['session_id'] != session or files['job_id'] != receipt['job_id']):
        raise ValueError('Source package is not the successful export of the accepted native session')
    package = next((row for row in files['files'] if row['name'] == 'scene.usdz'
                    and receipt['result']['package'] == 'artifact://' + row['artifact_id']), None)
    if not package:
        raise ValueError('Source export has no certified USDZ')
    path = safe_path(export, 'artifacts/' + package['artifact_id'] + '/scene.usdz', must_exist=True)
    if path.stat().st_size != package['size_bytes']:
        raise ValueError('Source export changed size')
    # A successfully acknowledged native import and its private immutable upload
    # receipt already establish existence of the exact packaged entry. Older
    # uploads and unpacked bundles still require the full native inventory.
    packaged_receipt = (verified_import and entry.lower().endswith('.usdz')
                        and read_document(resources.engine, resources.access.scope, resources.namespace,
                                          _member_name(asset_id, entry)))
    native = None
    if not packaged_receipt:
        native = next((row for row in client.call('ListAssets').assets if row.asset_id == asset_id), None)
        if native is None or entry not in native.files:
            raise ValueError('Imported entry is absent from its immutable native asset')
    root = asset_roots.get(client.endpoint)
    if root and (not Path(root).is_absolute() or Path(root).resolve().is_relative_to(Path(resources.access.root_path).resolve())):
        raise PermissionError('Historical assets require an operator-owned simulator store')
    omitted = []
    if entry.lower().endswith('.usdz'):
        with path.open('rb') as stream:
            matched = _matches(stream, package['size_bytes'], asset_id, entry, resources, Path(root) if root else None)
        if not matched:
            raise ValueError('Imported package differs from the accepted export')
    else:
        with ZipFile(path) as archive:
            members = [info for info in archive.infolist() if not info.is_dir()]
            names = {info.filename for info in members}
            uploaded = set(native.files)
            if not members or entry != members[0].filename or len(names) != len(members) or uploaded - names:
                raise ValueError('Imported root or asset members differ from the accepted USDZ')
            omitted = sorted(names - uploaded)
            # Mitsuba's native_surface maps these two subidentifiers from authored USD
            # inputs and image textures. It does not execute their MDL source bodies.
            if omitted and (render_backends != {'cuda_ad_rgb'} or any(
                    Path(name).name not in {'OmniPBR.mdl', 'MI_Props.mdl'} for name in omitted)):
                raise ValueError('Imported scene is missing a render dependency from the accepted USDZ')
            for info in members:
                if info.filename in uploaded:
                    with archive.open(info) as stream:
                        if not _matches(stream, info.file_size, asset_id, info.filename, resources, Path(root) if root else None):
                            raise ValueError('Imported member differs from the accepted USDZ: ' + info.filename)
    return {'export_job_id': receipt['job_id'], 'source_session_id': session, 'asset_id': asset_id,
            'entry': entry, 'export_artifact_id': package['artifact_id'], 'export_sha256': package['sha256'],
            'omitted_renderer_mapped_mdl': omitted}
