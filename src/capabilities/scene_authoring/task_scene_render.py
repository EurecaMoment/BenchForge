"""Render a replayable first-build source and the same GLBs used for mesh import."""
import json
import math
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import time

import numpy as np
import trimesh
from PIL import Image

if Path(__file__).parent == Path("/run"):
    from benchforge_camera_exposure import linear_exposure_scale
    from benchforge_scene_coverage import inspect_coverage
    from benchforge_scene_builder import curved_profile_segments, projected_curve_radius
else:
    from capabilities.scene_authoring.cameras.exposure import linear_exposure_scale
    from capabilities.scene_authoring.task_scene_coverage import inspect_coverage
    from capabilities.scene_authoring.task_scene_builder import curved_profile_segments, projected_curve_radius



def read_json(path):
    return json.loads(path.read_text(encoding="utf8"))


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf8")


def rotation(angles):
    return trimesh.transformations.euler_matrix(*np.radians(angles), axes="sxyz")[:3, :3]


def unit(vector):
    vector = np.asarray(vector, dtype=float)
    length = np.linalg.norm(vector)
    if not np.isfinite(length) or length < 1e-8:
        raise ValueError("camera and light direction vectors must be finite, nonzero and independent")
    return vector / length


def camera_model(camera, width, height):
    eye = np.array(camera["position"], dtype=float)
    forward = unit(np.array(camera["target"]) - eye)
    right = unit(np.cross(forward, camera.get("up", [0, 0, 1])))
    down = np.cross(forward, right)
    world_to_camera = np.eye(4)
    world_to_camera[:3, :3] = np.vstack((right, down, forward))
    world_to_camera[:3, 3] = -world_to_camera[:3, :3] @ eye
    aperture = float(camera.get("horizontal_aperture_mm", 36))
    focal = float(camera.get("focal_length_mm", 24))
    if min(aperture, focal) <= 0:
        raise ValueError("camera aperture and focal length must be positive")
    fx = width * focal / aperture
    return {"camera": camera, "camera_id": camera["id"], "width": width, "height": height,
            "position": eye.tolist(), "target": camera["target"], "up": camera.get("up", [0, 0, 1]),
            "horizontal_aperture_mm": aperture, "focal_length_mm": focal,
            "horizontal_fov_deg": math.degrees(2 * math.atan(aperture / (2 * focal))),
            "intrinsics": [[fx, 0, width / 2], [0, fx, height / 2], [0, 0, 1]],
            "world_to_camera": world_to_camera.tolist(),
            "pixel_centers": "(column + 0.5, row + 0.5), top-left origin, right/down/forward camera axes"}


def container_parts(size):
    x, y, z = size
    t = min(.008, min(size) / 8)
    dims_offsets = [([x, y, t], [0, 0, -(z-t)/2]),
                    ([t, y, z-t], [-(x-t)/2, 0, t/2]), ([t, y, z-t], [(x-t)/2, 0, t/2]),
                    ([x-2*t, t, z-t], [0, -(y-t)/2, t/2]), ([x-2*t, t, z-t], [0, (y-t)/2, t/2])]
    return [{"shape": "box", "size": dims, "offset": off} for dims, off in dims_offsets]


