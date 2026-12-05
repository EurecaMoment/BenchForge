"""Compile a registered production scene without blocking the backend lease heartbeat."""
import json
import sys
from pathlib import Path

from capabilities.isaac_sim.asset_bundle import capture_layer, split_large_layer
from capabilities.isaac_sim.authoring import compile_scene
from capabilities.isaac_sim.upload_access import MAX_UPLOAD_BYTES
from storage.files import write_json


def publish_compiled(attempt, compiled):
    import os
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
    if parts:
        with np.load(path.with_name('compiled-vertices.npz'), allow_pickle=False) as arrays:
            for part in parts:
                part['vertices'] = arrays[part.pop('vertices_array')]
    return compiled


def main():
    attempt, assets = map(Path, sys.argv[1:])
    frozen = json.loads((attempt / 'capture.json').read_bytes())
    packed = {}
    compiled = compile_scene(frozen['program'], assets, frozen['settings'], packed_meshes=packed, array_vertices=True)
    source = capture_layer(attempt, compiled.pop('usd'), packed)
    packed.clear()
    split_large_layer(source, MAX_UPLOAD_BYTES)
    publish_compiled(attempt, compiled)


if __name__ == '__main__':
    main()
