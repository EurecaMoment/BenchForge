"""Immutable typed USD layers shared by persistent SceneProgram compiles."""
from hashlib import blake2b
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from capabilities.isaac_sim.asset_bundle import scene_layer_dependencies, write_mesh_layer
from capabilities.isaac_sim.authoring import local_mesh, mesh_geometry_parts, mesh_partition
from capabilities.scene_authoring.geometry.preview import mesh_fit_preview
from capabilities.scene_authoring.validation.incremental import file_version
from storage.file_lock import file_lock
from storage.files import write_json
from storage.immutable_files import link_or_copy


LAYER_FORMAT = 'benchforge.isaac-layered-usd/v1'


def _key(value):
    return blake2b(json.dumps(value, sort_keys=True).encode(), digest_size=20).hexdigest()


class CompileLayers:
    def __init__(self, cache, destination, assets, versions, code, settings):
        self.cache = cache
        self.destination = destination
        self.assets = str(assets.resolve())
        self.versions = versions
        self.code = code
        self.pbr_channels = bool(settings.get('mesh_pbr_channels'))
        self.sublayers = []
        self.meshes = {}

    def _stage(self, directory, filename):
        source = directory / filename
        for row in scene_layer_dependencies(source):
            link_or_copy(row['path'], self.destination / row['relative_path'])
        link_or_copy(source, self.destination / filename)
        self.sublayers.append(filename)

    def scope(self, name, scope):
        text = '#usda 1.0\ndef Xform "World" {\n' + scope + '}\n'
        stem = name.lower() + '-' + _key([LAYER_FORMAT, text])
        directory = self.cache / stem
        filename = stem + '.usdc'
        with file_lock(self.cache / '.locks' / stem):
            if not directory.is_dir():
                with TemporaryDirectory(dir=self.cache) as temporary:
                    stage = Path(temporary) / 'layer'
                    stage.mkdir()
                    write_mesh_layer(text, {}, stage / filename)
                    stage.replace(directory)
            self._stage(directory, filename)

    def mesh(self, obj, name, surface, prepare):
        asset = surface or obj['asset_id']
        version = self.versions.get(asset)
        if not version:
            raise ValueError(f'No frozen registered mesh version for {asset}')
        inputs = [LAYER_FORMAT, self.assets, asset, version, self.code, self.pbr_channels,
                  obj['id'], name, bool(surface), mesh_partition(obj)]
        if not surface:
            inputs.extend([obj['size'], obj.get('mesh_transform')])
        stem = 'mesh-' + _key(inputs)
        if stem not in self.meshes:
            directory = self.cache / stem
            filename = stem + '.usdc'
            with file_lock(self.cache / '.locks' / stem):
                if directory.is_dir():
                    record = json.loads((directory / 'geometry.json').read_bytes())
                    if any(file_version(row['source_path']) != row['source_version']
                           for row in record['dependencies']):
                        raise ValueError(f'Registered texture inputs changed for {asset}; register a new mesh revision')
                else:
                    with TemporaryDirectory(dir=self.cache) as temporary:
                        stage = Path(temporary) / 'layer'
                        stage.mkdir()
                        record = self._build_mesh(stage, filename, obj, name, surface, prepare)
                        stage.replace(directory)
                self._stage(directory, filename)
                if record['vertices_file']:
                    vertices_file = record['vertices_file']
                    link_or_copy(directory / vertices_file, self.destination / vertices_file)
                for row in record['dependencies']:
                    row.pop('source_version')
                self.meshes[stem] = record
        return self.meshes[stem]

    @staticmethod
    def _build_mesh(stage, filename, obj, name, surface, prepare):
        import numpy as np

        mesh, dependencies = prepare(surface or obj['asset_id'])
        vertices, transform = local_mesh(mesh, obj, surface=surface)
        # Source colors, UVs and normals are independent of the SceneProgram's
        # fallback shader. Meshes without source colors use the fallback in the shader only.
        fallback = {'base_color': [1, 1, 1], 'roughness': .85, 'metallic': 0}
        packed, parts, specs, points = {}, [], [], {}
        for geometry in mesh_geometry_parts(mesh, vertices, transform, name, obj, fallback, packed):
            part_name = geometry['name']
            specs.append(f'over "{part_name}" {{\n' + '\n'.join(geometry.pop('attrs')) + '\n}')
            part_vertices = geometry.pop('vertices')
            if geometry['collision'] and not surface:
                points[part_name] = part_vertices
            parts.append(geometry)
        text = ('#usda 1.0\nover "World" {\nover "Objects" {\nover "' + obj['id'] + '" {\n'
                + '\n'.join(specs) + '\n}\n}\n}\n')
        write_mesh_layer(text, packed, stage / filename)
        vertices_file = Path(filename).with_suffix('.npz').name if points else None
        if vertices_file:
            np.savez(stage / vertices_file, **points)
        record = {'parts': parts, 'vertices_file': vertices_file, 'transform': transform,
                  'vertex_count': len(vertices), 'fit': None if surface else
                  mesh_fit_preview(mesh, obj['size'], obj.get('mesh_transform')),
                  'dependencies': [{**row, 'source_version': file_version(row['source_path'])}
                                   for row in dependencies]}
        write_json(stage / 'geometry.json', record)
        return record