def primitive(part, segments=48):
    shape = part["shape"]
    if shape == "box":
        source = trimesh.creation.box(extents=[1, 1, 1])
        points = source.vertices[source.faces].reshape(-1, 3)
        normals = np.repeat(source.face_normals, 3, axis=0)
        faces = np.arange(len(points)).reshape(-1, 3)
        uv = np.empty((len(points), 2))
        for axis in range(3):
            mask = np.abs(normals[:, axis]) > .5
            uv[mask] = points[mask][:, [(axis+1) % 3, (axis+2) % 3]] + .5
    elif shape in {"sphere", "cylinder"}:
        source = (trimesh.creation.icosphere(subdivisions=min(5, max(2, math.ceil(math.log2(segments / 8)))), radius=.5) if shape == "sphere"
                  else trimesh.creation.cylinder(radius=.5, height=1, sections=segments))
        points = source.vertices[source.faces].reshape(-1, 3)
        faces = np.arange(len(points)).reshape(-1, 3)
        angle = np.arctan2(points[:, 1], points[:, 0]) / (2*np.pi) + .5
        us = angle.reshape(-1, 3)
        seam = us.max(axis=1) - us.min(axis=1) > .5
        us[seam] += us[seam] < .5
        if shape == "sphere":
            normals = points * 2
            uv = np.column_stack((angle, .5 + np.arcsin(normals[:, 2].clip(-1, 1)) / np.pi))
        else:
            normals = points * [2, 2, 0]
            caps = np.repeat(np.abs(source.face_normals[:, 2]) > .5, 3)
            normals[caps] = np.repeat(source.face_normals, 3, axis=0)[caps]
            uv = np.column_stack((angle, points[:, 2]+.5))
            uv[caps] = points[caps, :2] + .5
    else:
        raise ValueError(f"object kind {shape} needs explicit PBR mesh geometry")
    size = np.array(part["size"], dtype=float)
    rot = rotation(part.get("rotation_deg_xyz", [0, 0, 0]))
    normals = (normals / size) @ rot.T
    normals /= np.linalg.norm(normals, axis=1, keepdims=True)
    return {"vertices": (points * size) @ rot.T + part.get("offset", [0, 0, 0]),
            "triangles": faces, "uvs": uv, "normals": normals}


def image_file(path, mode):
    with Image.open(path) as image:
        return image.convert(mode)


def make_material(named, textures, obj, part):
    mid = part.get("material_id", obj.get("material_id"))
    row = named.get(mid, {})
    appearance = {**obj.get("appearance", {}), **part.get("appearance", {})}
    color = row.get("base_color", part.get("color", obj.get("color", [.7]*3)))
    roughness = appearance.get("roughness", row.get("roughness", .7))
    metallic = appearance.get("metallic", row.get("metallic", 0))
    maps = textures.get(mid, {})
    albedo = image_file(maps["base_color"], "RGB") if "base_color" in maps else None
    normal = image_file(maps["normal"], "RGB") if "normal" in maps else None
    mr = image_file(maps["orm"], "RGB") if "orm" in maps else None
    if "metallic" in maps or "roughness" in maps:
        channels = {key: image_file(maps[key], "L") for key in ("roughness", "metallic") if key in maps}
        size = next(iter(channels.values())).size
        if any(im.size != size for im in channels.values()):
            raise ValueError("roughness and metallic maps must have equal resolution")
        if mr is not None and mr.size != size:
            raise ValueError("ORM and scalar maps must have equal resolution")
        white = Image.new("L", size, color=255)
        ao, rough, metal = mr.split() if mr is not None else (white, white, white)
        mr = Image.merge("RGB", (ao, channels.get("roughness", rough), channels.get("metallic", metal)))
    return trimesh.visual.material.PBRMaterial(name=row.get("name") or mid or "appearance", doubleSided=True,
        baseColorFactor=np.rint(np.array([*(color if albedo is None else [1,1,1]), 1])*255).astype(np.uint8),
        roughnessFactor=1 if "roughness" in maps or "orm" in maps else roughness,
        metallicFactor=1 if "metallic" in maps or "orm" in maps else metallic,
        baseColorTexture=albedo, normalTexture=normal, metallicRoughnessTexture=mr,
        occlusionTexture=mr if "orm" in maps else None)


def _mesh_cache_signature(obj, parts, segments, named, textures, authored_glb, registered_asset):
    """Describe every input that can change one object's published mesh."""
    materials = {}
    texture_versions = {}
    for material_id in {part.get("material_id", obj.get("material_id")) for part in parts}:
        if not material_id:
            continue
        materials[material_id] = named.get(material_id, {})
        for channel, source in textures.get(material_id, {}).items():
            path = Path(source)
            stat = path.stat()
            texture_versions[f"{material_id}:{channel}"] = [
                str(path.resolve()), stat.st_size, stat.st_mtime_ns, stat.st_ino
            ]
    source_version = None
    if authored_glb:
        path = Path(authored_glb)
        stat = path.stat()
        source_version = [str(path.resolve()), stat.st_size, stat.st_mtime_ns, stat.st_ino]
    if Path(__file__).parent == Path("/run"):
        source_paths = [
            Path(__file__), Path("/run/benchforge_scene_builder.py"),
            Path("/run/benchforge_mesh_geometry.py"), Path("/run/benchforge_procedural_surfaces.py"),
        ]
    else:
        source_paths = [
            Path(__file__), Path(__file__).with_name("task_scene_builder.py"),
            Path(__file__).parent / "geometry/mesh.py",
            Path(__file__).parents[1] / "asset_generation/procedural_surfaces.py",
        ]
    builder_versions = {}
    for path in source_paths:
        stat = path.stat()
        builder_versions[path.name] = [stat.st_size, stat.st_mtime_ns, stat.st_ino]
    return {
        "schema": "benchforge.object-mesh-cache/v1",
        "object": obj,
        "parts": parts,
        "segments": segments,
        "materials": materials,
        "textures": texture_versions,
        "source_glb": source_version,
        "registered_asset": registered_asset,
        "builder_sources": builder_versions,
    }


