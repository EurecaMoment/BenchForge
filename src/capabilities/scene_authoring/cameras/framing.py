"""Check authored camera coverage before buying native renders."""
from collections import defaultdict
from itertools import product
import math
import re

import numpy as np

from capabilities import legacy_input as historic
from capabilities.scene_authoring.geometry.reference_layout import scene_camera_calibration


_NEAR_ZERO = 1e-8
_PLANES = ("camera_plane", "left", "right", "top", "bottom")
_AUTHORED_KINDS = {"box", "sphere", "cylinder", "container", "composite", "mesh"}

_NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_LAYOUT_POINT = re.compile(
    rf"(?:^|[;{historic.semicolon}\n])\s*(?P<label>[\w-]+(?:[ \t]+[\w-]+)*)\s*[{historic.open_paren}(]\s*"
    rf"({_NUMBER})\s*[,{historic.comma}]\s*({_NUMBER})\s*[,{historic.comma}]\s*({_NUMBER})\s*[{historic.close_paren})]"
)


def _projection(camera):
    delta = np.subtract(camera["target"], camera["position"])
    # Match the native camera's default up for near-vertical views.
    if "up" not in camera and abs(delta[2]) > .999 * np.linalg.norm(delta):
        camera = {**camera, "up": [0, 1, 0]}
    calibration = scene_camera_calibration(camera, [1, 1])
    pose = np.asarray(calibration["camera_to_world"])
    focal = calibration["intrinsics_px"][0][0]
    if not math.isfinite(focal) or focal <= 0:
        raise ValueError("projection needs a finite positive focal length")
    return pose[:3, 3], pose[:3, :3], focal


def _target_projection(row, projection, fixed):
    if not row or not row.get("initial_world_bounds_m"):
        return {"status": "geometry_unavailable"}
    origin, rotation, focal = projection
    bounds = row["initial_world_bounds_m"]
    parts = row.get("initial_part_bounds_m") or [bounds]
    corners = np.array([list(product(*zip(part["min"], part["max"]))) for part in parts])
    camera_corners = (corners - origin) @ rotation
    x, y, z = camera_corners.transpose(2, 0, 1)
    # Signed distances to the frustum planes avoid a perspective divide at the camera plane.
    normal = math.hypot(.5, focal)
    depth_to_edge = z * (.5 / normal)
    image_scale = focal / normal
    distances = np.stack((z, depth_to_edge + image_scale * x, depth_to_edge - image_scale * x,
                          depth_to_edge + image_scale * y, depth_to_edge - image_scale * y), axis=-1)
    separated = (distances < -_NEAR_ZERO).all(axis=1)
    outside = separated.any(axis=1).all()
    if outside:
        status = "outside_frame"
    elif (distances > _NEAR_ZERO).all():
        status = "bounds_in_frame"
    else:
        status = "bounds_cross_frame"
    result = {"status": status, "fixed_source_geometry": fixed, "world_bounds_m": bounds}
    if outside:
        result["separating_planes"] = [name for name, applies in zip(_PLANES, separated.any(axis=0))
                                       if applies]
    if (z > _NEAR_ZERO).all():
        with np.errstate(over="ignore"):
            uv = camera_corners[:, :, :2] / z[:, :, None] * focal + .5
        if np.isfinite(uv).all():
            result["bounds_fraction_xyxy"] = [*uv.min(axis=(0, 1)).tolist(),
                                              *uv.max(axis=(0, 1)).tolist()]
    return result


def projected_bounds_fraction(camera, world_bounds):
    """Return the clipped horizontal and vertical fractions of a measured bounding box."""
    projected = _target_projection({"initial_world_bounds_m": world_bounds}, _projection(camera), True)
    if projected["status"] == "outside_frame":
        return (0., 0.)
    bounds = projected.get("bounds_fraction_xyxy")
    if bounds is None:
        return None
    left, top, right, bottom = np.clip(bounds, 0., 1.)
    return (float(right - left), float(bottom - top))


def _fixed_source(object_id, objects, geometry):
    # A placement that uses an estimated native parent also has an estimated world height.
    while object_id != "ground":
        obj = objects.get(object_id)
        row = geometry.get(object_id, {})
        if (not obj or obj.get("dynamic") is not False or
                row.get("kind") not in _AUTHORED_KINDS or not row.get("initial_world_bounds_m")):
            return False
        object_id = row["support"]
    return True


def _vertical_mount_groups(mounts, geometry, fixed_objects):
    groups = defaultdict(list)
    for object_id, mount in mounts.items():
        if mount and mount["axis"] in (0, 1) and object_id in fixed_objects:
            groups[(mount["target"], mount["axis"], mount["target_face"])].append(object_id)
    for (parent, axis, face), members in groups.items():
        if parent not in fixed_objects or len(members) < 2:
            continue
        bounds = [geometry[object_id]["initial_world_bounds_m"] for object_id in [parent, *members]]
        low = [min(box["min"][k] for box in bounds) for k in (0, 1)]
        high = [max(box["max"][k] for box in bounds) for k in (0, 1)]
        yield parent, members, axis, face, low, high


