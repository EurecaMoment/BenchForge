"""Read operational features from a self-contained, measured USD export."""
import math

import numpy as np


def measured_root(path, record):
    from pxr import Sdf, Usd, UsdGeom

    evidence = record.get('geometry_evidence') or {}
    if evidence.get('source') != 'native_flattened_usd' or evidence.get('file') != path.name:
        raise ValueError('Use the entity measured from this accepted native export')
    layer = Sdf.Layer.OpenAsAnonymous(str(path))
    if not layer or layer.subLayerPaths or layer.GetExternalReferences():
        raise ValueError('Feature replay needs a self-contained flattened layer')
    stage = Usd.Stage.Open(layer, load=Usd.Stage.LoadNone)
    if (UsdGeom.GetStageUpAxis(stage) != UsdGeom.Tokens.z
            or not math.isclose(UsdGeom.GetStageMetersPerUnit(stage), 1.0)):
        raise ValueError('Use a metre-scale Z-up native asset')
    root = stage.GetPrimAtPath(record['prim_path'])
    if not root or not root.IsActive() or not root.IsDefined():
        raise ValueError('The measured entity is absent from the accepted stage')
    pose = np.asarray(UsdGeom.Xformable(root).ComputeLocalToWorldTransform(Usd.TimeCode.Default()))
    if not np.allclose(pose, record['world_transform'], atol=1e-6, rtol=0):
        raise ValueError('The entity and the selected USD export disagree on world pose')
    return stage, root


def _target(root, relation):
    targets = relation.GetTargets() if relation else []
    if len(targets) != 1 or not targets[0].IsPrimPath() or not targets[0].HasPrefix(root.GetPath()):
        raise ValueError('Bind exactly one operational feature inside the measured asset')
    prim = root.GetStage().GetPrimAtPath(targets[0])
    if not prim or not prim.IsActive():
        raise ValueError('The declared feature has no active geometry')
    return prim


def _has_collision(prim):
    from pxr import UsdPhysics

    return prim.HasAPI(UsdPhysics.CollisionAPI) and UsdPhysics.CollisionAPI(prim).GetCollisionEnabledAttr().Get()


def press_face(stage, root, control, travel, approach_z):
    """Certify a world-anchored vertical button with a rigid, unobstructed stroke."""
    from pxr import Usd, UsdGeom, UsdPhysics

    if not isinstance(control, str) or not control.isidentifier():
        raise ValueError('Select one named press control')
    prim = _target(root, root.GetRelationship('benchforge:press:' + control))
    joint = UsdPhysics.PrismaticJoint(prim)
    if (not joint or not joint.GetJointEnabledAttr().Get() or joint.GetAxisAttr().Get() != 'Z'
            or joint.GetBody0Rel().GetTargets()):
        raise ValueError('A press control requires an enabled world-anchored vertical prismatic joint')
    body = _target(root, joint.GetBody1Rel())
    rigid = UsdPhysics.RigidBodyAPI(body)
    if (not rigid or not rigid.GetRigidBodyEnabledAttr().Get() or rigid.GetKinematicEnabledAttr().Get()
            or not body.IsA(UsdGeom.Cube) or not _has_collision(body)):
        raise ValueError('The press cap must be a dynamic cube with enabled collision')
    matrix = np.asarray(UsdGeom.Xformable(body).ComputeLocalToWorldTransform(Usd.TimeCode.Default()))
    if (not np.allclose(matrix[:3, :3], np.eye(3), atol=1e-7, rtol=0)
            or UsdGeom.Imageable(body).ComputeVisibility() == 'invisible'):
        raise ValueError('The cap must be an upright visible cube at measured scale')
    center = matrix[3, :3]
    side = UsdGeom.Cube(body).GetSizeAttr().Get()
    if not math.isfinite(side) or side <= 0 or not np.isfinite(center).all():
        raise ValueError('Invalid measured cap extent')
    for rotation in (joint.GetLocalRot0Attr().Get(), joint.GetLocalRot1Attr().Get()):
        if abs(rotation.GetReal()) < 1-1e-7 or np.linalg.norm(rotation.GetImaginary()) > 1e-7:
            raise ValueError('Button joint frames must share the world axes')
    anchor = np.asarray(joint.GetLocalPos0Attr().Get())
    offset = np.asarray(joint.GetLocalPos1Attr().Get())
    lower, upper = joint.GetLowerLimitAttr().Get(), joint.GetUpperLimitAttr().Get()
    if (not np.allclose(center+offset, anchor, atol=1e-6, rtol=0)
            or not np.isfinite([lower, upper]).all() or abs(upper) > 1e-7 or lower >= 0 or lower > -travel+1e-7):
        raise ValueError('The settled button must have enough downward travel from its upper stop')
    # Reserve the complete cap sweep and a cap-width approach corridor for the stylus.
    low = center - side/2
    low[2] -= travel
    high = center + side/2
    high[2] = approach_z
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ['default', 'render', 'proxy', 'guide'])
    for other in stage.Traverse():
        if other == body:
            continue
        if other.IsA(UsdPhysics.Joint):
            other_joint = UsdPhysics.Joint(other)
            if other != prim and body.GetPath() in (other_joint.GetBody0Rel().GetTargets()
                                                    + other_joint.GetBody1Rel().GetTargets()):
                raise ValueError('An additional joint constrains this cap')
        if not _has_collision(other):
            continue
        bounds = cache.ComputeWorldBound(other).ComputeAlignedRange()
        if bounds.IsEmpty() or not np.isfinite([bounds.GetMin(), bounds.GetMax()]).all():
            raise ValueError('All competing collision shapes require measured finite bounds')
        if np.all(np.minimum(high, bounds.GetMax()) > np.maximum(low, bounds.GetMin()) + 1e-7):
            raise ValueError('An obstacle blocks the press or approach')
    return str(body.GetPath()), center + [0, 0, side / 2], side
