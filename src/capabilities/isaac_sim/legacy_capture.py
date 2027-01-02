"""Migrate a saved legacy capture without rebinding its assets to a newer catalog."""
from copy import deepcopy
from pathlib import Path
import json
import shutil

from capabilities.isaac_sim.asset_bundle import upload_asset_bundle
from capabilities.scene_authoring.geometry.support_graph import objects_in_support_order


def _copy_resources(flat, capture, destination):
    from pxr import UsdUtils

    resources = {}

    def localize(value):
        if not value:
            return value
        source = Path(value)
        if not source.is_absolute():
            source = capture.parent / source
        source = source.resolve(strict=True)
        name = source.name
        if name in resources and resources[name] != source:
            raise ValueError('Legacy asset resource basenames collide: ' + name)
        resources[name] = source
        return name

    UsdUtils.ModifyAssetPaths(flat, localize)
    for name, source in resources.items():
        shutil.copyfile(source, destination / name)
    return resources


def _isolate_object(flat, source_path):
    from pxr import Sdf, Usd, UsdGeom

    isolated = Sdf.Layer.CreateAnonymous('.usda')
    Sdf.CopySpec(flat, '/World', isolated, '/World')
    object_stage = Usd.Stage.Open(isolated)
    for child in list(object_stage.GetPrimAtPath('/World').GetChildren()):
        if str(child.GetPath()) not in ('/World/Objects', '/World/Materials'):
            object_stage.RemovePrim(child.GetPath())
    for child in list(object_stage.GetPrimAtPath('/World/Objects').GetChildren()):
        if child.GetPath() != source_path:
            object_stage.RemovePrim(child.GetPath())
    for path in ('/World', '/World/Objects'):
        UsdGeom.Xformable(object_stage.GetPrimAtPath(path)).ClearXformOpOrder()
    root = object_stage.GetPrimAtPath(source_path)
    return object_stage, root