@contextmanager
def _mesh_cache_lock(folder, workspace):
    import fcntl

    workspace = workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    lock_path = workspace / ".benchforge_mesh_cache.lock"
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not folder.resolve().is_relative_to(workspace):
                raise OSError("mesh cache escaped its scene workspace")
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _read_mesh_cache(folder, signature, workspace):
    try:
        with _mesh_cache_lock(folder, workspace):
            stored_signature = json.loads((folder / "signature.json").read_text(encoding="utf8"))
            metadata = json.loads((folder / "mesh.json").read_text(encoding="utf8"))
            mesh = folder / "asset.glb"
            if stored_signature == signature and mesh.is_file() and mesh.stat().st_size:
                return mesh, metadata
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_mesh_cache(folder, signature, mesh, metadata, workspace):
    try:
        with _mesh_cache_lock(folder, workspace):
            suffix = f".{os.getpid()}.{time.time_ns()}.part"
            staged_mesh = folder / ("asset.glb" + suffix)
            staged_signature = folder / ("signature.json" + suffix)
            staged_metadata = folder / ("mesh.json" + suffix)
            shutil.copyfile(mesh, staged_mesh)
            staged_metadata.write_text(json.dumps(metadata, sort_keys=True, ensure_ascii=False), encoding="utf8")
            staged_signature.write_text(json.dumps(signature, sort_keys=True, ensure_ascii=False), encoding="utf8")
            staged_mesh.replace(folder / "asset.glb")
            staged_metadata.replace(folder / "mesh.json")
            staged_signature.replace(folder / "signature.json")
    except OSError:
        return


