"""Safe task-code API for building a SceneProgram and stable object IDs together."""
from capabilities import legacy_input as historic

import copy
import json
import math
import re
from pathlib import Path

_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
COMPLEX_ASSET_FEATURES = frozenset({"branching", "foliage", "open_weave", "irregular_freeform"})
_OBJECT_KINDS = {"box", "sphere", "cylinder", "container", "composite", "mesh", "native", "generated"}
_OBJECT_FIELDS = {
    "material_id", "color", "appearance", "parts", "generation", "asset_id",
    "physics", "semantic_labels", "tags", "metadata", "room_id", "zone_id",
    "affordances", "native_asset", "mesh_transform", "render_representation",
    "mass_kg", "dynamic", "yaw_deg", "base_z", "support",
}
_TOP_LEVEL_FIELDS = {
    "zones", "portals", "assets", "navigation", "affordances", "interactions",
    "semantic_layers", "scene_graph", "provenance", "render_environment",
}


_FOLIAGE_LABEL = re.compile(
    r"\b(?:trees?|foliage|shrubs?|bush(?:es)?|houseplants?|potted plants?|palms?|ferns?|"
    r"monstera|topiar(?:y|ies)|plant canopy|tree canopy)\b|Potted plant | green plant | foliage plant | shrub | tree canopy | tree | courtyard tree | palm | monstera | fern | vine | branches and leaves",
    re.IGNORECASE,
)
_PLANT_CONTAINER = re.compile(
    r"^\s*(?:empty\s+)?(?:planter|plant pot|flower pot|vase|soil)\b|"
    r"(?:Flower bed | flower pot | planter box | vase | soil surface)\s*$",
    re.IGNORECASE,
)


def requires_detailed_surface(obj):
    """Use the authored feature contract and clear foliage identities."""
    design = obj.get("metadata", {}).get("asset_design", {})
    if isinstance(design, dict):
        features = design.get("features")
        if (
            isinstance(features, list)
            and any(isinstance(feature, str) and feature in COMPLEX_ASSET_FEATURES for feature in features)
        ):
            return True
    # Use semantic identity alongside the display label. Descriptions can mention
    # other nearby objects, so they are not a source of automated classification.
    label = obj.get("label", "")
    # Parentheses in the display label describe placement or relationships.
    # A side table beside an armchair still has its own asset identity.
    identity = re.split(rf"[({historic.open_paren}]", label, maxsplit=1)[0] if isinstance(label, str) else ""
    labels = [identity, *obj.get("semantic_labels", [])]
    for label in labels:
        if not isinstance(label, str):
            continue
        if _FOLIAGE_LABEL.search(label) and not _PLANT_CONTAINER.search(label):
            return True
    return False


def curved_profile_segments(radius_pixels, error_pixels=.35):
    """Bound the projected sagitta of the polygon approximating a circle."""
    import math

    if radius_pixels <= error_pixels:
        return 16
    return max(16, min(512, math.ceil(math.pi / math.acos(1 - error_pixels / radius_pixels))))


def projected_curve_radius(obj, cameras, width):
    """Bound the projected profile using every camera and the object envelope."""
    import math

    radius = max(obj["size"]) / 2
    return max((width * c.get("focal_length_mm", 24) / c.get("horizontal_aperture_mm", 36)
                * radius / max(math.dist(c["position"][:2], obj["xy"]) - radius, .1)
                for c in cameras), default=0.)


