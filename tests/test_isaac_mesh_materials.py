"""Regression coverage for registered glTF meshes compiled for A100 scene capture."""

from collections import Counter
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
from pxr import Usd, UsdGeom, UsdPhysics, UsdShade
import trimesh

from capabilities.isaac_sim.asset_bundle import capture_layer, stage_texture_dependencies, write_mesh_layer
from capabilities.isaac_sim.authoring import compile_scene
from capabilities.isaac_sim.mesh_materials import prepare_mesh_textures
from capabilities.isaac_sim.scene_requirements import UnsupportedScene
from tests.test_asset_capture_contract import scene_program


class MeshMaterialTests(unittest.TestCase):
    def test_glb_constant_pbr_material_does_not_require_uvs(self):
        from capabilities.asset_generation.mesh_export import export_mesh

        mesh = trimesh.creation.box()
        mesh.visual = trimesh.visual.texture.TextureVisuals(
            material=trimesh.visual.material.PBRMaterial(
                baseColorFactor=[.2, .4, .6, 1.], metallicFactor=.3, roughnessFactor=.7))
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'box.glb'
            source.write_bytes(trimesh.Scene(mesh).export(file_type='glb'))
            result = export_mesh(source, source.with_suffix('.json'), source_frame='y_up')
        material = result['materials'][0]
        self.assertFalse(material['source_uv_present'])
        self.assertAlmostEqual(material['metallic_factor'], .3)
        self.assertAlmostEqual(material['roughness_factor'], .7)
        np.testing.assert_allclose(result['colors'][0], [.2, .4, .6], atol=1 / 255)

    def test_partially_uploaded_legacy_material_keeps_layer_and_baked_blue(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'original.png'
            target = root / 'orm.png'
            Image.new('RGB', (1, 1), (255, 40, 120)).save(source)
            Image.new('RGB', (1, 1), (255, 40, 60)).save(target)
            baked = target.read_bytes()
            (root / 'asset-upload-progress.json').write_text(json.dumps({'files': [{
                'relative_path': target.name, 'sha256': hashlib.sha256(baked).hexdigest()}]}))
            (root / 'scene.usdc').write_bytes(b'legacy layer')
            self.assertEqual(capture_layer(root, 'new shader', {}).read_bytes(), b'legacy layer')
            deps = [{'source_path':str(source), 'relative_path':target.name, 'metallic_factor':0.5}]
            stage_texture_dependencies(deps, root)
            self.assertEqual(target.read_bytes(), baked)
            target.unlink()
            stage_texture_dependencies(deps, root)
            self.assertEqual(target.read_bytes(), baked)

    def test_uploaded_capture_layer_survives_compiler_changes_on_resume(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'asset.json').write_text('{"asset_id":"frozen"}')
            original = root / 'scene.usdc'
            original.write_bytes(b'previously uploaded scene')
            for packed_meshes in (None, {}):
                self.assertEqual(capture_layer(root, 'a newer compiler output', packed_meshes), original)
                self.assertEqual(original.read_bytes(), b'previously uploaded scene')

    # Create independent registered asset directories for each test.
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.asset = self.root / 'asset_1111111111111111'
        self.asset.mkdir()

    # Two separated meshes should retain their own vertices, visible materials, and normals while sharing a complete collision body.
    def test_split_material_preserves_attributes_and_whole_collider(self):
        coords = [[0, 0, 0], [1, 0, 0], [0, 1, 0], [2, 0, 1], [3, 0, 1], [2, 1, 1]]
        uvs = [[0, 0], [0.2, 0], [0, 0.2], [1, 1], [0.8, 1], [1, 0.8]]
        colors = [[1, 0, 0], [0, 1, 0], [0, 0, 1]] * 2
        source_faces = [[5, 3, 4], [2, 0, 1]]
        record = {'vertices': coords, 'faces': source_faces, 'coordinate_frame': 'z_up',
                  'texcoords': uvs, 'colors': colors, 'material_index': [1, 0],
                  'materials': [{}, {'textures': {'base_color': 'base.png'}}]}
        Image.new('RGB', (2, 2)).save(self.asset / 'base.png')
        program = scene_program()
        program['objects'][1].update(kind='mesh', asset_id=self.asset.name)
        for interpolation in ('vertex', 'faceVarying'):
            with self.subTest(normals=interpolation):
                record['normals_interpolation'] = interpolation
                up, right = [0, 0, 1], [1, 0, 0]
                record['normals'] = ([up] * 3 + [right] * 3 if interpolation == 'vertex'
                                     else [right] * 3 + [up] * 3)
                (self.asset / 'mesh.json').write_text(json.dumps(record))
                compiled = compile_scene(program, self.root, {})
                stage = Usd.Stage.CreateInMemory()
                self.assertTrue(stage.GetRootLayer().ImportFromString(compiled['usd']))
                packed = {}
                binary = compile_scene(program, self.root, {}, packed_meshes=packed)
                target = self.root / f'{interpolation}.usdc'
                write_mesh_layer(binary['usd'], packed, target)
                binary_stage = Usd.Stage.Open(str(target))
                for path, attributes in packed.items():
                    for name in attributes:
                        expected = stage.GetPrimAtPath(path).GetAttribute(name)
                        actual = binary_stage.GetPrimAtPath(path).GetAttribute(name)
                        self.assertEqual(expected.Get(), actual.Get())
                        self.assertEqual(expected.GetMetadata('interpolation'), actual.GetMetadata('interpolation'))
                parts = stage.GetPrimAtPath('/World/Objects/cube').GetChildren()
                collider, colored, textured = parts
                self.assertTrue(collider.HasAPI(UsdPhysics.CollisionAPI))
                self.assertEqual(UsdGeom.Imageable(collider).ComputeVisibility(), 'invisible')
                self.assertEqual(UsdGeom.Mesh(collider).GetFaceVertexIndicesAttr().Get(),
                                 [5, 3, 4, 2, 0, 1])
                self.assertEqual(len(compiled['entities']['cube']['geometry_parts']), 1)
                for visual, normal in [(colored, up), (textured, right)]:
                    self.assertFalse(visual.HasAPI(UsdPhysics.CollisionAPI))
                    part = UsdGeom.Mesh(visual)
                    self.assertEqual(len(part.GetPointsAttr().Get()), 3)
                    self.assertEqual(part.GetFaceVertexIndicesAttr().Get(), [2, 0, 1])
                    self.assertEqual(part.GetNormalsInterpolation(), interpolation)
                    np.testing.assert_allclose(part.GetNormalsAttr().Get(), [normal] * 3)
                np.testing.assert_allclose(UsdGeom.Mesh(colored).GetDisplayColorPrimvar().Get(),
                                           [colors[2], colors[0], colors[1]])
                np.testing.assert_allclose(UsdGeom.PrimvarsAPI(textured).GetPrimvar('st').Get(), uvs[3:])
                bound = UsdShade.MaterialBindingAPI(textured).ComputeBoundMaterial()[0]
                self.assertTrue(bound.ComputeSurfaceSource('mdl')[0])

    def test_large_static_triangle_collision_preserves_every_render_triangle(self):
        source_faces = [[0, 1, 2], [3, 4, 5], [0, 2, 3], [3, 5, 0], [0, 1, 2]]
        record = {
            'vertices': [[0, 0, 0], [1, 0, 0], [0, 1, 0],
                         [2, 0, 1], [3, 0, 1], [2, 1, 1]],
            'faces': source_faces,
            'coordinate_frame': 'z_up',
            'texcoords': [[0, 0], [.2, 0], [0, .2], [1, 1], [1, .8], [1, .8]],
            'materials': [{'textures': {'base_color': 'base.png'}}],
        }
        Image.new('RGB', (2, 2)).save(self.asset / 'base.png')
        (self.asset / 'mesh.json').write_text(json.dumps(record))
        program = scene_program()
        program['objects'][1].update(kind='mesh', asset_id=self.asset.name, dynamic=False)
        with patch('capabilities.isaac_sim.authoring._MAX_STATIC_COLLIDER_TRIANGLES', 2):
            packed = {}
            compiled = compile_scene(program, self.root, {}, packed_meshes=packed)
            path = self.root / 'partitioned.usdc'
            write_mesh_layer(compiled['usd'], packed, path)
        stage = Usd.Stage.Open(str(path))

        def triangles(prim):
            mesh = UsdGeom.Mesh(prim)
            points = np.asarray(mesh.GetPointsAttr().Get())
            indices = np.asarray(mesh.GetFaceVertexIndicesAttr().Get()).reshape(-1, 3)
            return [tuple(map(tuple, triangle)) for triangle in points[indices]]

        root = stage.GetPrimAtPath('/World/Objects/cube')
        visual = stage.GetPrimAtPath(root.GetPath().AppendChild('Part0'))
        self.assertFalse(visual.HasAPI(UsdPhysics.CollisionAPI))
        self.assertEqual(UsdGeom.Mesh(visual).GetFaceVertexIndicesAttr().Get(),
                         np.asarray(source_faces).ravel().tolist())
        np.testing.assert_allclose(UsdGeom.PrimvarsAPI(visual).GetPrimvar('st').Get(),
                                   record['texcoords'])
        binding, = compiled['mesh_assets']['cube']['bindings']
        self.assertTrue(binding['prim_path'].endswith('/Part0'))
        self.assertIn('base_color', binding['textures'])
        colliders = [prim for prim in root.GetChildren() if prim.HasAPI(UsdPhysics.CollisionAPI)]
        self.assertEqual(len(colliders), 3)
        self.assertEqual(len(compiled['entities']['cube']['geometry_parts']), len(colliders))
        collision_triangles = []
        for prim in colliders:
            self.assertEqual(UsdGeom.Imageable(prim).ComputeVisibility(), 'invisible')
            self.assertTrue(UsdPhysics.CollisionAPI(prim).GetCollisionEnabledAttr().Get())
            self.assertEqual(UsdPhysics.MeshCollisionAPI(prim).GetApproximationAttr().Get(), 'none')
            part_triangles = triangles(prim)
            self.assertLessEqual(len(part_triangles), 2)
            collision_triangles.extend(part_triangles)
        self.assertEqual(Counter(collision_triangles), Counter(triangles(visual)))

    def test_large_mesh_arrays_round_trip_across_usdc_layers(self):
        scene = '''#usda 1.0
def Mesh "Mesh" {
    point3f[] points = []
    int[] faceVertexIndices = []
    texCoord2f[] primvars:st = [] (interpolation = "vertex")
}
'''
        points = np.arange(300_000, dtype=np.float64).reshape(-1, 3)
        indices = np.arange(300_000, dtype=np.int64) % len(points)
        uv = np.array([[0.125, 0.75]])
        target = self.root / 'scene.usdc'
        packed = {'/Mesh': {'points': points, 'faceVertexIndices': indices, 'primvars:st': uv}}
        with patch('capabilities.isaac_sim.upload_access.MAX_UPLOAD_BYTES', 2 * 1024 * 1024):
            write_mesh_layer(scene, packed, target)

        stage = Usd.Stage.Open(str(target))
        self.assertEqual(stage.GetRootLayer().subLayerPaths, ['mesh_array_0.usdc', 'mesh_array_1.usdc'])
        mesh = UsdGeom.Mesh.Get(stage, '/Mesh')
        np.testing.assert_array_equal(mesh.GetPointsAttr().Get(), points)
        np.testing.assert_array_equal(mesh.GetFaceVertexIndicesAttr().Get(), indices)
        primvar = UsdGeom.PrimvarsAPI(mesh).GetPrimvar('st')
        self.assertEqual(primvar.GetInterpolation(), 'vertex')
        np.testing.assert_array_equal(primvar.Get(), uv)
        self.assertEqual(list(self.root.glob('*.npy')), [])

    # OPAQUE ignores transparency in textures and factors; MASK and BLEND are rejected only if visibility actually changes.
    def test_alpha_modes(self):
        Image.new('RGBA', (2, 2), (18, 45, 90, 128)).save(self.asset / 'color.png')
        for mode, cutoff, supported in [('OPAQUE', None, True), ('MASK', .1, True),
                                        ('MASK', .4, False), ('BLEND', None, False)]:
            with self.subTest(mode=mode, cutoff=cutoff):
                material = {'textures': {'base_color': 'color.png'}, 'alpha_mode': mode,
                            'base_color_factor': [1, 1, 1, .5]}
                if cutoff is not None:
                    material['alpha_cutoff'] = cutoff
                mesh = {'vertices': [[0, 0, 0]], 'texcoords': [[.5, .5]], 'materials': [material]}
                if supported:
                    _, files = prepare_mesh_textures(mesh, self.asset, self.asset.name)
                    self.assertEqual(len(files), 1)
                else:
                    with self.assertRaisesRegex(UnsupportedScene, 'base-color opacity'):
                        prepare_mesh_textures(mesh, self.asset, self.asset.name)

    # Legacy registration records read opaque semantics from the original GLB, preserving the original bytes of registration files and transparent textures throughout.
    def test_legacy_alpha_uses_retained_glb(self):
        image = Image.new('RGBA', (2, 2), (18, 45, 90, 0))
        image.save(self.asset / 'color.png')
        source = trimesh.creation.box()
        source.visual = trimesh.visual.texture.TextureVisuals(
            uv=np.zeros((len(source.vertices), 2)),
            material=trimesh.visual.material.PBRMaterial(baseColorTexture=image, alphaMode='OPAQUE'))
        source.export(self.asset / 'asset.glb')
        row = {'textures': {'base_color': 'color.png'}, 'source_material_type': 'PBRMaterial'}
        mesh = {'vertices': [[0, 0, 0]], 'texcoords': [[.5, .5]], 'materials': [row]}
        prepared, _ = prepare_mesh_textures(mesh, self.asset, self.asset.name)
        self.assertEqual(prepared['materials'][0]['alpha_mode'], 'OPAQUE')
        self.assertNotIn('alpha_mode', row)
        self.assertEqual(Image.open(self.asset / 'color.png').getpixel((0, 0))[3], 0)