def _legacy_front_targets(brief, assumptions, groups, objects):
    if not brief or not isinstance(brief.get("layout"), str) or not isinstance(brief.get("cameras"), str):
        return {}
    if not isinstance(assumptions, list):
        return {}
    mounted_in_brief = defaultdict(set)
    for relation in brief.get("relations", ()):
        if relation["type"] == "mounted_to":
            mounted_in_brief[relation["target"]].add(relation["source"])
    targets = defaultdict(list)
    for point in _LAYOUT_POINT.finditer(brief["layout"]):
        label = point["label"]
        position = tuple(float(point[index]) for index in (2, 3, 4))
        front_view = re.search(
            f"(?<!\\w){re.escape(label)}\\s*{historic.front_view}(?:{historic.diagram}|{historic.viewpoint})?(?=$|[\\s{historic.comma},{historic.period}{historic.semicolon};{historic.list_separator}{historic.close_paren}){historic.and_connectors}])",
            brief["cameras"],
        )
        if not front_view:
            front_view = re.search(rf"(?<!\w){re.escape(label)}\s+front view\b", brief["cameras"], re.I)
        if not front_view or not all(math.isfinite(n) for n in position):
            continue
        center_pattern = re.compile(
            f"(?<!\\w){re.escape(label)}[^{historic.comma},{historic.semicolon};{historic.list_separator}{historic.period}\\n]{{0,48}}?{historic.center_height}(?:{historic.degree})?\\s*"
            f"({_NUMBER})\\s*(?:m\\b|{historic.meter})"
        )
        english_center = re.compile(
            rf"(?<!\w){re.escape(label)}[^,;\n]{{0,48}}?\bcent(?:er|re) height (?:of )?({_NUMBER})\s*m\b", re.I)
        matches = [match for line in assumptions if isinstance(line, str)
                   for pattern in (center_pattern, english_center) for match in pattern.finditer(line)]
        if len(matches) != 1 or not math.isclose(float(matches[0][1]), position[2], abs_tol=1e-6):
            continue
        candidates = set()
        for parent, members, *_ in groups:
            # The plan names a fixed group and the author's label names its backing object.
            object_label = objects[parent].get("label")
            if not isinstance(object_label, str):
                continue
            authored = re.split(rf"[{historic.open_paren}(]", object_label, maxsplit=1)[0].strip().casefold()
            name = label.casefold()
            named = authored == name or (
                len(name) >= 3 and len(authored) == len(name) + 1
                and any(authored[:i] + authored[i + 1:] == name for i in range(len(authored)))
            )
            if named and len(mounted_in_brief[parent].intersection(members)) >= 2:
                candidates.add(parent)
        if len(candidates) == 1:
            targets[candidates.pop()].append({
                "brief_camera_statement": brief["cameras"],
                "brief_layout_target": point[0].strip(f"{historic.semicolon};\n "),
                "program_center_height_declaration": matches[0][0],
                "planned_center_m": position,
            })
    return {parent: rows[0] for parent, rows in targets.items() if len(rows) == 1}


def _legacy_mount_height_issue(index, camera, parent, axis, target, row, projections):
    if target is None or row["kind"] != "box":
        return None
    position = camera["position"]
    aim = camera["target"]
    planned = target["planned_center_m"]
    lateral = 1 - axis
    # Require a frontal shot aimed at the saved location. A small depth allowance
    # accommodates layout coordinates given just in front of the mounting surface.
    if (math.hypot(aim[lateral] - position[lateral], aim[2] - position[2])
            > .03 * abs(aim[axis] - position[axis])
            or abs(aim[lateral] - planned[lateral]) > .02
            or abs(aim[axis] - planned[axis]) > .1 or abs(aim[2] - planned[2]) > .02):
        return None
    bounds = row["initial_world_bounds_m"]
    center = [(low + high) / 2 for low, high in zip(bounds["min"], bounds["max"])]
    if (abs(center[lateral] - planned[lateral]) > .02 or abs(center[axis] - planned[axis]) > .1
            or bounds["min"][2] - _NEAR_ZERO <= planned[2] <= bounds["max"][2] + _NEAR_ZERO):
        return None
    return {
        "code": "camera_brief_target_height_mismatch", "path": f"/cameras/{index}/target",
        "basis": "saved_front_view_and_authored_mount_geometry", "severity": "error",
        "message": (f"The scene brief calls for a front view of {parent} at center height "
                    f"{planned[2]:.3f} m. Its authored center is {center[2]:.3f} m. Resolve the "
                    "mount's world height before capturing the required view."),
        "camera_id": camera.get("id", index), "mount_target_id": parent,
        "object_ids": [parent, *projections], **target,
        "authored_center_z_m": center[2], "mount_world_bounds_m": bounds,
        "object_projections": projections,
    }


