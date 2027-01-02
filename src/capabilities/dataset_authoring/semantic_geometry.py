"""Independent semantic witnesses evaluated on an admitted simulation layer."""
import re

import numpy as np

from capabilities import legacy_input as historic


def seat_front(points):
    """Require a broad level seat and a single tall back spanning its width."""
    if points.ndim != 2 or points.shape[1] != 3 or len(points) < 100 or not np.isfinite(points).all():
        return None
    size = np.ptp(points, axis=0)
    if min(size) <= 0:
        return None
    x, y, z = ((points - points.min(axis=0)) / size).T
    top = z > 0.82
    if top.sum() < 40:
        return None
    # The seat must extend across both axes at a common intermediate height.
    middle = (x > .18) & (x < .82) & (y > .18) & (y < .82) & (z > .24) & (z < .70)
    if middle.sum() < 64:
        return None
    counts, edges = np.histogram(z[middle], bins=23, range=(.24, .70))
    height = edges[counts.argmax()] + .01
    seat = middle & (np.abs(z - height) < .035)
    cells, _, _ = np.histogram2d(x[seat], y[seat], bins=5, range=((.18, .82), (.18, .82)))
    if np.count_nonzero(cells) < 20:
        return None
    directions = []
    for depth, width, front in ((x, y, [1, 0, 0]), (y, x, [0, 1, 0])):
        if np.ptp(width[top]) < .55:
            continue
        for sign in (1, -1):
            distance = depth if sign == 1 else 1 - depth
            if distance[top].max() > .30:
                continue
            # Require an upright continuous back above the seat, not a floating rail.
            back = (distance < .30) & (z >= height) & (z < .92)
            bands = np.histogram(z[back], bins=6, range=(height, .92))[0]
            if bands.min() >= 6:
                directions.append(sign * np.asarray(front))
    return directions[0] if len(directions) == 1 else None


def verified_front(prim, row):
    """Only classify named seating with unambiguous geometry in the object's own frame."""
    if row.get('kind') != 'mesh' or row.get('dynamic') is not False:
        return None
    label = str(row.get('label', '')).casefold()
    if not re.search(rf'\b(?:armchair|chair|sofa|couch)\b|{historic.chair_short}|{historic.sofa}', label):
        return None
    from pxr import UsdGeom

    meshes = [child for child in prim.GetChildren() if child.IsA(UsdGeom.Mesh)
              and UsdGeom.Imageable(child).ComputePurpose() in ('default', 'render')
              and UsdGeom.Imageable(child).ComputeVisibility() != 'invisible']
    if len(meshes) != 1:
        return None
    mesh = UsdGeom.Mesh(meshes[0])
    if mesh.GetPointsAttr().ValueMightBeTimeVarying() or mesh.GetResetXformStack():
        return None
    transform = np.asarray(mesh.GetLocalTransformation())
    xyz = np.asarray(mesh.GetPointsAttr().Get())
    if xyz.ndim != 2 or xyz.shape[1] != 3 or not len(xyz):
        return None
    local = xyz @ transform[:3, :3] + transform[3, :3]
    if not np.allclose(np.ptp(local, axis=0), row['size'], rtol=.01, atol=.001):
        return None
    return seat_front(local)
