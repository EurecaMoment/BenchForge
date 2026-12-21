"""Upload a certified production export using the live service's file limit."""

import hashlib
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from capabilities.isaac_sim.grpc.unified_transport import document
from capabilities.isaac_sim.upload_access import _relative
from capabilities.scene_library.trajectory_lineage import remember_upload


def upload_scene_package(client, resources, package, digest):
    """Use streamed constituent files for a certified export beyond the per-file cap."""
    capabilities = document(client.call('GetCapabilities'))
    upload = next((row for row in capabilities.get('capabilities', [])
                   if row.get('name') == 'asset_upload'), {})
    limit = upload.get('details', {}).get('max_upload_bytes')
    if type(limit) not in (float, int) or package.stat().st_size <= limit:
        return client.upload(package, relative_path='scene.usdz', sha256=digest)
    with package.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('Certified native export changed since download')
    with ZipFile(package) as archive, TemporaryDirectory(prefix='benchforge-native-export-') as directory:
        members = [row for row in archive.infolist() if not row.is_dir()]
        names = set()
        for row in members:
            _relative(row.filename)
            if row.filename in names or stat.S_ISLNK(row.external_attr >> 16) or row.flag_bits & 1:
                raise ValueError('Certified USDZ contains an invalid member')
            if row.file_size > limit:
                raise ValueError('Native export member exceeds the service file limit: ' + row.filename)
            names.add(row.filename)
        if not members or Path(members[0].filename).suffix.lower() not in {'.usd', '.usda', '.usdc'}:
            raise ValueError('Certified USDZ has no importable root layer')
        asset_id, entry = '', None
        target = Path(directory) / 'payload'
        for row in members:
            with archive.open(row) as source, target.open('wb') as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            if target.stat().st_size != row.file_size:
                raise ValueError('Certified USDZ member size changed during staging')
            receipt = client.upload(target, asset_id=asset_id, relative_path=row.filename)
            asset_id = receipt['asset_id']
            resources.remember('asset', asset_id, origin='upload')
            remember_upload(resources, receipt)
            if entry is None:
                entry = receipt
        return entry