def _export_metric_object(object_stage, target):
    from pxr import Usd, UsdGeom

    object_stage.SetDefaultPrim(object_stage.GetPrimAtPath('/World'))
    UsdGeom.SetStageUpAxis(object_stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(object_stage, 1)
    if not object_stage.GetRootLayer().Export(str(target)):
        raise ValueError(f'Could not write pinned native source: {target}')
    reopened = Usd.Stage.Open(str(target))
    if (not reopened.HasAuthoredMetadata('metersPerUnit')
            or not reopened.HasAuthoredMetadata('upAxis')
            or UsdGeom.GetStageMetersPerUnit(reopened) != 1
            or UsdGeom.GetStageUpAxis(reopened) != UsdGeom.Tokens.z):
        raise ValueError(f'Pinned native source lost its metre/Z-up metadata: {target}')


def migrate_capture_program(program, capture, destination, client):
    """Pin each captured object to a portable native source with its measured pose.

    A saved capture supplies the asset version. The current catalog cannot identify
    which historical mesh a reused kind name originally selected.
    """
    import numpy as np
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdPhysics

    if program.get('schema') not in ('spatialforge.scene/v1', 'spatialforge.scene/v2',
                                      'benchforge.scene/v1', 'benchforge.scene/v2'):
        raise ValueError('Unsupported legacy scene schema')
    capture, destination = Path(capture).resolve(), Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    stage = Usd.Stage.Open(str(capture))
    if not stage:
        raise ValueError('The saved native capture cannot be opened')
    if str(UsdGeom.GetStageUpAxis(stage)) != 'Z' or UsdGeom.GetStageMetersPerUnit(stage) != 1:
        raise ValueError('Legacy capture migration requires an exported Z-up metre stage')
    flat = stage.Flatten()
    resources = _copy_resources(flat, capture, destination)
    cache = UsdGeom.XformCache(Usd.TimeCode.Default())
    result = deepcopy(program)
    result['schema'] = 'benchforge.scene/v2' if program['schema'].endswith('/v2') else 'benchforge.scene/v1'
    rows = []
    support_tops = {'ground': 0.0}
    migrated = {}
    source_bounds = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ['default', 'render'])
    for original in objects_in_support_order(program['objects']):
        identity = original['id']
        source_path = Sdf.Path('/World/Objects/' + identity)
        source_prim = stage.GetPrimAtPath(source_path)
        if not source_prim:
            raise ValueError('The saved capture omitted legacy object ' + identity)
        object_stage, root = _isolate_object(flat, source_path)
        matrix = cache.GetLocalToWorldTransform(source_prim)
        translation = matrix.ExtractTranslation()
        yaw = Gf.Matrix4d().SetRotate(Gf.Rotation(Gf.Vec3d(0, 0, 1), original.get('yaw_deg', 0)))
        local = Gf.Matrix4d(matrix)
        local.SetTranslateOnly(Gf.Vec3d(0))
        local = local * yaw.GetInverse()
        xform = UsdGeom.Xformable(root)
        xform.ClearXformOpOrder()
        xform.AddTransformOp(opSuffix='legacySource').Set(local)
        for prim in Usd.PrimRange(root):
            if prim.HasAPI(UsdPhysics.RigidBodyAPI):
                prim.RemoveAPI(UsdPhysics.RigidBodyAPI)
            if prim.HasAPI(UsdPhysics.MassAPI):
                prim.RemoveAPI(UsdPhysics.MassAPI)
        bounds = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ['default', 'render']).ComputeWorldBound(root).ComputeAlignedRange()
        size = [float(v) for v in bounds.GetSize()]
        if any(not np.isfinite(v) or v <= 0 for v in size):
            raise ValueError('Legacy object has no finite source bounds: ' + identity)
        source_center = bounds.GetMidpoint()
        center = yaw.TransformDir(source_center) + translation
        bottom, top = float(center[2] - size[2] / 2), float(center[2] + size[2] / 2)
        parent_top = support_tops[original['support']]
        support_tops[identity] = top
        obj = {key: deepcopy(original[key]) for key in
               ('id', 'label', 'support', 'yaw_deg', 'dynamic', 'mass_kg', 'physics', 'metadata')
               if key in original}
        obj.update(kind='native', size=size, xy=[float(center[0]), float(center[1])],
                   base_z=bottom-parent_top,
                   native_asset={'relative_path': identity + '.usdc', 'size': size, 'source_up_axis': 'Z'})
        target = destination / (identity + '.usdc')
        _export_metric_object(object_stage, target)
        # Reconstruct the importer's recentering and declared yaw using the full
        # source transform. This preserves every source vertex in world space.
        restored = local * Gf.Matrix4d().SetTranslate(-source_center) * yaw * Gf.Matrix4d().SetTranslate(center)
        matrix_error = float(np.max(np.abs(np.asarray(restored) - np.asarray(matrix))))
        if matrix_error > 1e-8:
            raise ValueError('Legacy object migration changed its world transform: ' + identity)
        xform.GetOrderedXformOps()[0].Set(restored)
        expected = source_bounds.ComputeWorldBound(source_prim).ComputeAlignedRange()
        observed = UsdGeom.BBoxCache(Usd.TimeCode.Default(), ['default', 'render']).ComputeWorldBound(root).ComputeAlignedRange()
        before_bounds = np.asarray([expected.GetMin(), expected.GetMax()])
        after_bounds = np.asarray([observed.GetMin(), observed.GetMax()])
        bounds_error = float(np.max(np.abs(after_bounds-before_bounds)))
        if bounds_error > 1e-7:
            raise ValueError('Legacy object migration changed measured world bounds: ' + identity)
        rows.append({'object_id': identity, 'legacy_kind': original['kind'],
                     'declared_legacy_size_m': original['size'], 'measured_native_size_m': size,
                     'original_world_transform': np.asarray(matrix).tolist(),
                     'restored_world_transform': np.asarray(restored).tolist(),
                     'max_transform_error': matrix_error, 'max_world_bounds_error_m': bounds_error,
                     'original_world_bounds_m': before_bounds.tolist(), 'restored_world_bounds_m': after_bounds.tolist(),
                     'native_source': target.name,
                     'geometry_and_materials': 'copied from the saved flattened capture'})
        migrated[identity] = obj
    result['objects'] = [migrated[obj['id']] for obj in program['objects']]
    from capabilities.scene_authoring.cameras.exposure import saved_camera_exposure
    camera_rows = []
    for index, camera in enumerate(result.get('cameras', [])):
        candidates = (f'/World/Scene/Cameras/View{index}', f'/World/Cameras/View{index}',
                      '/World/CaptureCamera')
        source_camera = next((UsdGeom.Camera(stage.GetPrimAtPath(path)) for path in candidates
                              if stage.GetPrimAtPath(path) and stage.GetPrimAtPath(path).IsA(UsdGeom.Camera)), None)
        if source_camera:
            exposure = saved_camera_exposure(source_camera)
            if exposure is not None:
                camera['exposure'] = exposure
                camera_rows.append({'index': index, 'source': str(source_camera.GetPath()),
                                    'exposure': exposure,
                                    'linear_exposure_scale': source_camera.ComputeLinearExposureScale()})

    marker = destination / 'bundle.usda'
    marker.write_text('#usda 1.0\n(defaultPrim="World"\n metersPerUnit=1\n upAxis="Z")\ndef Xform "World" {}\n')
    files = [destination / row['native_source'] for row in rows] + [destination / name for name in resources]
    binding = upload_asset_bundle(client, marker, destination,
                                  [{'relative_path': path.name, 'path': path} for path in files])
    for obj in result['objects']:
        obj['native_asset']['asset_id'] = binding['asset_id']
    report = {'schema': 'benchforge.legacy-capture-migration/v1', 'source': str(capture),
              'source_schema': program['schema'], 'source_meters_per_unit': 1, 'source_up_axis': 'Z', 'objects': rows,
              'resources': sorted(resources), 'asset_id': binding['asset_id'], 'cameras': camera_rows}
    (destination / 'migration.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return result


def main():
    """Migrate an operator-owned saved capture into an executable SceneProgram."""
    import argparse
    from capabilities.isaac_sim.capture_contract import capture_service_client
    from service_access.runtime_config import apply_runtime_environment, load_service_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('program', type=Path)
    parser.add_argument('capture', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    config = load_service_config(args.config)
    apply_runtime_environment(config)
    client = capture_service_client(config)
    try:
        migrated = migrate_capture_program(json.loads(args.program.read_bytes()),
                                           args.capture, args.destination, client)
    finally:
        client.close()
    path = args.destination / 'scene.json'
    path.write_text(json.dumps(migrated, ensure_ascii=False, indent=2))
    print(path.resolve())


if __name__ == '__main__':
    main()
