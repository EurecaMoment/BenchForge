"""Read measured geometry from the simulator's immutable flattened USD export."""

import hashlib
from pathlib import Path
import numpy as np


class NativeAssetGeometryError(ValueError):
    """Missing exported native geometry or colliders that scene layout cannot repair."""

    def __init__(self, identity, *, geometry_present, colliders_present):
        self.issues = [{
            "code": "native_asset_geometry_missing",
            "path": "/objects",
            "message": "Isaac Sim export did not provide measured geometry and enabled colliders for this native asset.",
            "object_ids": [identity],
            "basis": "isaac_sim_native_export",
            "severity": "error",
            "blocking": True,
            "repair_owner": "isaac_sim_execution",
            "retry_unchanged": False,
            "evidence": {"measured_geometry_present": geometry_present,
                         "enabled_colliders_present": colliders_present},
        }]
        super().__init__("Native asset requires measured geometry and enabled colliders: " + identity)


# 从原生导出中提取完整实体边界，拒绝用目录尺寸包络或截断数组替代测量。
def exported_entities(source, declared):
    """No catalog envelopes or truncated inspection arrays certify native bounds."""
    from pxr import Usd, UsdGeom, UsdPhysics

    source = Path(source)
    stage = Usd.Stage.Open(str(source))
    if not stage:
        raise ValueError("Native scene export could not be opened")
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    transforms = UsdGeom.XformCache(Usd.TimeCode.Default())
    results = {}
    for identity, entity in declared.items():
        root = stage.GetPrimAtPath(entity["prim_path"])
        if not root:
            raise ValueError("Native export omitted entity: " + identity)
        root_matrix = np.asarray(transforms.GetLocalToWorldTransform(root), dtype=float)
        axis_lengths = np.linalg.norm(root_matrix[:3, :3], axis=1)
        axes = root_matrix[:3, :3] / axis_lengths[:, None] if np.all(axis_lengths > 0) else None
        if axes is not None and not np.allclose(axes @ axes.T, np.eye(3), atol=1e-8, rtol=0):
            axes = None
        boxes, oriented_boxes, colliders = [], [], []
        for prim in Usd.PrimRange(root, Usd.TraverseInstanceProxies()):
            if (
                prim.HasAPI(UsdPhysics.CollisionAPI)
                and UsdPhysics.CollisionAPI(prim).GetCollisionEnabledAttr().Get()
            ):
                colliders.append(str(prim.GetPath()))
            if not prim.IsA(UsdGeom.Boundable):
                continue
            matrix = np.asarray(transforms.GetLocalToWorldTransform(prim), dtype=float)
            if prim.IsA(UsdGeom.PointBased):
                points = np.asarray(UsdGeom.PointBased(prim).GetPointsAttr().Get(), dtype=float)
            else:
                extent = UsdGeom.Boundable.ComputeExtentFromPlugins(
                    UsdGeom.Boundable(prim), Usd.TimeCode.Default()
                )
                if extent is None or len(extent) != 2:
                    raise ValueError(
                        "Native geometry omitted measured extent: " + str(prim.GetPath())
                    )
                from itertools import product

                points = np.asarray(list(product(*zip(*extent))), dtype=float)
            if (
                points.ndim != 2
                or points.shape[1] != 3
                or not len(points)
                or not np.isfinite(points).all()
            ):
                raise ValueError("Native geometry has no finite points: " + str(prim.GetPath()))
            world = points @ matrix[:3, :3] + matrix[3, :3]
            boxes.append((world.min(axis=0), world.max(axis=0)))
            if axes is not None:
                coordinates = world @ axes.T
                oriented_boxes.append((coordinates.min(axis=0), coordinates.max(axis=0)))
        if not boxes or not colliders:
            raise NativeAssetGeometryError(identity, geometry_present=bool(boxes),
                                           colliders_present=bool(colliders))
        low, high = (
            np.min([row[0] for row in boxes], axis=0),
            np.max([row[1] for row in boxes], axis=0),
        )
        if not np.isfinite([low, high]).all() or np.any(high <= low):
            raise ValueError("Native asset bounds must have finite positive extent: " + identity)
        results[identity] = {
            **entity,
            "world_transform": root_matrix.tolist(),
            "world_transform_convention": "USD row-vector matrix; translation in last row; local to world meters",
            "world_aabb": {"min": low.tolist(), "max": high.tolist()},
            "current_center": ((low + high) / 2).tolist(),
            "settled_center": ((low + high) / 2).tolist(),
            "collision": {"paths": colliders, "source": "scene.export after physics.step"},
            "geometry_evidence": {
                "source": "native_flattened_usd",
                "sha256": digest,
                "file": source.name,
                "parts": len(boxes),
            },
        }
        if oriented_boxes:
            oriented_low = np.min([row[0] for row in oriented_boxes], axis=0)
            oriented_high = np.max([row[1] for row in oriented_boxes], axis=0)
            results[identity]["world_obb"] = {
                "center": (((oriented_low + oriented_high) / 2) @ axes).tolist(),
                "half_extents": ((oriented_high - oriented_low) / 2).tolist(),
                "axes": axes.tolist(),
            }
    return results


