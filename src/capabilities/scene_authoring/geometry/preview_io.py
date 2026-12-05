"""Load dense legacy geometry outside the HTTP process, preserving all source vertices."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np


def read_vertices(mesh_path):
    stat = mesh_path.stat()
    cache = mesh_path.parents[2] / '.geometry-preview'
    cache.mkdir(exist_ok=True, mode=0o700)
    key = f'{stat.st_dev}-{stat.st_ino}-{stat.st_size}-{stat.st_ctime_ns}.npz'
    cached = cache / key
    if cached.is_file():
        with np.load(cached, allow_pickle=False) as arrays:
            return {**json.loads(arrays['metadata'].item()), 'vertices': arrays['vertices']}
    with tempfile.TemporaryDirectory(dir=cache) as temporary:
        projection = Path(temporary) / 'geometry.npz'
        subprocess.run([sys.executable, '-m', 'capabilities.scene_authoring.geometry.preview_io',
                        str(mesh_path), str(projection)], check=True)
        os.replace(projection, cached)
        with np.load(cached, allow_pickle=False) as arrays:
            return {**json.loads(arrays['metadata'].item()), 'vertices': arrays['vertices']}


if __name__ == '__main__':
    mesh = json.loads(Path(sys.argv[1]).read_bytes())
    metadata = {key: mesh[key] for key in ('coordinate_frame', 'camera_coordinates', 'source_camera') if key in mesh}
    np.savez(sys.argv[2], vertices=np.asarray(mesh['vertices'], dtype=np.float64), metadata=json.dumps(metadata))