class SceneProgramBuilder:
    """Construct scene entities and their IDs in one code pass."""

    def __init__(self, scene_id, title, *, schema="benchforge.scene/v2", assumptions=()):
        if schema not in {"benchforge.scene/v1", "benchforge.scene/v2"}:
            raise ValueError("unsupported SceneProgram schema")
        self.program = {
            "schema": schema,
            "scene_id": self._identifier(scene_id, "scene_id"),
            "title": self._text(title, "title"),
            "objects": [],
            "cameras": [],
            "assumptions": [self._text(item, "assumption") for item in assumptions],
        }
        self._object_ids = set()
        self._used_ids = set()
        self._check_environment = False
        self._first_build_meshes = {}
        self._first_build_glbs = {}
        self._first_build_textures = {}

    @staticmethod
    def _text(value, field):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(field + " must be a nonempty string")
        return value.strip()

    @staticmethod
    def _identifier(value, field):
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError(field + " must use 1..64 ASCII letters, digits or underscores")
        return value

    @staticmethod
    def _finite_numbers(value, field):
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError(field + " must be a nonempty number sequence")
        result = list(value)
        if any(type(item) not in (int, float) or not math.isfinite(item) for item in result):
            raise ValueError(field + " must contain finite numbers")
        return result

    def _new_id(self, requested, label, prefix):
        if requested is not None:
            identity = self._identifier(requested, prefix + " id")
        else:
            base = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_").lower() or prefix
            if not re.match(r"^[A-Za-z_]", base):
                base = prefix + "_" + base
            base = base[:56]
            identity = base
            suffix = 2
            while identity in self._used_ids:
                identity = f"{base}_{suffix}"
                suffix += 1
        if identity in self._used_ids:
            raise ValueError("duplicate scene ID: " + identity)
        self._used_ids.add(identity)
        return identity

    def add_material(self, material_id, name, *, base_color, roughness=0.7, metallic=0.0, **properties):
        material_id = self._new_id(material_id, name, "material")
        color = self._finite_numbers(base_color, "base_color")
        if len(color) != 3 or any(value < 0 or value > 1 for value in color):
            raise ValueError("base_color must contain three values from 0 to 1")
        if not math.isfinite(roughness) or not 0 <= roughness <= 1:
            raise ValueError("roughness must be between 0 and 1")
        if not math.isfinite(metallic) or not 0 <= metallic <= 1:
            raise ValueError("metallic must be between 0 and 1")
        row = {"id": material_id, "name": self._text(name, "material name"),
               "base_color": color, "roughness": roughness, "metallic": metallic}
        row.update(properties)
        self.program.setdefault("materials", []).append(row)
        return material_id

    def add_object(self, label, *, kind="box", size, xy, object_id=None, support="ground",
                   base_z=0.0, dynamic=False, mass_kg=0.0, yaw_deg=0.0, **properties):
        label = self._text(label, "object label")
        if kind not in _OBJECT_KINDS:
            raise ValueError("unsupported SceneProgram object kind: " + str(kind))
        unknown = set(properties) - _OBJECT_FIELDS
        if unknown:
            raise ValueError("unsupported object fields: " + ", ".join(sorted(unknown)))
        identity = self._new_id(object_id, label, "object")
        if support != "ground":
            support = self._identifier(support, "support object id")
        dimensions = self._finite_numbers(size, "size")
        position = self._finite_numbers(xy, "xy")
        if len(dimensions) != 3 or len(position) != 2 or any(value <= 0 for value in dimensions):
            raise ValueError("size must have three positive values and xy must have two values")
        if not all(math.isfinite(value) for value in (base_z, mass_kg, yaw_deg)):
            raise ValueError("object pose and mass values must be finite")
        row = {"id": identity, "label": label, "kind": kind, "size": dimensions, "xy": position,
               "support": support, "base_z": base_z, "dynamic": bool(dynamic),
               "mass_kg": mass_kg, "yaw_deg": yaw_deg}
        row.update(properties)
        self.program["objects"].append(row)
        self._object_ids.add(identity)
        return identity

    def add_box(self, label, *, size, xy, **properties):
        return self.add_object(label, kind="box", size=size, xy=xy, **properties)

    def add_cylinder(self, label, *, size, xy, **properties):
        return self.add_object(label, kind="cylinder", size=size, xy=xy, **properties)

    def add_sphere(self, label, *, size, xy, **properties):
        return self.add_object(label, kind="sphere", size=size, xy=xy, **properties)

    def add_composite(self, label, *, size, xy, parts, **properties):
        if not isinstance(parts, list) or not parts:
            raise ValueError("composite parts must be a nonempty list")
        return self.add_object(label, kind="composite", size=size, xy=xy, parts=parts, **properties)

    def add_room(self, room_id, name, *, center, size, floor_z=0.0, **properties):
        room_id = self._new_id(room_id, name, "room")
        row = {"id": room_id, "name": self._text(name, "room name"),
               "bounds": {"center": self._finite_numbers(center, "room center"),
                          "size": self._finite_numbers(size, "room size")},
               "floor_z": floor_z, **properties}
        self.program.setdefault("rooms", []).append(row)
        return room_id

    def add_zone(self, zone_id, name, *, center, size, **properties):
        zone_id = self._new_id(zone_id, name, "zone")
        row = {"id": zone_id, "name": self._text(name, "zone name"),
               "bounds": {"center": self._finite_numbers(center, "zone center"),
                          "size": self._finite_numbers(size, "zone size")},
               **properties}
        self.program.setdefault("zones", []).append(row)
        return zone_id

    def add_light(self, light_id, kind, **properties):
        light_id = self._new_id(light_id, kind, "light")
        if kind not in {"point", "spot", "area", "directional", "sun", "environment"}:
            raise ValueError("unsupported light kind: " + str(kind))
        self.program.setdefault("lights", []).append({"id": light_id, "kind": kind, **properties})
        return light_id

    def add_camera(self, *, position, target, camera_id=None, **properties):
        camera_id = self._new_id(camera_id, "camera", "camera")
        row = {"id": camera_id, "position": self._finite_numbers(position, "camera position"),
               "target": self._finite_numbers(target, "camera target"), **properties}
        self.program["cameras"].append(row)
        return camera_id

    def add_assumption(self, text):
        self.program["assumptions"].append(self._text(text, "assumption"))

    def bind_pbr_mesh(self, object_id, *, vertices, triangles, normals=None, uvs=None,
                      material_id=None):
        """Append a triangle surface to this object's first-build geometry.

        Vertices are in object-local meters, centered at the placement envelope.
        UV seams and hard normal edges need distinct vertices. Multiple calls allow
        multiple materials. The renderer exports one GLB for this object. Use its
        mesh_imports request and bind_first_build_assets to create the formal program.
        """
        if object_id not in self._object_ids:
            raise ValueError("unknown scene object: " + str(object_id))
        if object_id in self._first_build_glbs:
            raise ValueError("object already uses a GLB")
        if material_id is not None and material_id not in {m["id"] for m in self.program.get("materials", [])}:
            raise ValueError("unknown scene material: " + str(material_id))
        import numpy as np
        arrays = {}
        for name, values, width in (("vertices", vertices, 3), ("triangles", triangles, 3),
                                    ("normals", normals, 3), ("uvs", uvs, 2)):
            if values is None and name in {"normals", "uvs"}:
                continue
            data = np.asarray(values)
            if data.ndim != 2 or data.shape[1] != width or not len(data) or not np.isfinite(data).all():
                raise ValueError(f"{name} needs finite nonempty Nx{width} data")
            if name == "triangles":
                if not np.issubdtype(data.dtype, np.integer) or data.min() < 0 or data.max() >= len(arrays["vertices"]):
                    raise ValueError("triangle indices must reference vertices")
                arrays[name] = data.astype(np.uint32)
            else:
                arrays[name] = data.astype(np.float32)
        for name in ("normals", "uvs"):
            if name in arrays and len(arrays[name]) != len(arrays["vertices"]):
                raise ValueError(f"{name} must contain one entry per vertex")
        self._first_build_meshes.setdefault(object_id, []).append((material_id, arrays))

    def bind_revolved_profile(self, object_id, profile, *, material_id=None, sections=96):
        """Revolve a metre-scale (radius, height) profile about its local Z axis."""
        import numpy as np
        import trimesh

        curve = np.asarray(profile, dtype=float)
        if (curve.ndim != 2 or curve.shape[1] != 2 or len(curve) < 2
                or not np.isfinite(curve).all() or curve[:, 0].min() < 0
                or curve[:, 0].max() <= 0 or np.ptp(curve[:, 1]) <= 0):
            raise ValueError("profile needs distinct finite heights and nonnegative radii")
        if type(sections) is not int or not 16 <= sections <= 512:
            raise ValueError("sections must be an integer from 16 through 512")
        obj = next(row for row in self.program["objects"] if row["id"] == object_id)
        sections = max(sections, curved_profile_segments(projected_curve_radius(
            obj, self.program["cameras"], 2048)))
        mesh = trimesh.creation.revolve(curve, sections=sections)
        corners = mesh.vertices[mesh.faces]
        smooth = np.zeros_like(mesh.vertices)
        face_normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
        np.add.at(smooth, mesh.faces.ravel(), np.repeat(face_normals, 3, axis=0))
        lengths = np.linalg.norm(smooth, axis=1, keepdims=True)
        normals = (smooth / np.maximum(lengths, 1e-12))[mesh.faces]
        u = np.arctan2(corners[:, :, 1], corners[:, :, 0]) / (2 * np.pi) + .5
        seam = np.ptp(u, axis=1) > .5
        u[seam] += u[seam] < .5
        v = (corners[:, :, 2] - curve[:, 1].min()) / np.ptp(curve[:, 1])
        # Planar end caps need planar UVs, including around the centre pole.
        caps = np.ptp(corners[:, :, 2], axis=1) < 1e-9
        u[caps], v[caps] = (corners[caps, :, :2] / (2 * curve[:, 0].max()) + .5).transpose(2, 0, 1)
        normals[caps] = mesh.face_normals[caps, None, :]
        self.bind_pbr_mesh(object_id, vertices=corners.reshape(-1, 3),
                           triangles=np.arange(corners.size // 3).reshape(-1, 3),
                           normals=normals.reshape(-1, 3),
                           uvs=np.stack([u, v], axis=-1).reshape(-1, 2),
                           material_id=material_id)

    def bind_pbr_glb(self, object_id, source, *, asset_id=None):
        """Use a local Y-up GLB intact, including its original embedded PBR channels."""
        if object_id not in self._object_ids or object_id in self._first_build_meshes:
            raise ValueError("GLB needs an existing object without authored triangle surfaces")
        path = Path(source).resolve()
        if path.suffix.lower() != ".glb" or not path.is_file():
            raise ValueError("GLB must be a local file staged in the task workspace")
        if asset_id is not None and not re.fullmatch(r"asset_[0-9a-f]{16}", asset_id):
            raise ValueError("asset_id must be a registered asset ID")
        self._first_build_glbs[object_id] = path, asset_id

    def bind_pbr_textures(self, material_id, *, base_color=None, roughness=None, metallic=None,
                          normal=None, orm=None):
        """Bind sRGB color, raw ORM (R occlusion, G roughness, B metallic) and normals."""
        if material_id not in {m["id"] for m in self.program.get("materials", [])}:
            raise ValueError("unknown scene material: " + str(material_id))
        self._first_build_textures[material_id] = {key: str(path) for key, path in
            (("base_color", base_color), ("roughness", roughness), ("metallic", metallic),
             ("normal", normal), ("orm", orm)) if path is not None}

    def require_environment_coverage(self):
        """Check authored cameras, room enclosure and trajectories in the first render."""
        self._check_environment = True

    def render_first_build(self, directory="first_build", *, camera_id=None, width=640,
                           height=360, samples=16, seed=42):
        """Render and save reproducible PBR RGB, pixel-center object IDs and camera data."""
        if self._check_environment:
            missing = []
            for obj in self.program["objects"]:
                identity = obj["id"]
                if (obj["kind"] != "native" and requires_detailed_surface(obj)
                        and identity not in self._first_build_glbs and identity not in self._first_build_meshes):
                    missing.append(identity)
            if missing:
                raise ValueError("Bind detailed geometry for the first render: " + ", ".join(missing))
        cameras = self.program["cameras"]
        camera = next((row for row in cameras if row.get("id") == camera_id), None) if camera_id else (cameras[0] if cameras else None)
        if camera is None:
            raise ValueError("a SceneProgram camera is required")
        import importlib.util
        package = Path(__file__).with_name("task_scene_render.py")
        if not package.exists():
            package = Path(__file__).with_name("benchforge_scene_render.py")
        spec = importlib.util.spec_from_file_location("benchforge_scene_render", package)
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        return renderer.render_builder(self, directory, camera_id=camera_id, width=width,
                                       height=height, samples=samples, seed=seed)

    @staticmethod
    def bind_first_build_assets(directory, asset_ids, filename="scene_program_bound.json"):
        """Bind successful mesh-import asset IDs to their original object identities."""
        folder = Path(directory)
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf8"))
        program = json.loads((folder / manifest["program"]).read_text(encoding="utf8"))
        expected = {row["object_id"] for row in manifest["mesh_imports"]}
        asset_ids = {**{row["object_id"]: row["asset_id"] for row in manifest["mesh_imports"]
                        if row.get("asset_id")}, **asset_ids}
        if set(asset_ids) != expected:
            raise ValueError("mesh-import bindings must cover exactly the declared first-build assets")
        for obj in program["objects"]:
            if obj["id"] not in expected:
                continue
            identity = asset_ids[obj["id"]]
            if not isinstance(identity, str) or not re.fullmatch(r"asset_[0-9a-f]{16}", identity):
                raise ValueError("binding needs a registered asset_id for " + obj["id"])
            for field in ("parts", "generation", "native_asset", "asset_quality"):
                obj.pop(field, None)
            obj.update(kind="mesh", asset_id=identity, render_representation="mesh")
        relative = Path(filename)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".json":
            raise ValueError("formal program path must be a relative .json file")
        target = folder / relative
        if target.resolve() == (folder / manifest["program"]).resolve():
            raise ValueError("formal program needs a separate path from the authored source")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(program, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
        return str(target.resolve())

    def set_render_environment(self, *, exposure=0.0, samples_per_pixel=None):
        environment = {"exposure": exposure}
        if samples_per_pixel is not None:
            environment["samples_per_pixel"] = samples_per_pixel
        self.program["render_environment"] = environment

    def set_metadata(self, field, value):
        if field not in _TOP_LEVEL_FIELDS:
            raise ValueError("unsupported SceneProgram top-level field: " + str(field))
        self.program[field] = copy.deepcopy(value)

    def to_program(self):
        ids = {row["id"] for row in self.program["objects"]}
        for row in self.program["objects"]:
            if row["support"] != "ground" and row["support"] not in ids:
                raise ValueError(row["id"] + " references an unknown support object " + row["support"])
        result = copy.deepcopy(self.program)
        materials = {row['id']: row for row in result.get('materials', [])}
        for obj in result['objects']:
            parent = materials.get(obj.get('material_id'), {})
            for part in obj.get('parts', []):
                # Older authoring scripts used radial dimensions for cylinders.
                # Emit one canonical representation for preview and simulation.
                if part.get('shape') == 'cylinder' and {'radius', 'height'} <= part.keys():
                    radius, height = part.pop('radius'), part.pop('height')
                    if 'size' not in part:
                        part['size'] = self._finite_numbers([2 * radius, 2 * radius, height], 'cylinder size')
                surface = materials.get(part.get('material_id'), parent)
                part.setdefault('color', list(surface.get('base_color', obj.get('color', [.7] * 3))))
                part.setdefault('offset', [0, 0, 0])
        json.dumps(result, allow_nan=False)
        return result

    def save(self, filename="scene_program.json"):
        relative = Path(filename)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".json":
            raise ValueError("save path must be a relative .json file inside the task workspace")
        target = Path.cwd() / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_program(), ensure_ascii=False, indent=2, allow_nan=False)
        if len(payload.encode("utf-8")) > 1024 * 1024:
            raise ValueError("SceneProgram exceeds 1 MiB")
        target.write_text(payload, encoding="utf-8")
        return str(target)
