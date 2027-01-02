"""USD literals and PreviewSurface materials shared by scene and mesh authoring."""

import json
import math


# Encode strings, booleans, vectors, or finite numbers as USD text literals.
def usd(value):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (tuple, list)):
        return "(" + ", ".join(usd(item) for item in value) + ")"
    if not math.isfinite(float(value)):
        raise ValueError("USD numbers must be finite")
    return repr(float(value))


# Encodes a set of values as USD array literals.
def array(values):
    return "[" + ", ".join(usd(value) for value in values) + "]"


def mesh_array(name, values, packed=None):
    """Write large mesh attributes directly to the binary layer when available."""
    if packed is not None:
        packed[name] = values
        return "[]"
    if name in ("faceVertexIndices", "faceVertexCounts"):
        return "[" + ",".join(map(str, values)) + "]"
    return array(values.tolist() if hasattr(values, "tolist") else values)


# Generate standard preview material USD, optionally reading mesh vertex colors.
def material_usd(name, settings, *, vertex_color=False):
    color = (
        "color3f inputs:diffuseColor.connect = </World/Materials/" + name + "/Color.outputs:result>"
        if vertex_color
        else "color3f inputs:diffuseColor = " + usd(settings["base_color"])
    )
    reader = (
        """def Shader "Color" {
        uniform token info:id = "UsdPrimvarReader_float3"
        string inputs:varname = "displayColor"
        float3 outputs:result
    }"""
        if vertex_color
        else ""
    )
    return f'''def Material "{name}" {{
        token outputs:surface.connect = </World/Materials/{name}/Surface.outputs:surface>
        def Shader "Surface" {{
            uniform token info:id = "UsdPreviewSurface"
            {color}
            float inputs:roughness = {usd(settings["roughness"])}
            float inputs:metallic = {usd(settings["metallic"])}
            float inputs:opacity = {usd(settings.get("opacity", 1))}
            token outputs:surface
        }}
        {reader}
    }}'''


# Construct a USD row-vector convention world transformation matrix based on camera position, target, and up direction.
def camera_matrix(camera):
    import numpy as np
    position = np.asarray(camera['position'], dtype=float)
    forward = np.asarray(camera['target'], dtype=float) - position
    forward /= np.linalg.norm(forward)
    up = np.asarray(camera.get('up', [0, 1, 0] if abs(forward[2]) > .999 else [0, 0, 1]), dtype=float)
    right = np.cross(forward, up)
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)
    matrix = np.eye(4)
    matrix[:3, :3] = np.asarray([right, up, -forward])
    matrix[3, :3] = position
    return matrix.tolist()