def _targets(camera, groups):
    if required := camera.get("required_object_ids"):
        yield "declared_camera_targets", required, None, None
        return
    if camera.get("allow_external") or camera.get("role") == "external":
        return
    target = camera["target"]
    for parent, members, axis, face, low, high in groups:
        camera_side = camera["position"][axis] - target[axis]
        on_mount_side = camera_side > 0 if face == "max" else camera_side < 0
        if on_mount_side and all(low[k] - _NEAR_ZERO <= target[k] <= high[k] + _NEAR_ZERO
                                 for k in (0, 1)):
            yield "inferred_vertical_mount_group", members, parent, axis


def _framing_issues(index, camera, basis, targets, parent):
    path = f"/cameras/{index}/target"
    camera_id = camera.get("id", index)
    outside = [key for key, row in targets.items() if row["status"] == "outside_frame"]
    crosses = [key for key, row in targets.items() if row["status"] == "bounds_cross_frame"]
    if parent:
        if len(outside) + len(crosses) == len(targets):
            missed_group = len(outside) == len(targets)
            yield {
                "code": ("camera_mount_group_outside_frame" if missed_group
                         else "camera_mount_group_crosses_frame"),
                "path": path, "basis": basis, "severity": "warning",
                "message": ("This camera points toward the mounting group's horizontal footprint, "
                            + ("but all mounted objects are outside the image."
                               if missed_group else "but no mounted object's bounds fit in the image.")
                            + " Check the mounted objects' world heights and camera aim "
                              "against the scene brief."),
                "camera_id": camera_id, "mount_target_id": parent, "object_ids": list(targets),
                "outside_object_ids": outside, "bounds_cross_frame_object_ids": crosses,
                "object_projections": targets,
            }
        return
    for object_ids, severity, message in (
            ([key for key in outside if targets[key]["fixed_source_geometry"]], "error",
             "Required static targets are outside this camera's image. Aim at the targets' "
             "world-space bounds or widen the view."),
            ([key for key in outside if not targets[key]["fixed_source_geometry"]], "warning",
             "Required targets are outside the image at the preview placement. Confirm the "
             "render-time placement and framing."),
            (crosses, "warning",
             "Required targets' source bounds cross the image boundary. Check for clipping "
             "in this view.")):
        if object_ids:
            yield {
                "code": ("camera_required_target_outside_frame" if object_ids[0] in outside
                         else "camera_required_target_bounds_cross_frame"),
                "path": path, "basis": basis, "severity": severity, "message": message,
                "camera_id": camera_id, "object_ids": object_ids,
                "object_projections": {key: targets[key] for key in object_ids},
            }


def inspect_camera_framing(program, geometry, mounts, *, camera_indexes, brief=None):
    """Return checks and diagnostic arguments using validated cameras and source bounds.

    Bounds are a conservative 3D envelope. Separation proves an empty projection
    for fixed source geometry. Containment only checks framing. Occlusion,
    realized geometry, settling and image detail depend on capture evidence.
    """
    object_records = program.get("objects")
    objects = {obj["id"]: obj for obj in (object_records if isinstance(object_records, list) else [])
               if isinstance(obj, dict) and isinstance(obj.get("id"), str)}
    geometry = {row["object_id"]: row for row in geometry["objects"]}
    fixed = {key for key in geometry if _fixed_source(key, objects, geometry)}
    groups = list(_vertical_mount_groups(mounts, geometry, fixed))
    legacy_targets = _legacy_front_targets(brief, program.get("assumptions"), groups, objects)
    checks, issues = [], []
    for index in camera_indexes:
        camera = program["cameras"][index]
        for basis, object_ids, parent, axis in _targets(camera, groups):
            try:
                projection = _projection(camera)
            except ValueError:
                checks.append({"camera_index": index, "camera_id": camera.get("id", index),
                               "basis": basis, "status": "projection_unavailable"})
                break
            projections = {key: _target_projection(geometry.get(key), projection, key in fixed)
                           for key in object_ids}
            checks.append({"camera_index": index, "camera_id": camera.get("id", index),
                           "basis": basis, "mount_target_id": parent,
                           "projection_model": "perspective_square_image",
                           "occlusion": "requires_capture_evidence", "objects": projections})
            legacy_issue = _legacy_mount_height_issue(
                index, camera, parent, axis, legacy_targets[parent], geometry[parent], projections,
            ) if parent in legacy_targets else None
            if legacy_issue:
                issues.append(legacy_issue)
            else:
                issues.extend(_framing_issues(index, camera, basis, projections, parent))
    return checks, issues