def _collision_points(stage, root_path, transforms):
    """Read authored collision surfaces under the final native world transforms."""
    from pxr import Usd, UsdGeom, UsdPhysics

    root = stage.GetPrimAtPath(root_path)
    if not root:
        return None
    points, triangles, paths, approximations = [], [], [], []
    offset = 0
    for prim in Usd.PrimRange(root, Usd.TraverseInstanceProxies()):
        collider = prim
        enabled = False
        while collider and collider.GetPath().HasPrefix(root.GetPath()):
            if collider.HasAPI(UsdPhysics.CollisionAPI):
                enabled = bool(UsdPhysics.CollisionAPI(collider).GetCollisionEnabledAttr().Get())
                break
            collider = collider.GetParent()
        if not enabled:
            continue
        if prim.IsA(UsdGeom.Mesh):
            mesh = UsdGeom.Mesh(prim)
            local = np.asarray(mesh.GetPointsAttr().Get(), dtype=float)
            counts = np.asarray(mesh.GetFaceVertexCountsAttr().Get(), dtype=np.int64)
            indices = np.asarray(mesh.GetFaceVertexIndicesAttr().Get(), dtype=np.int64)
            if local.ndim != 2 or local.shape[1] != 3 or not len(local) or not np.isfinite(local).all():
                raise ValueError('Collision mesh has invalid native points: ' + str(prim.GetPath()))
            if counts.sum() != len(indices) or np.any(counts < 3) or np.any(indices < 0) or np.any(indices >= len(local)):
                raise ValueError('Collision mesh has invalid native faces: ' + str(prim.GetPath()))
            starts = np.cumsum(counts) - counts
            repeats = counts - 2
            first = np.repeat(starts, repeats)
            within = np.arange(len(first)) - np.repeat(np.cumsum(repeats) - repeats, repeats)
            faces = indices[np.column_stack((first, first + within + 1, first + within + 2))]
            approximation = UsdPhysics.MeshCollisionAPI(prim).GetApproximationAttr().Get()
        elif prim.IsA(UsdGeom.Cube):
            size = float(UsdGeom.Cube(prim).GetSizeAttr().Get())
            local = np.array([[-1,-1,-1],[1,-1,-1],[1,1,-1],[-1,1,-1],
                              [-1,-1,1],[1,-1,1],[1,1,1],[-1,1,1]], dtype=float) * size / 2
            faces = np.array([[0,2,1],[0,3,2],[4,5,6],[4,6,7],[0,1,5],[0,5,4],
                              [1,2,6],[1,6,5],[2,3,7],[2,7,6],[3,0,4],[3,4,7]])
            approximation = 'none'
        else:
            continue
        matrix = np.asarray(transforms.GetLocalToWorldTransform(prim), dtype=float)
        world = local @ matrix[:3, :3] + matrix[3, :3]
        points.append(world)
        triangles.append(faces + offset)
        paths.append(str(prim.GetPath()))
        approximations.append(str(approximation or 'none'))
        offset += len(world)
    if not points:
        return None
    return {'points': np.concatenate(points), 'faces': np.concatenate(triangles),
            'paths': paths, 'approximations': approximations}


def _bottom_samples(points, gap):
    """Keep actual lowest mesh vertices across a deterministic footprint grid."""
    low = points.min(axis=0)
    selected = points[points[:, 2] <= low[2] + gap]
    span = np.maximum(np.ptp(selected[:, :2], axis=0), 1.e-8)
    cells = np.minimum(((selected[:, :2] - selected[:, :2].min(axis=0)) / span * 16).astype(int), 15)
    keys = cells[:, 0] + 16 * cells[:, 1]
    order = np.lexsort((selected[:, 2], keys))
    ordered = keys[order]
    first = np.r_[True, ordered[1:] != ordered[:-1]]
    return selected[order[first]]


def _contact_patch_area(points):
    """Measure the XY convex hull of actual near-contact samples."""
    values = sorted(set(map(tuple, np.asarray(points)[:, :2])))
    if len(values) < 3:
        return 0.
    def cross(a, b, c):
        return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])
    lower, upper = [], []
    for point in values:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    for point in reversed(values):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    hull = np.asarray(lower[:-1] + upper[:-1])
    return float(abs(np.sum(hull[:, 0] * np.roll(hull[:, 1], -1)
                            - hull[:, 1] * np.roll(hull[:, 0], -1))) / 2)


