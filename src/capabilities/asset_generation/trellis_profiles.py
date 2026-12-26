"""Object-level generation profiles for native TRELLIS.2 quality."""
from capabilities import legacy_input as historic

NATIVE1024_SETTINGS = {
    "resolution": 1024,
    "cascade": False,
    "texture_size": 2048,
}

PROFILES = {
    "detail": {**NATIVE1024_SETTINGS, "texture_size": 4096},
    "standard": NATIVE1024_SETTINGS,
    "native1024": NATIVE1024_SETTINGS,
    "smd1024": NATIVE1024_SETTINGS,  # Historical SceneProgram label.
    "background": {**NATIVE1024_SETTINGS, "max_triangles": 500_000},
}


def profile_settings(name):
    if not isinstance(name, str) or name not in PROFILES:
        raise ValueError("TRELLIS profile must be detail, standard, native1024 or background")
    return PROFILES[name].copy()


def select_profile(row, *, supports_objects=False):
    evidence = row.get("reference_evidence") or {}
    requirements = str(evidence.get("task_requirements", "")).strip().casefold()
    box = row.get("reference_box")
    if (supports_objects or row.get("requires_articulation") or
            requirements not in {"none", historic.none, historic.no_special_requirements} or
            not isinstance(box, (list, tuple)) or len(box) != 4):
        return "native1024"
    width, height = box[2] - box[0], box[3] - box[1]
    return "background" if 0 < width <= .20 and 0 < height <= .20 else "native1024"