def export_source(builder, output, program, camera, width, height, samples, seed):
    named = {m["id"]: m for m in program.get("materials", [])}
    (output / "meshes").mkdir(exist_ok=True)
    objects, imports = [], []
    heights = {}
    mesh_cache_root = output.parent / ".benchforge_mesh_cache"
    mesh_cache_workspace = output.parent
    mesh_cache_hits, mesh_cache_rebuilt = [], []
    # Bound the projected silhouette with all authored cameras and path keys.
    cameras = list(program["cameras"])
    by_camera = {row["id"]: row for row in cameras}
    for action in program.get("interactions", program.get("affordances", [])):
        camera_spec = by_camera.get(action.get("camera_id"))
        if camera_spec:
            for key in action.get("recording", {}).get("camera_path", []):
                cameras.append({**camera_spec, **key})
    for obj in program["objects"]:
        oid = obj["id"]
        parts = obj.get("parts") or (container_parts(obj["size"]) if obj["kind"] == "container" else
                                      [{"shape": obj["kind"], "size": obj["size"]}])
        bound = builder._first_build_meshes.get(oid)
        authored_glb, registered_asset = builder._first_build_glbs.get(oid, (None, None))
        curved = any(part["shape"] in {"sphere", "cylinder"} for part in parts)
        radius_pixels = (projected_curve_radius(obj, cameras, max(width, 2048))
                         if curved and not bound and not authored_glb else 0)
        segments = curved_profile_segments(radius_pixels)
        file = Path("meshes", oid + ".glb")
        signature = None
        cache_folder = mesh_cache_root / oid
        if not bound:
            signature = _mesh_cache_signature(
                obj, parts, segments, named, builder._first_build_textures, authored_glb, registered_asset
            )
            cached = _read_mesh_cache(cache_folder, signature, mesh_cache_workspace)
            if cached:
                cached_mesh, metadata = cached
                shutil.copyfile(cached_mesh, output / file)
                actual = np.asarray(metadata["actual_size_m"], dtype=float)
                norm = np.asarray(metadata["asset_transform"], dtype=float)
                needs_import = bool(metadata["needs_import"])
                if needs_import:
                    imports.append({"object_id": oid, "mesh": file.as_posix(),
                        "authored_surface": bool(metadata["authored_surface"]), **(
                            {"asset_id": registered_asset} if registered_asset else
                            {"request": {"source_mesh": str((output / file).resolve()),
                                "label": obj["label"], "source_frame": "y_up", "source_up_axis": "Y",
                                "size_hint_m": obj["size"]}})})
                heights[oid] = float(actual[2])
                objects.append({"object_id": oid, "mesh": file.as_posix(), "source_frame": "y_up",
                    "asset_transform": norm.tolist(), "actual_size_m": actual.tolist(),
                    "yaw_deg": obj.get("yaw_deg", 0)})
                mesh_cache_hits.append(oid)
                continue
        surfaces = []
        if not authored_glb:
            surfaces = ([({"material_id": mid} if mid else {}, data) for mid, data in bound] if bound else
                        [(part, primitive(part, segments)) for part in parts])
        scene = trimesh.Scene()
        for i, (part, data) in enumerate(surfaces):
            material = make_material(named, builder._first_build_textures, obj, part)
            uv = data.get("uvs")
            if uv is None and any(t is not None for t in (material.baseColorTexture, material.metallicRoughnessTexture, material.normalTexture)):
                raise ValueError(f"textured surface {oid}/{i} needs authored UVs")
            v = np.array(data["vertices"])
            n = data.get("normals")
            if n is None:
                # GLB readers disagree on generated normals. Split corners to encode flat shading.
                v = v[data["triangles"]].reshape(-1, 3)
                f = np.arange(len(v)).reshape(-1, 3)
                normal = np.cross(v[f[:,1]]-v[f[:,0]], v[f[:,2]]-v[f[:,0]])
                lens = np.linalg.norm(normal, axis=1, keepdims=True)
                if np.any(lens < 1e-12):
                    raise ValueError(f"degenerate face in {oid}/{i}")
                n = np.repeat(normal / lens, 3, axis=0)
                if uv is not None:
                    uv = uv[data["triangles"]].reshape(-1, 2)
            else:
                f = data["triangles"]
            # GLB uses Y up. Restore [x,-z,y] when reading the asset into the scene.
            mesh = trimesh.Trimesh(vertices=v[:, [0,2,1]] * [1,1,-1], faces=f,
                vertex_normals=np.array(n)[:, [0,2,1]] * [1,1,-1], process=False,
                visual=trimesh.visual.TextureVisuals(uv=uv, material=material))
            scene.add_geometry(mesh, node_name=f"surface_{i}", geom_name=f"surface_{i}")
        if authored_glb:
            if authored_glb != (output / file).resolve():
                shutil.copyfile(authored_glb, output / file)
            scene = trimesh.load(output / file, force="scene", process=False)
        else:
            (output / file).write_bytes(scene.export(file_type="glb", include_normals=True))
        if Path(__file__).parent == Path('/run'):
            from benchforge_procedural_surfaces import refine_imported_wood
        else:
            from capabilities.asset_generation.procedural_surfaces import refine_imported_wood
        # Replay and registration consume this same GLB after local material repair.
        refinement = None if authored_glb else refine_imported_wood(
            output/file, output/file, size_hint=obj['size'], source_frame='y_up',
            mesh_transform=obj.get('mesh_transform'))
        textured = any(builder._first_build_textures.get(part.get("material_id", obj.get("material_id"))) for part,_ in surfaces)
        needs_import = bool(authored_glb or bound or textured or refinement or
                            (curved and not obj.get("dynamic") and not obj.get("physics")))
        size = np.array(obj["size"], dtype=float)
        actual = size
        norm = np.eye(4)
        if needs_import:
            import importlib.util
            module_path = Path(__file__).with_name("benchforge_mesh_geometry.py")
            if not module_path.exists():
                module_path = Path(__file__).parent / "geometry/mesh.py"
            spec = importlib.util.spec_from_file_location("benchforge_mesh_geometry", module_path)
            geometry = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(geometry)
            vertices = np.concatenate([
                trimesh.transform_points(scene.geometry[name].vertices, transform)
                for transform, name in (scene.graph[node] for node in scene.graph.nodes_geometry)
            ])
            vertices = vertices[:, [0, 2, 1]] * [1, -1, 1]
            _, fit = geometry.transform_mesh_geometry(vertices, obj["size"], "z_up", obj.get("mesh_transform"))
            actual = np.array(fit["actual_size_m"])
            norm = np.array(fit["T_local_from_source"])
            imports.append({"object_id":oid, "mesh":file.as_posix(), "authored_surface": bool(bound), **(
                {"asset_id": registered_asset} if registered_asset else
                {"request":{"source_mesh":str((output/file).resolve()),
                            "label":obj["label"], "source_frame":"y_up", "source_up_axis":"Y", "size_hint_m":obj["size"]}})})
        heights[oid] = float(actual[2])
        objects.append({"object_id":oid,"mesh":file.as_posix(),"source_frame":"y_up",
            "asset_transform":norm.tolist(),"actual_size_m":actual.tolist(),"yaw_deg":obj.get("yaw_deg",0)})
        if signature is not None:
            _write_mesh_cache(cache_folder, signature, output / file, {
                "actual_size_m": actual.tolist(), "asset_transform": norm.tolist(),
                "needs_import": needs_import, "authored_surface": bool(bound),
            }, mesh_cache_workspace)
        mesh_cache_rebuilt.append(oid)
    tops = {}
    by_id = {o["id"]:o for o in program["objects"]}
    def top(oid, chain):
        if oid == "ground":
            return 0
        if oid in chain:
            raise ValueError("cyclic support chain")
        if oid not in tops:
            obj = by_id[oid]
            tops[oid] = top(obj["support"], chain | {oid}) + obj["base_z"] + heights[oid]
        return tops[oid]
    for row in objects:
        oid = row["object_id"]
        row["center_m"] = [*by_id[oid]["xy"], top(oid, set()) - heights[oid]/2]
    source = {"schema":"benchforge.first-build-render-source/v1","scene_id":program["scene_id"],
              "program":"scene_program.json","camera":"camera.json","objects":objects,"mesh_imports":imports,
              "samples":samples,"seed":seed,
              "geometry_reuse":{"cache_hits":mesh_cache_hits,"rebuilt_objects":mesh_cache_rebuilt}}
    save_json(output / "render_source.json", source)
    save_json(output / "scene_program.json", program)
    save_json(output / "camera.json", camera_model(camera, width, height))
    return source


