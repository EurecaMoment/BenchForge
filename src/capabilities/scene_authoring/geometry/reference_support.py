"""Local support placement for an image-derived draft using its frozen camera."""
import math

import numpy as np

from capabilities.scene_authoring.geometry.reference_layout import scene_camera_calibration
from capabilities.scene_authoring.geometry.support_graph import objects_in_support_order


_LOCAL_SHIFT_M = .25
_CLEARANCE_M = .005


def _yaw(degrees):
    angle = math.radians(degrees or 0)
    cosine, sine = math.cos(angle), math.sin(angle)
    return np.array(((cosine, -sine), (sine, cosine)), dtype=float)


def _project(world, origin, rotation, lens):
    camera = (world - origin) @ rotation
    if camera[2] <= 0:
        return None
    pixel = lens @ camera
    return np.array((pixel[0] / pixel[2], pixel[1] / pixel[2], camera[2]))


def _mask_observation(row, size):
    mask = row.get("mask") or {}
    center = np.asarray(mask.get("center_px", []), dtype=float)
    bounds = np.asarray(mask.get("bbox_xyxy_px", []), dtype=float)
    if (center.shape != (2,) or bounds.shape != (4,) or not np.isfinite(center).all()
            or not np.isfinite(bounds).all() or (center < 0).any() or (center > size).any()):
        return None
    reliable = not row.get("occluded_by") and (bounds[:2] >= 1).all() and (
        bounds[2:] <= np.asarray(size) - 1).all()
    return center, bounds, reliable


def _order_preserved(key, before, after, pixels, observations, rows):
    front = rows[key].get("occluded_by") or ()
    for other, projection in pixels.items():
        if key == other or projection is None:
            continue
        if ((other in front and before[2] >= projection[2] and after[2] < projection[2])
                or (key in (rows.get(other, {}).get("occluded_by") or ())
                    and before[2] <= projection[2] and after[2] > projection[2])):
            return False
        if other not in observations:
            continue
        observed = observations[key][1]
        peer = observations[other][1]
        # Preserve ordering of distinct visible silhouettes in the fixed image.
        for axis in (0, 1):
            if ((observed[axis + 2] < peer[axis] and before[axis] <= projection[axis] < after[axis])
                    or (peer[axis + 2] < observed[axis]
                        and after[axis] < projection[axis] <= before[axis])):
                return False
    return True


def _introduces_overlap(key, proposed, centers, half_sizes, supports):
    half = half_sizes[key]
    original = centers[key]
    for other, center in centers.items():
        if key == other or supports[key] != supports[other]:
            continue
        extent = half + half_sizes[other]
        old = np.maximum(extent - np.abs(original - center), 0)
        new = np.maximum(extent - np.abs(proposed - center), 0)
        # These are conservative envelopes. They serve only to reject a proposed new overlap.
        if np.min(new) > _CLEARANCE_M and np.prod(new) > np.prod(old) + 1e-8:
            return True
    return False


