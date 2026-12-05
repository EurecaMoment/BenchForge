"""C07-T01 metric extents from the reviewed settled scene's polygon surfaces."""
from functools import lru_cache
import math
from pathlib import Path

import numpy as np

from storage.artifacts import read


@lru_cache(maxsize=32)
def _mesh_lengths(path, version, prim_path, settled_transform):
    from pxr import Sdf, Usd, UsdGeom, UsdSkel

    layer = Sdf.Layer.FindOrOpen(str(path))
    if not layer or layer.subLayerPaths or layer.GetExternalReferences():
        raise ValueError('Local-axis replay needs a self-contained flattened polygon layer')
    stage = Usd.Stage.Open(layer, load=Usd.Stage.LoadNone)
    root = stage.GetPrimAtPath(prim_path)
    if not root:
        raise ValueError('The measured object is absent from the accepted geometry')
    time = Usd.TimeCode.Default()
    transforms = UsdGeom.XformCache(time)
    root_matrix = np.asarray(transforms.GetLocalToWorldTransform(root))
    if not np.allclose(root_matrix, np.asarray(settled_transform).reshape(4, 4), rtol=1e-5, atol=1e-5):
        raise ValueError('Accepted mesh transform differs from the recorded settled object')
    basis = root_matrix[:3, :3]
    scale = np.linalg.norm(basis, axis=1)
    if not np.all(np.isfinite(scale) & (scale > 0)):
        raise ValueError('The measured object has degenerate local axes')
    axes = basis / scale[:, None]
    if not np.allclose(axes @ axes.T, np.eye(3), atol=1e-7):
        raise ValueError('The measured object must have unambiguous orthogonal local axes')
    low, high = np.full(3, np.inf), np.full(3, -np.inf)
    for prim in Usd.PrimRange(root, Usd.TraverseInstanceProxies()):
        if not prim.IsA(UsdGeom.Boundable):
            continue
        image = UsdGeom.Imageable(prim)
        if image.ComputeVisibility(time) == 'invisible' or image.ComputePurpose() not in ('default', 'render'):
            continue
        mesh = UsdGeom.Mesh(prim)
        if (not mesh or mesh.GetSubdivisionSchemeAttr().Get() != 'none'
                or UsdSkel.BindingAPI(prim).GetInheritedSkeleton()
                or mesh.GetPointsAttr().ValueMightBeTimeVarying()):
            raise ValueError('Native axis measurement requires settled, undeformed polygon geometry')
        points = np.asarray(mesh.GetPointsAttr().Get(), dtype=float)
        indices = np.asarray(mesh.GetFaceVertexIndicesAttr().Get(), dtype=int)
        counts = np.asarray(mesh.GetFaceVertexCountsAttr().Get(), dtype=int)
        if (points.ndim != 2 or points.shape[1] != 3 or counts.ndim != 1 or (counts < 3).any()
                or counts.sum() != indices.size or (indices < 0).any() or (indices >= len(points)).any()):
            raise ValueError('Native mesh has invalid face topology')
        holes = mesh.GetHoleIndicesAttr().Get()
        if holes:
            indices = indices[np.repeat(~np.isin(np.arange(len(counts)), holes), counts)]
        if not indices.size:
            continue
        matrix = np.asarray(transforms.GetLocalToWorldTransform(prim))
        # USD uses row vectors. Project the actual face vertices onto unit
        # object axes in world space so physical scale survives parent transforms.
        xyz = points[np.unique(indices)]
        projected = xyz @ (matrix[:3, :3] @ axes.T) + (matrix[3, :3] - root_matrix[3, :3]) @ axes.T
        low, high = np.minimum(low, projected.min(axis=0)), np.maximum(high, projected.max(axis=0))
    lengths = (high - low) * UsdGeom.GetStageMetersPerUnit(stage)
    if not np.isfinite(lengths).all():
        raise ValueError('Measured object has no finite rendered polygon surface')
    return tuple(lengths.tolist())