def bitmap(mi, image, raw, factor=1.):
    # Explicit linear data for scalar/normal maps; color images are sRGB.
    data = np.asarray(image, dtype=np.float32) / 255
    if not raw:
        data = np.where(data <= .04045, data / 12.92, ((data + .055)/1.055)**2.4)
    return {"type":"bitmap","bitmap":mi.Bitmap(np.ascontiguousarray(data * np.asarray(factor, dtype=np.float32))),"raw":True}


def mitsuba_material(mi, pbr):
    base = np.asarray(pbr.baseColorFactor if pbr.baseColorFactor is not None else [255]*4)[:3]/255
    color = bitmap(mi, pbr.baseColorTexture.convert("RGB"), False, base) if pbr.baseColorTexture is not None else {"type":"rgb","value":base.tolist()}
    rough = float(pbr.roughnessFactor if pbr.roughnessFactor is not None else 1.)
    metal = float(pbr.metallicFactor if pbr.metallicFactor is not None else 1.)
    if pbr.metallicRoughnessTexture is not None:
        _, r, m = pbr.metallicRoughnessTexture.convert("RGB").split()
        rough = bitmap(mi, r, True, rough)
        metal = bitmap(mi, m, True, metal)
    bsdf = {"type":"principled","base_color":color,"roughness":rough,"metallic":metal}
    if pbr.normalTexture is not None:
        bsdf = {"type":"normalmap","normalmap":bitmap(mi,pbr.normalTexture.convert("RGB"),True),"bsdf":bsdf}
    return mi.load_dict({"type":"twosided","bsdf":bsdf})


