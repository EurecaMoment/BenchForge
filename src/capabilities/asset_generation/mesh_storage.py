"""Read registered TRELLIS geometry from GLB and support legacy mesh records."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory


def mesh_path(directory):
    directory = Path(directory)
    legacy = directory / 'mesh.json'
    glb = directory / 'asset.glb'
    metadata = directory / 'asset.json'
    if glb.is_file() and metadata.is_file():
        if json.loads(metadata.read_text(encoding='utf-8')).get('mesh_storage', {}).get('format') == 'glb':
            return glb
    return legacy


def read_mesh(path, *, source_frame=None, vertices_only=False, include_topology_metadata=True):
    path = Path(path)
    if path.suffix == '.glb':
        from capabilities.asset_generation.mesh_export import export_mesh

        if source_frame is None:
            metadata = json.loads(path.with_name('asset.json').read_text(encoding='utf-8'))
            source_frame = metadata['mesh_storage']['source_frame']
        if vertices_only:
            import numpy as np
            import trimesh

            scene = trimesh.load(path, force='scene', process=False, skip_materials=True)
            vertices = []
            for node in scene.graph.nodes_geometry:
                transform, name = scene.graph[node]
                mesh = scene.geometry[name]
                if isinstance(mesh, trimesh.Trimesh) and len(mesh.faces):
                    vertices.append(trimesh.transform_points(mesh.vertices, transform))
            if not vertices:
                raise ValueError('GLB contains no triangle mesh')
            points = np.concatenate(vertices)
            if source_frame == 'y_up':
                points = points[:, [0, 2, 1]] * [1, -1, 1]
            elif source_frame != 'z_up':
                raise ValueError('Unsupported registered GLB frame')
            return {'vertices': points.round(7), 'coordinate_frame': 'z_up'}
        return export_mesh(path, path.with_name('mesh.json'), source_frame=source_frame,
                           write_json=False, write_textures=False,
                           include_topology_metadata=include_topology_metadata)
    if vertices_only and path.stat().st_size >= 64 * 1024 * 1024:
        from capabilities.scene_authoring.geometry.preview_io import read_vertices

        return read_vertices(path)
    return json.loads(path.read_text(encoding='utf-8'))

def compatibility_mesh(path, cache, source_frame):
    """Materialize an explicitly requested legacy mesh outside the sealed bundle."""
    from capabilities.asset_generation.mesh_export import export_mesh

    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / 'mesh.json'
    if not target.is_file():
        try:
            import orjson
        except ImportError:
            orjson = None
        with TemporaryDirectory(prefix='conversion-', dir=cache) as staging:
            output = Path(staging) / target.name
            export_mesh(path, output, source_frame=source_frame, array_writer=orjson,
                        write_textures=False)
            output.replace(target)
    return target
