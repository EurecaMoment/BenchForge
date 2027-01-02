"""Certified static mannequin with a rigidly bound head, nose and bilateral arms."""
import numpy as np

from capabilities.scene_authoring.geometry.native_semantics import _target


def anatomy(stage, root):
    from pxr import Usd, UsdGeom, UsdSkel

    rig = _target(root, root.GetRelationship('benchforge:anatomy'))
    skeleton = UsdSkel.Skeleton(rig)
    if not skeleton or not rig.GetParent().IsA(UsdSkel.Root):
        raise ValueError('Bind a UsdSkel skeleton under a SkelRoot')
    for prim in Usd.PrimRange(root):
        if (prim.IsA(UsdSkel.Animation) or prim.GetRelationship('skel:animationSource').GetTargets()
                or any(attr.GetNumTimeSamples() for attr in prim.GetAttributes())):
            raise ValueError('Use a static rest-pose body with no animation')
    names = list(skeleton.GetJointsAttr().Get() or [])
    topology = UsdSkel.Topology(names)
    if len(names) != len(set(names)) or not topology.Validate()[0]:
        raise ValueError('Require an unambiguous anatomical hierarchy')
    rest = skeleton.GetRestTransformsAttr().Get()
    bind = skeleton.GetBindTransformsAttr().Get()
    if not rest or not bind:
        raise ValueError("Both rest and bind pose data are required")
    if (len(rest) != len(names) or len(bind) != len(names)
            or not np.allclose(UsdSkel.ConcatJointTransforms(topology, rest), bind, rtol=0, atol=1e-6)):
        raise ValueError('Rest and bind joint transforms must agree')
    cache = UsdGeom.XformCache()
    rig_pose = cache.GetLocalToWorldTransform(rig)
    positions, parts = {}, {}
    required = ['Chest', 'Chest/Head', 'Chest/Head/Nose']
    for side in ('Left', 'Right'):
        shoulder = 'Chest/' + side + 'Shoulder'
        elbow = shoulder + '/' + side + 'Elbow'
        required.extend([shoulder, elbow, elbow + '/' + side + 'Hand'])
    for path in required:
        name = path.split('/')[-1]
        if path not in names:
            raise ValueError('Missing anatomical chain ' + path)
        index = names.index(path)
        part = _target(root, root.GetRelationship('benchforge:body:' + name))
        binding = UsdSkel.BindingAPI(part)
        if (not binding or binding.GetSkeletonRel().GetTargets() != [rig.GetPath()] or binding.GetJointsAttr().Get()
                or list(binding.GetJointIndicesAttr().Get() or []) != [index]
                or list(binding.GetJointWeightsAttr().Get() or []) != [1.]
                or binding.GetJointIndicesPrimvar().GetInterpolation() != 'constant'
                or binding.GetJointWeightsPrimvar().GetInterpolation() != 'constant'
                or not part.IsA(UsdGeom.Sphere) or UsdGeom.Sphere(part).GetRadiusAttr().Get() <= 0
                or UsdGeom.Imageable(part).ComputeVisibility() == 'invisible'):
            raise ValueError('Each visible body part must be rigidly weighted to its named joint')
        pose = cache.GetLocalToWorldTransform(part)
        joint = bind[index] * rig_pose
        if (not binding.GetGeomBindTransformAttr().HasAuthoredValueOpinion()
                or not np.allclose(pose, joint, rtol=0, atol=1e-6)
                or not np.allclose(binding.GetGeomBindTransformAttr().Get(), bind[index], rtol=0, atol=1e-6)):
            raise ValueError('Measured body part pose differs from its skeletal binding')
        positions[name] = np.asarray(pose)[3, :3]
        parts[name] = str(part.GetPath())
    origin = positions['Chest']
    front = positions['Nose'] - positions['Head']
    if (np.linalg.norm(front[:2]) < .01 or abs(front[2]) > .01
            or positions['Head'][2] <= origin[2] + .05
            or np.linalg.norm((positions['Head'] - origin)[:2]) > .01):
        raise ValueError('Use an upright figure with a distinct horizontal facial axis')
    front[2] = 0
    front /= np.linalg.norm(front)
    right = np.cross(front, [0, 0, 1])
    for side, sign in [('Left', -1), ('Right', 1)]:
        offsets = [sign * right @ (positions[side + part] - origin) for part in ('Shoulder', 'Elbow', 'Hand')]
        if not .01 < offsets[0] < offsets[1] < offsets[2]:
            raise ValueError('Arm chains must agree with anatomical handedness and extend outwards')
    return positions, parts, front, right
