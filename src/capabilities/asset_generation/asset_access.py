"""Read registered assets without constructing generation clients or directories."""
from pathlib import Path
import re


def registered_asset_path(artifact_root, asset_id, filename='asset.json', *, access=None, engine=None,
                          asset_version_id=None):
    """Resolve registered asset files using explicit access identities; queries do not create directories or start generation services."""
    if not isinstance(asset_id, str) or not re.fullmatch(r'asset_[a-f0-9]{16}', asset_id):
        raise ValueError('invalid registered asset ID')
    if access is not None:
        from capabilities.asset_generation.shared_library import asset_file
        options = {'asset_version_id': asset_version_id} if asset_version_id is not None else {}
        return asset_file(Path(artifact_root).resolve(), access, asset_id, filename, engine=engine, **options)
    if asset_version_id is not None:
        raise PermissionError('An explicit asset version requires its verified access scope')
    root = Path(artifact_root).resolve() / 'generated_assets' / asset_id
    path = (root / filename).resolve()
    if filename == 'mesh.json' and not path.is_file():
        import json
        from capabilities.asset_generation.mesh_storage import compatibility_mesh

        metadata = root / 'asset.json'
        if metadata.is_file() and not metadata.is_symlink():
            storage = json.loads(metadata.read_text(encoding='utf-8')).get('mesh_storage', {})
            if storage.get('format') == 'glb':
                source = registered_asset_path(artifact_root, asset_id, 'asset.glb')
                return compatibility_mesh(source, root, storage['source_frame'])
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('registered asset file is unavailable')
    return path


def registered_asset_record(artifact_root, asset_id, *, access=None, engine=None, asset_version_id=None):
    """Read trusted registration provenance through the same version as its geometry."""
    if access is None:
        import json
        return json.loads(registered_asset_path(artifact_root, asset_id).read_text(encoding='utf-8'))
    from capabilities.asset_generation.shared_library import registration_record
    return registration_record(Path(artifact_root).resolve(), access, asset_id, engine=engine,
                               asset_version_id=asset_version_id)