def refine_reference_supports(objects, rows, camera, image_size):
    """Change draft XY only when a nearby support fit respects the reference projection.

    Input sizes come from the registered mesh extents and the draft transforms.
    Their footprints are outer bounds. Native acceptance measures contact, collision
    and visibility independently after this draft is authored.
    """
    if not image_size:
        return []
    calibration = scene_camera_calibration(camera, image_size)
    pose = np.asarray(calibration["camera_to_world"], dtype=float)
    lens = np.asarray(calibration["intrinsics_px"], dtype=float)
    origin, rotation = pose[:3, 3], pose[:3, :3]
    inverse_lens = np.linalg.inv(lens)
    by_id = {obj["id"]: obj for obj in objects}
    row_by_id = {row["object_id"]: row for row in rows if row["object_id"] in by_id}
    supports = {obj["id"]: obj["support"] for obj in objects}
    supporting = set(supports.values())
    bases, centers, half_sizes, axes = {}, {}, {}, {}
    ordered = objects_in_support_order(objects)
    for obj in ordered:
        key = obj["id"]
        base = bases.get(obj["support"], 0.) + obj["base_z"]
        bases[key] = base + obj["size"][2]
        centers[key] = np.array((*obj["xy"], base + obj["size"][2] / 2), dtype=float)
        axes[key] = _yaw(obj.get("yaw_deg", 0.))
        half = np.asarray(obj["size"], dtype=float) / 2
        half_sizes[key] = np.array((*(np.abs(axes[key]) @ half[:2]), half[2]))
    observations = {key: observation for key, row in row_by_id.items()
                    if (observation := _mask_observation(row, image_size)) is not None}
    pixels = {key: _project(centers[key], origin, rotation, lens) for key in by_id}
    notes = []
    for obj in ordered:
        key, parent = obj["id"], obj["support"]
        # A support may carry a subtree. Leave its authored anchor and all unrelated
        # objects in place. The synthesized floor already covers its intended bounds.
        if (key in supporting or parent not in row_by_id or by_id[parent]["kind"] != "mesh"
                or key not in observations or pixels[key] is None):
            continue
        original = centers[key]
        parent_center = centers[parent]
        parent_axes = axes[parent]
        local = (original[:2] - parent_center[:2]) @ parent_axes
        parent_half = np.asarray(by_id[parent]["size"][:2]) / 2
        child_half = np.abs(parent_axes.T @ axes[key]) @ (np.asarray(obj["size"][:2]) / 2)
        feasible = parent_half - child_half - _CLEARANCE_M
        gap = float(np.max(np.abs(local) - parent_half - child_half))
        fit_needed = gap > .01
        anchor, bounds, reliable = observations[key]
        before = pixels[key]
        pixel_error = np.linalg.norm(before[:2] - anchor)
        pixel_tolerance = max(5., .15 * min(bounds[2:] - bounds[:2]))
        if not fit_needed and (not reliable or pixel_error <= pixel_tolerance):
            continue
        if np.min(feasible) < 0:
            notes.append(f"{key}: source footprint cannot fit inside support {parent} bounds; "
                         "inspect the original asset and support.")
            continue
        ray = rotation @ (inverse_lens @ np.array((*anchor, 1.)))
        destinations = [local]
        if abs(ray[2]) > 1e-8 and (distance := (original[2] - origin[2]) / ray[2]) > 0:
            ray_xy = origin[:2] + distance * ray[:2]
            desired = (ray_xy - parent_center[:2]) @ parent_axes
            minimum = np.clip(local, -feasible, feasible)
            destinations.extend(minimum + fraction * (desired - minimum)
                                for fraction in (.25, .5, .75, 1.))
            direction = np.clip(desired, -feasible, feasible) - minimum
            available = _LOCAL_SHIFT_M - float(np.linalg.norm(minimum - local))
            length = float(np.linalg.norm(direction))
            if available > 0 and length > 1e-8:
                reach = min(length, available * .999) / length
                destinations.extend(minimum + fraction * reach * direction
                                    for fraction in (.25, .5, .75, 1.))
        best = None
        for destination in destinations:
            candidate_xy = parent_center[:2] + parent_axes @ np.clip(destination, -feasible, feasible)
            move = float(np.linalg.norm(candidate_xy - original[:2]))
            if not 1e-5 < move <= _LOCAL_SHIFT_M:
                continue
            candidate = np.array((*candidate_xy, original[2]))
            after = _project(candidate, origin, rotation, lens)
            if after is None or (after[:2] < 0).any() or (after[:2] > image_size).any():
                continue
            error = float(np.linalg.norm(after[:2] - anchor))
            allowed_error = pixel_error + 2. if fit_needed else pixel_error - pixel_tolerance
            if (error > allowed_error or not _order_preserved(
                    key, before, after, pixels, observations, row_by_id) or
                    _introduces_overlap(key, candidate, centers, half_sizes, supports)):
                continue
            ranking = (error + 12. * move, move)
            if best is None or ranking < best[0]:
                best = ranking, candidate, after, error
        if best is None:
            if fit_needed:
                notes.append(f"{key}: source footprint is {gap:.3f} m outside declared support "
                             f"{parent}; inspect the reference and support geometry.")
            else:
                notes.append(f"{key}: retained its position on {parent}; no local candidate "
                             f"reduced the {pixel_error:.1f} px reprojection error while preserving "
                             "support bounds, overlap and reference order.")
            continue
        (_, move), candidate, after, error = best
        centers[key], pixels[key] = candidate, after
        obj["xy"] = candidate[:2].tolist()
        notes.append(f"{key}: moved {move:.3f} m within support {parent} bounds under the original "
                     f"camera; center reprojection error changed from {pixel_error:.1f} to {error:.1f} px.")
    return notes
