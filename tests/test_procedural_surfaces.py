import json
import threading
import tempfile
import unittest
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image
from pxr import Usd, UsdShade

from capabilities.isaac_sim.authoring import compile_scene
from tests.test_asset_capture_contract import scene_program

from capabilities.asset_generation.procedural_surfaces import (
    SURFACE_VERSION, surface_material, write_panels, panel, refine_imported_wood, register_surfaces,
)
from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.mesh_export import export_mesh


class ProceduralSurfaceTests(unittest.TestCase):
    def test_wood_material_has_metre_scale_multiscale_normal_and_orm(self):
        material = surface_material('wood', (0.45, 0.25, 0.1), 0.72, 0.0, 42)
        self.assertEqual(material.baseColorTexture.size, (2048, 2048))
        self.assertEqual(material.metallicRoughnessTexture.size, (2048, 2048))
        self.assertIsNotNone(material.normalTexture)
        normal = np.asarray(material.normalTexture)
        # Longitudinal fibres produce directional variation in tangent X.
        self.assertGreater(float(normal[..., 0].std()), 1.0)
        # The relief is not a single broad sinusoid.
        row = np.asarray(material.baseColorTexture)[1024, :, 0].astype(float)
        spectrum = np.abs(np.fft.rfft(row - row.mean()))
        self.assertGreater(int((spectrum[2:] > spectrum[2:].max() * .1).sum()), 2)

    def test_written_wood_glb_registers_normal_and_orm_slots(self):
        recipe = [{'style': 'wood', 'color': [0.45, 0.25, 0.1], 'roughness': .72,
                   'metallic': 0.0, 'size': [1.2, .8, .04], 'offset': [0, 0, 0],
                   'angles': [0, 0, 0]}]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'panels.glb'
            write_panels(recipe, target)
            record = export_mesh(target, Path(directory) / 'mesh.json')
            textures = record['materials'][0]['textures']
            self.assertIn('base_color', textures)
            self.assertIn('metallic_roughness', textures)
            self.assertIn('normal', textures)
            with Image.open(Path(directory) / textures['normal']) as normal:
                self.assertEqual(normal.size, (2048, 2048))

    def test_import_repairs_only_deficient_wood_and_uses_uniform_metric_scale(self):
        old = trimesh.visual.material.PBRMaterial(name='mat_wood_door',
            baseColorFactor=[255]*4, roughnessFactor=.8, metallicFactor=0.,
            baseColorTexture=Image.new('RGB', (512, 512), (160, 120, 75)),
            metallicRoughnessTexture=Image.new('RGB', (512, 512), (127, 160, 0)))
        good = surface_material('wood', (.2, .1, .05), .7, 0., 42).copy()
        good.name = 'mat_wood_accepted'
        steel = trimesh.visual.material.PBRMaterial(name='steel', metallicFactor=.8, roughnessFactor=.3)
        scene = trimesh.Scene()
        scene.add_geometry(panel([2, .04, .8], [0, 0, 0], [0, 0, 0], old), node_name='old')
        scene.add_geometry(panel([.4, .04, .8], [0, .2, 0], [0, 0, 0], good), node_name='good')
        scene.add_geometry(panel([.3, .04, .2], [0, .4, 0], [0, 0, 0], steel), node_name='steel')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root/'old.glb', root/'new.glb'
            scene.export(source)
            report = refine_imported_wood(source, target, size_hint=[1, 1, 1], source_frame='z_up')
            self.assertEqual(report['materials'], ['mat_wood_door'])
            refined = trimesh.load(target, force='scene', process=False)
            np.testing.assert_allclose(refined.bounds, scene.bounds, atol=1e-6)
            meshes = {mesh.visual.material.name: mesh for mesh in refined.geometry.values()}
            repaired = meshes[f'mat_wood_door_metric_pbr_v{SURFACE_VERSION}']
            self.assertEqual(repaired.visual.material.normalTexture.size, (2048, 2048))
            # uniform_fit is .5 for every source axis, including the narrow side.
            face = np.argmax(np.abs(repaired.face_normals), axis=1) == 1
            uv = repaired.visual.uv[repaired.faces[face]].reshape(-1, 2)
            np.testing.assert_allclose(np.ptp(uv, axis=0), [.4, 1.], atol=1e-6)
            np.testing.assert_array_equal(np.asarray(meshes['mat_wood_accepted'].visual.material.baseColorTexture),
                                          np.asarray(good.baseColorTexture))
            self.assertAlmostEqual(meshes['steel'].visual.material.metallicFactor, .8)
            self.assertIsNone(refine_imported_wood(target, root/'unchanged.glb',
                              size_hint=[1, 1, 1], source_frame='z_up'))
            self.assertFalse((root/'unchanged.glb').exists())

    def test_mesh_import_and_new_revision_upgrade_keep_registered_pbr_and_history(self):
        old = trimesh.visual.material.PBRMaterial(name='wood', baseColorFactor=[255]*4,
            roughnessFactor=1., metallicFactor=0.,
            baseColorTexture=Image.new('RGB', (512, 512), (160, 120, 75)),
            metallicRoughnessTexture=Image.new('RGB', (512, 512), (255, 170, 0)))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'source.glb'
            panel([1.2, .8, .04], [0, 0, 0], [0, 0, 0], old).export(source)
            tools, stop = GenerationTools(root), threading.Event()
            spec = {'label': 'Wood panel', 'source_up_axis': 'Z', 'size_hint_m': [1.2, .8, .04]}
            imported = tools.import_asset(source, spec, root/'import', stop)
            self.assertEqual(imported['provenance']['material_refinement']['version'], SURFACE_VERSION)
            mesh = json.loads(tools.asset_path(imported['asset_id'], 'mesh.json').read_text())
            self.assertEqual(set(mesh['materials'][0]['textures']), {'base_color', 'metallic_roughness', 'normal'})
            legacy_work = root/'legacy'
            legacy_work.mkdir()
            legacy = tools._publish(spec, legacy_work, source, 'z_up',
                {'tools': ['mesh_import'], 'declared_up_axis': 'Z'}, 'imported')
            legacy_json = tools.asset_path(legacy['asset_id']).read_bytes()
            program = scene_program()
            program['objects'][1].update(kind='mesh', asset_id=legacy['asset_id'], size=[1.2, .8, .04])
            revision = root/'revision_1'
            revision.mkdir()
            register_surfaces(program, tools, revision, stop)
            selected = program['objects'][1]['asset_id']
            self.assertNotEqual(selected, legacy['asset_id'])
            self.assertEqual(tools.asset_path(legacy['asset_id']).read_bytes(), legacy_json)
            register_surfaces(program, tools, revision, stop)
            self.assertEqual(program['objects'][1]['asset_id'], selected)
            compiled = compile_scene(program, tools.assets, {})
            self.assertIn('inputs:normalmap_texture', compiled['usd'])
            self.assertIn('inputs:ORM_texture', compiled['usd'])
            frozen = root/'revision_0'
            frozen.mkdir()
            (frozen/'program.json').write_text('{}')
            program['objects'][1]['asset_id'] = legacy['asset_id']
            register_surfaces(program, tools, frozen, stop)
            self.assertEqual(program['objects'][1]['asset_id'], legacy['asset_id'])

    def test_glb_registration_to_usd_material_binding(self):
        recipe = [{'style': 'wood', 'color': [.45, .25, .1], 'roughness': .72,
                   'metallic': 0., 'size': [1.2, .8, .04], 'offset': [0, 0, 0],
                   'angles': [0, 0, 0]}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / 'asset_0123456789abcdef'
            asset.mkdir()
            source = asset / 'asset.glb'
            write_panels(recipe, source)
            export_mesh(source, asset / 'mesh.json', source_frame='y_up')
            program = scene_program()
            program['objects'][1].update(kind='mesh', asset_id=asset.name)
            compiled = compile_scene(program, root, {})
            stage = Usd.Stage.CreateInMemory()
            self.assertTrue(stage.GetRootLayer().ImportFromString(compiled['usd']))
            visual = stage.GetPrimAtPath('/World/Objects/cube/Part0')
            material = UsdShade.MaterialBindingAPI(visual).ComputeBoundMaterial()[0]
            shader = material.ComputeSurfaceSource('mdl')[0]
            self.assertTrue(shader.GetInput('diffuse_texture').Get().path.endswith('_base_color.png'))
            self.assertTrue(shader.GetInput('ORM_texture').Get().path.endswith('_metallic_roughness.png'))
            self.assertTrue(shader.GetInput('normalmap_texture').Get().path.endswith('_normal.png'))
            self.assertEqual(shader.GetInput('reflection_roughness_texture_influence').Get(), 1.)
            slots = {Path(item['relative_path']).name for item in compiled['texture_dependencies']}
            self.assertTrue(any(name.endswith('_normal.png') for name in slots))


if __name__ == '__main__':
    unittest.main()