def add_geometry(mi, world, output, rows, *, materials=True):
    owners = {}
    for owner, row in enumerate(rows, start=1):
        scene = trimesh.load(output/row["mesh"], force="scene", process=False)
        yaw = rotation([0,0,row["yaw_deg"]])
        fit = np.asarray(row["asset_transform"])
        for j, node in enumerate(sorted(scene.graph.nodes_geometry)):
            transform, name = scene.graph[node]
            mesh = scene.geometry[name]
            source_vertices = trimesh.transform_points(mesh.vertices, transform)
            v = source_vertices[:,[0,2,1]] * [1,-1,1]
            v = (v @ fit[:3,:3].T + fit[:3,3]) @ yaw.T + row["center_m"]
            source_normals = mesh.vertex_normals @ np.linalg.inv(transform[:3,:3])
            n = (source_normals[:,[0,2,1]] * [1,-1,1]) @ np.linalg.inv(fit[:3,:3]) @ yaw.T
            n /= np.linalg.norm(n, axis=1, keepdims=True)
            name = f"object_{owner}_surface_{j}"
            uv = mesh.visual.uv
            props = mi.Properties()
            if materials:
                props["bsdf"] = mitsuba_material(mi, mesh.visual.material)
            shape = mi.Mesh(name, len(v), len(mesh.faces), props, has_vertex_normals=True, has_vertex_texcoords=uv is not None)
            params = mi.traverse(shape)
            params["vertex_positions"] = v.astype(np.float32).ravel()
            params["vertex_normals"] = n.astype(np.float32).ravel()
            params["faces"] = mesh.faces.astype(np.uint32).ravel()
            if uv is not None:
                params["vertex_texcoords"] = np.column_stack((uv[:,0],1-uv[:,1])).astype(np.float32).ravel()
            params.update()
            shape.set_id(name)
            world[name] = shape
            owners[name] = owner
    return owners


def add_lights(mi, world, program, *, environment_dir=Path("/run/benchforge-environments")):
    lights = program.get("lights") or [{"kind":"environment","intensity":1}]
    ambient = np.zeros(3)
    environment_map = None
    for i, light in enumerate(lights):
        if not light.get("enabled", True):
            continue
        kind = light["kind"]
        value = np.asarray(light.get("color",[1,1,1]))*light.get("intensity",1)
        rgb = {"type":"rgb","value":value.tolist()}
        if "temperature" in light or light.get("cast_shadows") is False:
            raise ValueError("first build needs RGB lighting and physical shadows")
        if kind == "environment":
            identity = light.get("environment_id")
            if identity is None:
                ambient += value
            else:
                if environment_map is not None:
                    raise ValueError("First build supports one registered HDR environment")
                if not isinstance(identity, str) or not identity.isidentifier():
                    raise ValueError("Invalid registered environment ID")
                source = next((path for suffix in (".hdr", ".exr")
                               if (path := environment_dir / (identity + suffix)).is_file()), None)
                if source is None:
                    raise ValueError("Registered HDR environment is unavailable: " + identity)
                environment_map = (source, value, light.get("direction", [0, 0, -1]))
            continue
        direction = unit(light.get("direction",[0,0,-1]))
        if kind == "area" or kind == "spot":
            pos = np.array(light["position"], dtype=float)
            up = [0,1,0] if abs(direction[2]) > .99 else [0,0,1]
            pose = mi.ScalarTransform4f().look_at(origin=pos,target=pos+direction,up=up)
        if kind == "area":
            sx,sy = light.get("size",[1,1])
            # Match the non-occluding light prim in the production renderer.
            # A diffuse rectangle shows its unlit back as a black panel.
            emitter = {"type":"rectangle","to_world":pose @ mi.ScalarTransform4f().scale([sx/2,sy/2,1]),
                       "bsdf":{"type":"null"}, "emitter":{"type":"area","radiance":rgb}}
        elif kind == "point":
            emitter = {"type":"point","position":light["position"],"intensity":rgb}
        elif kind == "spot":
            emitter = {"type":"spot","to_world":pose,"intensity":rgb,"cutoff_angle":light.get("outer_cone_deg",45),
                       "beam_width":light.get("inner_cone_deg",0)}
        elif kind in {"sun","directional"}:
            emitter = {"type":"directional","direction":direction.tolist(),"irradiance":rgb}
        else:
            raise ValueError("unsupported light kind: "+kind)
        world[f"light_{i}"] = emitter
    if environment_map is None:
        if ambient.any():
            world["dome"] = {"type":"constant","radiance":{"type":"rgb","value":ambient.tolist()}}
        return
    source, tint, direction = environment_map
    bitmap = mi.Bitmap(str(source)).convert(mi.Bitmap.PixelFormat.RGB, mi.Struct.Type.Float32, False)
    radiance = np.asarray(bitmap) * tint + ambient
    transform = mi.ScalarTransform4f().rotate([1, 0, 0], 90)
    nadir = np.array([0., 0., -1.])
    normal = unit(direction)
    axis = np.cross(nadir, normal)
    if np.linalg.norm(axis) > 1e-8:
        angle = math.degrees(math.acos(np.clip(nadir @ normal, -1., 1.)))
        transform = mi.ScalarTransform4f().rotate(unit(axis).tolist(), angle) @ transform
    elif nadir @ normal < 0:
        transform = mi.ScalarTransform4f().rotate([1, 0, 0], 180) @ transform
    world["dome"] = {"type": "envmap", "bitmap": mi.Bitmap(radiance.astype(np.float32)),
                     "to_world": transform}