def validate_mesh_axis(template, record, receipt, entity_id, answer):
    if template['id'] != 'C07-T01' or not isinstance(entity_id, str):
        raise ValueError('The native mesh axis oracle requires C07-T01 and an accepted entity ID')
    capture = Path(receipt['source_directory']).resolve() / 'capture'
    evidence = capture / 'evidence.json'
    approved = set(receipt.get('artifacts', []))
    geometry = next((file for file in (capture / 'native_geometry.usdc', capture / 'scene.usdc')
                     if str(file) in approved), None)
    if str(evidence) not in approved or geometry is None:
        raise ValueError('Native mesh axis oracle requires a service-accepted flattened USD and entity evidence')
    entity = read(evidence).get('entities', {}).get(entity_id)
    parameters = record['parameters']
    if (not entity or entity.get('id') != entity_id or not isinstance(parameters.get('object'), str)
            or parameters.get('object') not in (entity_id, entity.get('label'))):
        raise ValueError('The public object must identify the accepted entity measured by the axis oracle')
    axis = str(parameters.get('axis')).lower()
    units = {'m': ('m', 1), '米': ('m', 1), 'cm': ('cm', 100), '厘米': ('cm', 100)}
    if axis not in ('x', 'y', 'z') or parameters.get('unit') not in units:
        raise ValueError('Specify the public local axis x/y/z and declared length unit m/cm')
    unit, factor = units[parameters['unit']]
    stat = geometry.stat()
    lengths = _mesh_lengths(geometry, (stat.st_size, stat.st_mtime_ns), entity['prim_path'],
                            tuple(np.asarray(entity['world_transform'], dtype=float).ravel()))
    expected = lengths['xyz'.index(axis)] * factor
    if (expected <= 0 or not isinstance(answer, dict) or answer.get('unit') != unit
            or type(answer.get('value')) not in (int, float)
            or not math.isclose(answer['value'], expected, rel_tol=1e-12, abs_tol=1e-12)):
        raise ValueError('Local-axis answer does not match the accepted mesh surface and declared unit')
    return {geometry, evidence}



def validate_mesh_size_order(template, record, receipt, answer):
    if template['id'] != 'C09-T01':
        raise ValueError('Native mesh size comparison requires C09-T01')
    capture = Path(receipt['source_directory']).resolve()/'capture'
    evidence = capture/'evidence.json'
    approved = set(receipt.get('artifacts', []))
    geometry = next((p for p in (capture/'native_geometry.usdc', capture/'scene.usdc') if str(p) in approved), None)
    if str(evidence) not in approved or geometry is None:
        raise ValueError('Size comparison requires accepted entity evidence and a flattened scene')
    parameters = record['parameters']
    first, second = (parameters[key] for key in ('A','B'))
    if first == second or parameters.get('dimension') != 'longest_local_span':
        raise ValueError('Size comparison requires distinct objects measured by the same local geometric extent')
    entities = read(evidence)['entities']
    stat = geometry.stat()
    lengths = []
    for entity_id in (first,second):
        entity = entities.get(entity_id)
        if not entity or entity['id'] != entity_id:
            raise ValueError('Size comparison object does not match accepted evidence')
        lengths.append(max(_mesh_lengths(geometry, (stat.st_size,stat.st_mtime_ns),entity['prim_path'],
                                         tuple(np.asarray(entity['world_transform'],dtype=float).ravel()))))
    epsilon = parameters['epsilon']
    if not math.isfinite(epsilon) or epsilon < 0 or abs(lengths[0]-lengths[1]) <= epsilon:
        raise ValueError('Size comparison does not have a distinct answer at the public tolerance')
    expected = {'choice_id': first if lengths[0] > lengths[1] else second}
    if answer != expected:
        raise ValueError('Size comparison mismatches the accepted geometry')
    return {evidence,geometry}