def _surface_contacts(samples, parent, gap):
    """Measure vertical distances to actual projected collision triangles."""
    triangles = parent['points'][parent['faces']]
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    lower, upper = samples.min(axis=0), samples.max(axis=0)
    candidates = np.all(high[:, :2] >= lower[:2], axis=1) & np.all(low[:, :2] <= upper[:2], axis=1)
    candidates &= (high[:, 2] >= lower[2] - gap) & (low[:, 2] <= upper[2] + gap)
    triangles, low, high = triangles[candidates], low[candidates], high[candidates]
    contacts = []
    for point in samples:
        covering = np.all(low[:, :2] <= point[:2] + 1.e-8, axis=1) & np.all(high[:, :2] >= point[:2] - 1.e-8, axis=1)
        faces = triangles[covering]
        if not len(faces):
            continue
        a, b, c = faces[:, 0], faces[:, 1], faces[:, 2]
        ab, ac = b - a, c - a
        determinant = ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]
        nonvertical = np.abs(determinant) > 1.e-14
        a, ab, ac, determinant = a[nonvertical], ab[nonvertical], ac[nonvertical], determinant[nonvertical]
        delta = point[:2] - a[:, :2]
        u = (delta[:, 0] * ac[:, 1] - delta[:, 1] * ac[:, 0]) / determinant
        v = (ab[:, 0] * delta[:, 1] - ab[:, 1] * delta[:, 0]) / determinant
        inside = (u >= -1.e-7) & (v >= -1.e-7) & (u + v <= 1 + 1.e-7)
        heights = a[:, 2] + u * ab[:, 2] + v * ac[:, 2]
        distances = point[2] - heights
        near = inside & (distances >= -.004) & (distances <= gap)
        if np.any(near):
            distance = distances[near][np.argmin(np.abs(distances[near]))]
            contacts.append({'child_point_m': point.tolist(),
                             'support_point_m': [float(point[0]), float(point[1]), float(point[2] - distance)],
                             'vertical_gap_m': float(distance)})
    return contacts, int(len(triangles))


def measure_support_surfaces(source, entities, program, *, tolerance=.04, child_ids=None):
    """Bind mesh support measurements to the actual post-physics exported geometry.

    Bounds only restrict candidate triangles. Positive evidence requires actual
    near-contact mesh samples forming a nonzero contact footprint.
    """
    from pxr import Usd, UsdGeom

    objects = [obj for obj in program['objects']
               if obj.get('support') in entities and obj['id'] in entities
               and (child_ids is None or obj['id'] in child_ids)]
    if not objects:
        return {}
    source = Path(source)
    stage = Usd.Stage.Open(str(source))
    if not stage:
        raise ValueError('Native support export could not be opened')
    if abs(UsdGeom.GetStageMetersPerUnit(stage) - 1.) > 1.e-9:
        raise ValueError('Native support measurements require the capture stage in meters')
    transforms = UsdGeom.XformCache(Usd.TimeCode.Default())
    geometry, measurements = {}, {}
    by_id = {obj['id']: obj for obj in program['objects']}
    for obj in objects:
        child, parent = obj['id'], obj.get('support')
        if parent not in entities or child not in entities:
            continue
        parent_parts = entities[parent].get('geometry_parts', {}).get('parts', [])
        if parent_parts and not any(part.get('shape') == 'mesh' for part in parent_parts):
            continue
        for identity in (child, parent):
            if identity not in geometry:
                geometry[identity] = _collision_points(stage, entities[identity]['prim_path'], transforms)
            prim = stage.GetPrimAtPath(entities[identity]['prim_path'])
            matrix = np.asarray(transforms.GetLocalToWorldTransform(prim))
            if not np.allclose(matrix, entities[identity].get('world_transform'), rtol=0, atol=1.e-6):
                raise ValueError('Exported support pose differs from native inspection: ' + identity)
        child_geometry, parent_geometry = geometry[child], geometry[parent]
        if child_geometry is None or parent_geometry is None:
            continue
        if any(approximation != 'none' for approximation in parent_geometry['approximations']):
            continue
        samples = _bottom_samples(child_geometry['points'], tolerance)
        contacts, candidate_faces = _surface_contacts(samples, parent_geometry, tolerance)
        area = _contact_patch_area([item['child_point_m'] for item in contacts]) if contacts else 0.
        measurements[child] = {
            'source': 'native_flattened_collision_triangles', 'file': source.name,
            'child': child, 'support': parent, 'child_prim_path': entities[child]['prim_path'],
            'support_prim_path': entities[parent]['prim_path'],
            'child_world_transform': [list(row) for row in entities[child]['world_transform']],
            'support_world_transform': [list(row) for row in entities[parent]['world_transform']],
            'child_collision_paths': child_geometry['paths'],
            'support_collision_paths': parent_geometry['paths'],
            'contact_tolerance_m': tolerance, 'sample_count': int(len(samples)),
            'candidate_triangle_count': candidate_faces, 'near_contact_samples': contacts,
            'contact_patch_area_m2': area, 'touch_tolerance_m': .004,
            'passed': len(contacts) >= 3 and area > 1.e-8
                      and min(abs(item['vertical_gap_m']) for item in contacts) <= .004,
            'basis': 'actual collision-mesh vertices and triangle intersections at the post-physics poses',
        }
    return measurements