def center_ray_ids(mi, scene, sensor, owners, w, h):
    lookup = {shape: owners.get(shape.id(), 0) for shape in scene.shapes()}
    if set(owners.values()) != set(lookup.values()) - {0}:
        raise RuntimeError("renderer lost authored object identity")
    lookup[None] = 0
    frame = np.zeros((h,w), np.uint16)
    aperture = mi.Point2f(.5)
    for y in range(h):
        for x in range(w):
            ray,_ = sensor.sample_ray(0.,.5,mi.Point2f((x+.5)/w,(y+.5)/h),aperture)
            frame[y,x] = lookup[scene.ray_intersect_preliminary(ray).shape]
    return frame


def preview_sensor(mi, camera):
    pose = mi.ScalarTransform4f().look_at(
        origin=camera["position"], target=camera["target"], up=camera["up"])
    return {"type": "perspective", "fov_axis": "x", "fov": camera["horizontal_fov_deg"],
            "to_world": pose, "sampler": {"type": "independent"},
            "film": {"type": "hdrfilm", "width": camera["width"], "height": camera["height"],
                     "pixel_format": "rgb", "rfilter": {"type": "box"}}}


def preview_rgb(mi, scene, camera, program, seed, samples, *, sensor=0):
    rgb = np.asarray(mi.render(scene, sensor=sensor, seed=seed, spp=samples))
    gain = linear_exposure_scale(camera["camera"], program.get("render_environment", {}))
    linear = np.maximum(0, rgb * gain)
    srgb = np.where(linear <= .0031308, 12.92 * linear, 1.055 * linear ** (1 / 2.4) - .055)
    return Image.fromarray(np.rint(np.clip(srgb, 0, 1) * 255).astype(np.uint8)), gain


def measure_coverage(mi, scene, program, width, height):
    def intersects(origin, direction, max_distance=None):
        ray = mi.Ray3f(mi.Point3f(origin.tolist()), mi.Vector3f(direction.tolist()))
        if max_distance is not None:
            ray.maxt = max_distance
        hit = scene.ray_intersect_preliminary(ray)
        return float(hit.t) if hit.is_valid() else math.inf

    return inspect_coverage(program, intersects, camera_model, width, height)


def replay_coverage(directory, source, program, width, height):
    """Measure coverage using service code and the submitted first-build meshes."""
    import mitsuba as mi

    mi.set_variant("scalar_rgb")
    folder = Path(directory).resolve()
    rows = source['objects']
    ids = {obj['id'] for obj in program['objects']}
    if len(rows) != len(ids) or {row['object_id'] for row in rows} != ids:
        raise ValueError('Coverage replay requires one geometry source per SceneProgram object')
    for row in rows:
        relative = Path('meshes', row['object_id'] + '.glb')
        mesh = (folder / relative).resolve()
        if Path(row['mesh']) != relative or not mesh.is_relative_to(folder) or not mesh.is_file():
            raise ValueError('Coverage replay requires an adjacent GLB for each object')
    world = {'type': 'scene'}
    add_geometry(mi, world, folder, rows, materials=False)
    geometry = mi.load_dict(world, optimize=False)
    return measure_coverage(mi, geometry, program, width, height)


