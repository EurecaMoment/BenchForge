"""Static mesh formats accepted by the portable asset importer."""

from pathlib import Path


MESH_SUFFIXES = frozenset({'.glb', '.gltf', '.obj', '.ply', '.stl'})


# Reject unsupported mesh containers and input formats before queuing or starting conversion.
def validate_mesh_input(source):
    """Reject unsupported containers before scheduling or spawning conversion."""
    suffix = Path(source).suffix.lower()
    if suffix not in MESH_SUFFIXES:
        raise ValueError(
            'mesh_import accepts GLB, glTF, OBJ, PLY and STL static meshes. '
            'Upload a USD root layer through benchforge_isaac_sim for native import. Convert non-USD robots with their joints first. Use this USD layer '
            'and a SceneProgram native_asset handle; mesh conversion does not preserve articulation.')
