"""Trusted scene authoring resources for the isolated Python runtime."""
from pathlib import Path
import sys

from capabilities.scene_authoring.catalog.environments import ENVIRONMENTS
from service_access.sandbox import python_command as sandbox_command


def python_command(workspace, script, *, environment_sources=None, **kwargs):
    mounts, environment = [], {}
    executable = Path(sys.executable).absolute()

    def mount(source, destination):
        source = Path(source)
        if source.exists():
            mounts.append((source.resolve(), destination))

    if environment_sources and set(environment_sources) - ENVIRONMENTS.keys():
        raise ValueError('Environment sources must use registered scene environment IDs')
    # Expose one audited authoring API; service modules and credentials stay unmounted.
    scene_builder = Path(__file__).resolve().parent / "task_scene_builder.py"
    mount(scene_builder, "/run/benchforge_scene_builder.py")
    scene_render = scene_builder.with_name("task_scene_render.py")
    mount(scene_render, "/run/benchforge_scene_render.py")
    coverage = scene_builder.with_name("task_scene_coverage.py")
    mount(coverage, "/run/benchforge_scene_coverage.py")
    mount(scene_builder.parent / "validation/vectors.py", "/run/benchforge_vectors.py")
    mesh_geometry = scene_builder.with_name("geometry") / "mesh.py"
    mount(mesh_geometry, "/run/benchforge_mesh_geometry.py")
    surfaces = Path(__file__).resolve().parents[1] / "asset_generation/procedural_surfaces.py"
    mount(surfaces, "/run/benchforge_procedural_surfaces.py")
    camera_exposure = scene_builder.parent / "cameras/exposure.py"
    mount(camera_exposure, "/run/benchforge_camera_exposure.py")
    modules = [target for _, target in mounts]
    mount(scene_builder.with_name("task_entry.py"), "/run/benchforge-entry.py")
    checkout = scene_builder.parents[3]
    runtime_config = checkout / ".benchforge/runtime.json"
    threejs_runtime = checkout / ".benchforge/runtime/threejs"
    import json
    node = None
    if runtime_config.is_file():
        configured = json.loads(runtime_config.read_text(encoding="utf8")).get("node")
        node = Path(configured) if isinstance(configured, str) else None
    threejs_available = (node is not None and node.is_file() and
                         all((threejs_runtime / part).is_dir() for part in ("node_modules", "edge", "sysroot")))
    environment["BENCHFORGE_THREEJS_AVAILABLE"] = "1" if threejs_available else "0"
    if threejs_available:
        mount(node, "/run/benchforge-node")
        mount(checkout / "src/capabilities/threejs", "/run/benchforge-threejs")
        for part in ("node_modules", "edge", "sysroot"):
            mount(threejs_runtime / part, "/run/benchforge-threejs-runtime/" + part)
        environment.update(BENCHFORGE_THREEJS_RUNTIME="/run/benchforge-threejs-runtime",
                           BENCHFORGE_THREEJS_PYTHON=str(executable))
    if environment_sources:
        for identity in ENVIRONMENTS.keys() & environment_sources.keys():
            source = Path(environment_sources[identity])
            if source.is_file() and source.suffix.lower() in {".hdr", ".exr"}:
                mount(source, "/run/benchforge-environments/" + identity + source.suffix.lower())
    return sandbox_command(workspace, script, resource_mounts=mounts,
                           bootstrap=("/run/benchforge-entry.py", *modules),
                           resource_environment=environment,
                           resource_tmpfs=('/dev/shm',) if threejs_available else (), **kwargs)
