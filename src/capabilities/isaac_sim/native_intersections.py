"""Narrow-phase witnesses from native collision triangles in a frozen USD."""
from itertools import combinations
from pathlib import Path

import numpy as np

from capabilities.isaac_sim.native_geometry import _collision_points
from service_access.request_context import check_cancelled


def candidate_pairs(entities, program):
    objects = {obj['id']: obj for obj in program['objects']}
    for left, right in combinations(objects, 2):
        if any(key not in entities or objects[key]['dynamic'] for key in (left, right)):
            continue
        if not any(objects[key]['kind'] == 'mesh' for key in (left, right)):
            continue
        a = entities[left].get('world_aabb')
        b = entities[right].get('world_aabb')
        if a and b and all(min(a['max'][i], b['max'][i]) - max(a['min'][i], b['min'][i]) > .02 for i in range(3)):
            yield left, right


class TriangleBounds:
    leaf_size = 16

    def __init__(self, triangles, triangle_indices=None, *, bounds=None):
        self.triangles = triangles
        self.triangle_indices = triangle_indices
        self.lower, self.upper = bounds if bounds is not None else (
            triangles.min(axis=1), triangles.max(axis=1))
        # Sort once in spatial order, then reduce the leaf bounds bottom-up.
        # The sort affects traversal only; every overlap still uses exact bounds.
        order = self.spatial_order()
        starts = np.arange(0, len(order), self.leaf_size)
        leaf_count = len(starts)
        padding = np.full(leaf_count * self.leaf_size - len(order), -1, dtype=order.dtype)
        self.leaf_indices = np.concatenate((order, padding)).reshape(leaf_count, self.leaf_size)
        counts = [leaf_count]
        while counts[-1] > 1:
            counts.append((counts[-1] + 1) // 2)
        total = sum(counts)
        self.root = total - 1
        self.node_lower = np.empty((total, 3))
        self.node_upper = np.empty_like(self.node_lower)
        self.node_lower[:leaf_count] = np.minimum.reduceat(self.lower[order], starts, axis=0)
        self.node_upper[:leaf_count] = np.maximum.reduceat(self.upper[order], starts, axis=0)
        self.children = np.full((total, 2), -1, dtype=np.intp)
        self.leaves = np.full(total, -1, dtype=np.intp)
        self.leaves[:leaf_count] = np.arange(leaf_count)
        offset = 0
        for count, parents in zip(counts, counts[1:]):
            end = offset + count
            first = np.arange(offset, end, 2)
            second = np.minimum(first + 1, end - 1)
            self.node_lower[end:end + parents] = np.minimum(self.node_lower[first], self.node_lower[second])
            self.node_upper[end:end + parents] = np.maximum(self.node_upper[first], self.node_upper[second])
            self.children[end:end + parents, 0] = first
            # An odd last node has one child. Keep an invalid index for its empty sibling.
            self.children[end:end + parents, 1] = np.where(first == second, -1, second)
            offset = end
        self.node_span = (self.node_upper - self.node_lower).max(axis=1)

    def spatial_order(self):
        def spread(bits):
            bits = (bits | (bits << 16)) & 0x030000ff
            bits = (bits | (bits << 8)) & 0x0300f00f
            bits = (bits | (bits << 4)) & 0x030c30c3
            return (bits | (bits << 2)) & 0x09249249

        codes = np.zeros(len(self.triangles), dtype=np.uint32)
        for axis in range(3):
            centers = (self.lower[:, axis] + self.upper[:, axis]) / 2
            centers -= centers.min()
            span = centers.max()
            if span:
                quantized = np.minimum(centers * (1023 / span), 1023).astype(np.uint32)
                codes |= spread(quantized) << axis
        return np.argsort(codes, kind='stable')


def _crossing(segments, surfaces):
    """Find an edge interior crossing a triangle interior, excluding contact."""
    epsilon = 1e-8
    v0, v1, v2 = surfaces.transpose(1, 0, 2)
    edge1, edge2 = v1 - v0, v2 - v0
    for i in range(3):
        start = segments[:, i]
        direction = segments[:, (i + 1) % 3] - start
        pvec = np.cross(direction, edge2)
        det = np.einsum('ij,ij->i', edge1, pvec)
        valid = np.abs(det) > 1e-12
        inverse = np.divide(1., det, out=np.zeros_like(det), where=valid)
        tvec = start - v0
        u = np.einsum('ij,ij->i', tvec, pvec) * inverse
        qvec = np.cross(tvec, edge1)
        v = np.einsum('ij,ij->i', direction, qvec) * inverse
        t = np.einsum('ij,ij->i', edge2, qvec) * inverse
        hit = np.flatnonzero(valid & (u > epsilon) & (v > epsilon) & (u + v < 1 - epsilon)
                             & (t > epsilon) & (t < 1 - epsilon))
        if len(hit):
            j = hit[0]
            return j, start[j] + t[j] * direction[j]
    return None


def triangle_crossing(left, right, *, stop=None):
    """Batch the exact broad and narrow phases, bounding temporary pair arrays."""
    stack = [np.array([[left.root, right.root]], dtype=np.intp)]
    tested = 0
    batch_size = 256
    while stack:
        check_cancelled(stop, 'native collision verification')
        pairs = stack.pop()
        a, b = pairs[np.all(pairs >= 0, axis=1)].T
        low_a, high_a = left.node_lower[a], left.node_upper[a]
        low_b, high_b = right.node_lower[b], right.node_upper[b]
        overlaps = np.all(np.maximum(low_a, low_b) <= np.minimum(high_a, high_b), axis=1)
        # A common axis-aligned plane has zero determinant in both directions.
        coplanar = np.any((low_a == high_a) & (low_b == high_b) & (low_a == low_b), axis=1)
        a, b = a[overlaps & ~coplanar], b[overlaps & ~coplanar]
        a_leaf, b_leaf = left.leaves[a], right.leaves[b]
        leaf_pair = (a_leaf >= 0) & (b_leaf >= 0)
        if leaf_pair.any():
            i = np.repeat(left.leaf_indices[a_leaf[leaf_pair]], right.leaf_size, axis=1).ravel()
            j = np.tile(right.leaf_indices[b_leaf[leaf_pair]], (1, left.leaf_size)).ravel()
            valid = (i >= 0) & (j >= 0)
            i, j = i[valid], j[valid]
            close = np.all(np.maximum(left.lower[i], right.lower[j]) <=
                           np.minimum(left.upper[i], right.upper[j]), axis=1)
            i, j = i[close], j[close]
            tested += int(len(i))
            x, y = left.triangles[i], right.triangles[j]
            witness = _crossing(x, y) or _crossing(y, x)
            if witness is not None:
                index, point = witness
                left_index, right_index = i[index], j[index]
                if left.triangle_indices is not None:
                    left_index = left.triangle_indices[left_index]
                if right.triangle_indices is not None:
                    right_index = right.triangle_indices[right_index]
                return {'status': 'crossing', 'candidate_pairs_tested': tested,
                        'collision_triangle_indices': [int(left_index), int(right_index)],
                        'intersection_point_m': point.tolist()}
        a, b = a[~leaf_pair], b[~leaf_pair]
        split_left = (left.leaves[a] < 0) & ((right.leaves[b] >= 0) |
                                            (left.node_span[a] >= right.node_span[b]))
        children = np.stack((
            np.where(split_left[:, None], left.children[a], a[:, None]),
            np.where(split_left[:, None], b[:, None], right.children[b]),
        ), axis=-1).reshape(-1, 2)
        stack.extend(children[start:start + batch_size] for start in range(0, len(children), batch_size))
    return {'status': 'no_interior_crossing_found', 'candidate_pairs_tested': tested}


class CollisionMesh:
    """Keep full geometry, indexing only faces that can meet a queried collider."""

    chunk_size = 131072

    def __init__(self, geometry, stop):
        self.points, self.faces = geometry['points'], geometry['faces']
        self.bounds = (self.points.min(axis=0), self.points.max(axis=0))
        self.full = None
        self.face_bounds = None
        if len(self.faces) <= self.chunk_size:
            self.full = TriangleBounds(self.points[self.faces])
        else:
            low = np.empty((len(self.faces), 3), dtype=self.points.dtype)
            high = np.empty_like(low)
            for start in range(0, len(self.faces), self.chunk_size):
                check_cancelled(stop, 'native collision bounds')
                end = start + self.chunk_size
                triangles = self.points[self.faces[start:end]]
                low[start:end], high[start:end] = triangles.min(axis=1), triangles.max(axis=1)
            self.face_bounds = low, high

    def near(self, bounds):
        if self.full is not None:
            return self.full
        low, high = self.face_bounds
        minimum, maximum = bounds
        indices = np.flatnonzero(np.all(low <= maximum, axis=1) & np.all(high >= minimum, axis=1))
        if len(indices) == len(self.faces):
            self.full = TriangleBounds(self.points[self.faces], bounds=self.face_bounds)
            self.face_bounds = None
            return self.full
        if len(indices):
            return TriangleBounds(self.points[self.faces[indices]], triangle_indices=indices,
                                  bounds=(low[indices], high[indices]))


def measure_intersections(source, entities, pairs, *, stop=None):
    if not pairs:
        return []
    from pxr import Usd, UsdGeom
    stage = Usd.Stage.Open(str(source))
    if not stage or abs(UsdGeom.GetStageMetersPerUnit(stage) - 1) > 1e-9:
        raise ValueError('Native collision intersection requires a meter-scale export')
    transforms = UsdGeom.XformCache(Usd.TimeCode.Default())
    meshes, result = {}, []
    for pair in pairs:
        check_cancelled(stop, 'native collision verification')
        for key in pair:
            if key in meshes:
                continue
            entity = entities[key]
            prim = stage.GetPrimAtPath(entity['prim_path'])
            matrix = np.asarray(transforms.GetLocalToWorldTransform(prim))
            if not np.allclose(matrix, entity['world_transform'], rtol=0, atol=1e-6):
                raise ValueError('Exported collision pose differs from native inspection: ' + key)
            geometry = _collision_points(stage, entity['prim_path'], transforms)
            meshes[key] = None
            if geometry and len(geometry['faces']) and all(
                    approximation == 'none' for approximation in geometry['approximations']):
                meshes[key] = CollisionMesh(geometry, stop)
        left, right = (meshes[key] for key in pair)
        if left is None or right is None:
            measured = {'status': 'collision_triangles_unavailable'}
        else:
            left_bounds, right_bounds = left.near(right.bounds), right.near(left.bounds)
            measured = (triangle_crossing(left_bounds, right_bounds, stop=stop)
                        if left_bounds is not None and right_bounds is not None
                        else {'status': 'no_interior_crossing_found', 'candidate_pairs_tested': 0})
        result.append({'object_ids': list(pair), 'file': Path(source).name,
                       'basis': 'native_collision_triangle_interiors', **measured})
    return result
