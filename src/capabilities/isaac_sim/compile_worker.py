"""Compile a registered production scene without blocking the backend lease heartbeat."""
import hashlib
from contextlib import ExitStack
import json
import os
import sys
from tempfile import TemporaryDirectory
from pathlib import Path

# Each scene already runs in a separate process. Set native pool sizes
# before importing NumPy or OpenUSD, only for the command-line worker.
if __name__ == '__main__':
    os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
    os.environ.setdefault('PXR_WORK_THREAD_LIMIT', '4')

from capabilities.isaac_sim.asset_bundle import capture_layer, write_mesh_layer
from capabilities.isaac_sim.compile_layers import CompileLayers
from capabilities.isaac_sim.authoring import compile_scene
from storage.file_lock import file_lock
from storage.files import safe_path, write_json
from storage.immutable_files import link_or_copy


def compile_identity(attempt):
    compiler = Path(__file__).parent
    inputs = [attempt / 'capture.json']
    inputs.extend(compiler / filename for filename in ('compile_worker.py', 'authoring.py', 'asset_bundle.py',
                                                       'mesh_layer_worker.py', 'mesh_materials.py', 'compile_layers.py',
                                                       'usd_materials.py'))
    inputs.extend(compiler.parent / 'scene_authoring' / 'geometry' / filename
                  for filename in ('mesh.py', 'preview.py'))
    inputs.extend(compiler.parent / 'asset_generation' / filename
                  for filename in ('mesh_export.py', 'mesh_storage.py'))
    identity = {}
    for path in inputs:
        info = path.stat()
        identity[path.name] = [info.st_mtime_ns, info.st_size]
    return identity


def compiler_failure(attempt, error=None):
    receipt = attempt / 'compile-failure.json'
    identity = compile_identity(attempt)
    if error is not None:
        write_json(receipt, {'identity': identity, 'type': type(error).__name__, 'message': str(error)})
    elif receipt.is_file():
        value = json.loads(receipt.read_bytes())
        if value.get('identity') == identity:
            return value
    return None


def publish_compiled(attempt, compiled):
    import tempfile
    import numpy as np

    arrays = {}
    for entity in compiled['entities'].values():
        for part in entity.get('geometry_parts', []):
            if 'vertices' in part:
                key = f'points_{len(arrays)}'
                arrays[key] = part.pop('vertices')
                part['vertices_array'] = key
    if arrays:
        with tempfile.NamedTemporaryFile(dir=attempt, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                np.savez(stream, **arrays)
                stream.flush()
                os.fsync(stream.fileno())
                temporary.replace(attempt / 'compiled-vertices.npz')
            finally:
                temporary.unlink(missing_ok=True)
    write_json(attempt / 'compiled-inputs.json', compiled)


def load_compiled(path):
    import numpy as np

    compiled = json.loads(path.read_bytes())
    parts = [part for entity in compiled['entities'].values()
             for part in entity.get('geometry_parts', []) if 'vertices_array' in part]
    with ExitStack() as opened:
        files = {}
        for part in parts:
            filename = part.pop('vertices_file', 'compiled-vertices.npz')
            if filename not in files:
                source = safe_path(path.parent, filename, must_exist=True)
                files[filename] = opened.enter_context(np.load(source, allow_pickle=False))
            part['vertices'] = files[filename][part.pop('vertices_array')]
    return compiled


def _compile(directory, frozen, assets, layers=None):
    packed = {}
    compiled = compile_scene(frozen['program'], assets, frozen['settings'], packed_meshes=packed,
                             array_vertices=True, layers=layers)
    scene = compiled.pop('usd')
    if layers is None:
        capture_layer(directory, scene, packed)
    else:
        write_mesh_layer(scene, packed, directory / 'scene.usdc', sublayers=layers.sublayers)
    packed.clear()
    publish_compiled(directory, compiled)


def _cache_key(frozen, assets, attempt):
    program = dict(frozen['program'])
    settings = dict(frozen['settings'])
    # Sampling is execution metadata and is kept on the individual attempt.
    program['render_environment'] = {
        key: value for key, value in program.get('render_environment', {}).items()
        if key != 'samples_per_pixel'
    }
    settings.pop('samples_per_pixel', None)
    code = compile_identity(attempt)
    code.pop('capture.json')
    for name in ('scene_lights.py', 'scene_requirements.py'):
        path = Path(__file__).with_name(name)
        if path.exists():
            info = path.stat()
            code[name] = [info.st_mtime_ns, info.st_size]
    inputs = [program, settings, str(assets.resolve()), code,
              json.loads((attempt / 'mesh-versions.json').read_bytes())]
    return hashlib.blake2b(json.dumps(inputs, sort_keys=True).encode(), digest_size=20).hexdigest()


def _frozen_upload_files(attempt):
    for name in ('asset.json', 'asset-upload-progress.json'):
        receipt = attempt / name
        if receipt.is_file():
            return {'scene.usdc', *(row['relative_path'] for row in
                                    json.loads(receipt.read_bytes()).get('files', []))}
    if (attempt / 'scene-layered.usda').is_file():
        return {'scene.usdc', 'scene-layered.usda'}
    return set()


def _restore_cached(directory, attempt, frozen, frozen_files):
    capture = json.loads((directory / 'compiled-inputs.json').read_bytes())
    capture['samples_per_pixel'] = max(frozen['settings'].get('samples_per_pixel', 256),
        frozen['program'].get('render_environment', {}).get('samples_per_pixel', 256))
    for payload in directory.iterdir():
        target = attempt / payload.name
        if payload.name != 'compiled-inputs.json' and not (payload.name in frozen_files and target.is_file()):
            link_or_copy(payload, target)
    write_json(attempt / 'compiled-inputs.json', capture)


def main():
    attempt, assets = map(Path, sys.argv[1:])
    with file_lock(attempt / '.compile-worker.lock'):
        if (attempt / 'scene.usdc').is_file() and (attempt / 'compiled-inputs.json').is_file():
            return
        (attempt / 'compile-failure.json').unlink(missing_ok=True)
        try:
            frozen = json.loads((attempt / 'capture.json').read_bytes())
            cache = assets.parent / '.compiled-isaac'
            cache.mkdir(exist_ok=True)
            frozen_files = _frozen_upload_files(attempt)
            can_layer = not frozen_files or any(name.startswith('cameras-') for name in frozen_files)
            key = _cache_key(frozen, assets, attempt)
            if not can_layer:
                key += '-legacy'
            directory = cache / key
            with file_lock(cache / '.locks' / key):
                if not directory.is_dir():
                    with TemporaryDirectory(dir=cache) as temporary:
                        pending = Path(temporary) / 'bundle'
                        pending.mkdir()
                        code = compile_identity(attempt)
                        code.pop('capture.json')
                        versions = json.loads((attempt / 'mesh-versions.json').read_bytes())
                        layers = (CompileLayers(cache, pending, assets, versions, code, frozen['settings'])
                                  if can_layer and versions else None)
                        _compile(pending, frozen, assets, layers)
                        pending.replace(directory)
                _restore_cached(directory, attempt, frozen, frozen_files)
        except ValueError as error:
            compiler_failure(attempt, error)
            raise


if __name__ == '__main__':
    main()