def replay(directory):
    import drjit as dr
    import mitsuba as mi
    mi.set_variant("scalar_rgb")
    dr.set_thread_count(min(dr.thread_count(), 8))
    output = Path(directory)
    source = read_json(output/"render_source.json")
    camera = read_json(output/source["camera"])
    program = read_json(output/source["program"])
    w,h = camera["width"],camera["height"]
    world = {"type": "scene", "integrator": {"type": "path", "max_depth": 8},
             "sensor": preview_sensor(mi, camera)}
    owners = add_geometry(mi, world, output, source["objects"])
    geometry = mi.load_dict({"type": "scene", **{name: world[name] for name in owners}}, optimize=False)
    add_lights(mi,world,program)
    scene = mi.load_dict(world, optimize=False)
    began = time.monotonic()
    rgb, gain = preview_rgb(mi, scene, camera, program, source["seed"], source["samples"])
    rgb.save(output / "rgb.png")
    frame = center_ray_ids(mi,geometry,scene.sensors()[0],owners,w,h)
    Image.fromarray(frame).save(output/"object_ids.png")
    visible = np.bincount(frame.ravel(),minlength=len(source["objects"])+1)
    manifest = {"schema":"benchforge.pbr-first-build/v1","scene_id":program["scene_id"],"camera_id":camera["camera_id"],
        "width":w,"height":h,"samples":source["samples"],"seed":source["seed"],"renderer":"Mitsuba "+mi.__version__+" scalar RGB CPU path",
        "source":"render_source.json","program":"scene_program.json","camera":"camera.json","rgb":"rgb.png",
        "object_ids":"object_ids.png","objects":[{"object_id":row["object_id"],"pixel_id":i,"visible_pixels":int(visible[i])}
            for i,row in enumerate(source["objects"],1)],"mesh_imports":source["mesh_imports"],
        "linear_exposure_scale":gain, "seconds":round(time.monotonic()-began,3),"authority":"task-authored offline first-build preview"}
    if source.get("check_coverage"):
        manifest["coverage"] = measure_coverage(mi, geometry, program, w, h)
        # Inspect the rest of the authored cameras in one pass over the same scene.
        previews = []
        scale = min(1., 256 / max(w, h))
        for i, authored in enumerate(program["cameras"]):
            if authored["id"] == camera["camera_id"]:
                continue
            im_camera = camera_model(authored, max(1, round(w * scale)), max(1, round(h * scale)))
            sensor = mi.load_dict(preview_sensor(mi, im_camera))
            image, _ = preview_rgb(mi, scene, im_camera, program, source["seed"], 4, sensor=sensor)
            filename = f"review_view_{i}.png"
            image.save(output / filename)
            previews.append({"camera_id": authored["id"], "rgb": filename})
        manifest["review_views"] = previews
        manifest["seconds"] = round(time.monotonic() - began, 3)
    save_json(output/"manifest.json",manifest)
    return manifest


def render_builder(builder, directory, *, camera_id, width, height, samples, seed):
    if type(width) is not int or type(height) is not int or not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError("dimensions must be integers between 1 and 4096")
    if type(samples) is not int or not 1 <= samples <= 4096 or type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("samples must be 1..4096 and seed must be an unsigned 32-bit integer")
    output = Path(directory)
    output.mkdir(parents=True,exist_ok=True)
    program = builder.to_program()
    camera = next((c for c in program["cameras"] if c["id"]==camera_id),None) if camera_id else program["cameras"][0]
    if camera is None:
        raise ValueError("a SceneProgram camera is required")
    source = export_source(builder,output,program,camera,width,height,samples,seed)
    if builder._check_environment:
        source["check_coverage"] = True
        save_json(output / "render_source.json", source)
    return replay(output)
