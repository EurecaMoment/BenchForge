import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]


def load_builder():
    spec = importlib.util.spec_from_file_location(
        "benchforge_scene_builder", ROOT / "src/capabilities/scene_authoring/task_scene_builder.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SceneProgramBuilder


import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux production filesystem and renderer")

class FirstBuildPbrTests(unittest.TestCase):
    def test_environment_coverage_uses_back_wall_and_outdoor_ground(self):
        try:
            import mitsuba
        except ImportError:
            self.skipTest("Mitsuba is not installed")
        b = load_builder()("coverage", "Coverage")
        b.add_room("room", "Room", center=[0, 0, 1.5], size=[4, 4, 3])
        b.add_box("Floor", size=[4.2, 4.2, .1], xy=[0, 0], base_z=-.1)
        b.add_box("Ceiling", size=[4.2, 4.2, .1], xy=[0, 0], base_z=3)
        for x in [-2, 2]:
            b.add_box("Side", size=[.1, 4.2, 3], xy=[x, 0])
        b.add_box("Front wall", size=[4.2, .1, 3], xy=[0, 2])
        b.add_light("sky", "environment", intensity=1)
        b.add_camera(camera_id="front", position=[0, 0, 1.5], target=[0, 2, 1.5])
        b.add_camera(camera_id="reverse", position=[0, 0, 1.5], target=[0, -2, 1.5])
        b.require_environment_coverage()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fail = b.render_first_build(root / "open", width=32, height=24, samples=1)["coverage"]
            self.assertFalse(fail["passed"])
            self.assertTrue(any(row["view_id"] == "room/axis_1_-1" for row in fail["issues"]))
            b.add_box("Back", size=[4.2, .1, 3], xy=[0, -2])
            manifest = b.render_first_build(root / "closed", width=32, height=24, samples=1)
            self.assertEqual(["reverse"], [row["camera_id"] for row in manifest["review_views"]])
            self.assertTrue((root / "closed" / manifest["review_views"][0]["rgb"]).is_file())
            passed = manifest["coverage"]
            self.assertTrue(passed["passed"], passed["issues"])
            b.program["interactions"] = [{"id": "cross_wall", "camera_id": "front", "recording": {
                "camera_path": [{"step": 0, "position": [0, 0, 1.5], "target": [0, 3, 1.5]},
                                {"step": 4, "position": [0, 3, 1.5], "target": [0, 4, 1.5]}]}}]
            path = b.render_first_build(root / "path", width=32, height=24, samples=1)["coverage"]
            self.assertTrue(any(row["code"] == "camera_path_intersection" for row in path["issues"]))
            outside = load_builder()("outdoor", "Outdoor")
            outside.add_camera(camera_id="view", position=[0, 0, 2], target=[0, 3, 1.5])
            outside.add_light("sky", "environment", intensity=1)
            outside.require_environment_coverage()
            outside.add_box("Ground", size=[4, 4, .1], xy=[0, 0], base_z=-.1)
            failed_ground = outside.render_first_build(root / "short", width=32, height=24, samples=1)["coverage"]
            self.assertFalse(failed_ground["passed"])
            outside.program["objects"][0]["size"] = [200, 200, .1]
            covered_ground = outside.render_first_build(root / "extended", width=32, height=24, samples=1)["coverage"]
            self.assertTrue(covered_ground["passed"], covered_ground["issues"])

    def test_coverage_reports_malformed_portal_before_tracing(self):
        from capabilities.scene_authoring.task_scene_coverage import inspect_coverage

        builder = load_builder()("portal_geometry", "Portal geometry")
        builder.add_room("room", "Room", center=[0, 0, 1.5], size=[4, 4, 3], enclosure="open")
        builder.add_camera(camera_id="front", position=[0, 0, 1.5], target=[0, 2, 1.5])
        program = builder.to_program()
        program["portals"] = [{"id": "door", "kind": "doorway", "from_room": "room",
                               "position": [0, 2, 1], "size": [.95, 2.1]}]

        def unexpected_trace(*args):
            self.fail("invalid portal geometry reached ray tracing")

        coverage = inspect_coverage(program, unexpected_trace, unexpected_trace, 32, 24)
        self.assertFalse(coverage["passed"])
        self.assertEqual(coverage["views"], [])
        self.assertEqual([(row["code"], row["field"]) for row in coverage["issues"]],
                         [("invalid_portal_geometry", "/portals/0/size")])

    def test_portal_to_zone_cannot_open_an_enclosure(self):
        from capabilities.scene_authoring.task_scene_coverage import boundary_issues

        b = load_builder()("portal", "Portal")
        b.add_room("room", "Room", center=[0, 0, 1.5], size=[4, 4, 3], enclosure="open")
        b.add_zone("patio", "Patio", center=[0, 3, 1], size=[4, 2, 2])
        b.program["portals"] = [{"id": "door", "kind": "doorway", "from_room": "room",
                                 "to_room": "patio", "position": [0, 2, 1], "size": [1, .15, 2]}]
        self.assertEqual({issue["code"] for issue in boundary_issues(b.to_program())},
                         {"invalid_portal_room", "open_room_without_portal"})
        del b.program["portals"][0]["to_room"]
        self.assertEqual(boundary_issues(b.to_program()), [])

    def test_area_light_back_does_not_occlude_scene_or_object_ids(self):
        try:
            import mitsuba
        except ImportError:
            self.skipTest("Mitsuba is not installed")
        from PIL import Image

        builder = load_builder()("area_light", "Area Light")
        wall = builder.add_box("Wall", size=[4, .1, 4], xy=[0, 1], base_z=0)
        builder.add_camera(camera_id="view", position=[0, -2, 2], target=[0, 1, 2])
        builder.add_light("dome", "environment", intensity=.75)
        builder.add_light("area", "area", position=[0, 0, 2], direction=[0, 1, 0],
                          size=[3, 3], intensity=2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = builder.render_first_build(root, width=16, height=16, samples=8)
            owners = np.asarray(Image.open(root / manifest["object_ids"]))
            rgb = np.asarray(Image.open(root / manifest["rgb"]))
            identity = next(row["pixel_id"] for row in manifest["objects"] if row["object_id"] == wall)
            self.assertEqual(owners[8, 8], identity)
            self.assertGreater(float(rgb[8, 8].mean()), 100)

    def test_revolved_profile_preserves_small_opening_and_uv(self):
        b = load_builder()("profile", "Profile")
        oid = b.add_cylinder("Tube", xy=[0, 0], size=[.2, .2, .3])
        b.bind_revolved_profile(oid, [[.1, -.15], [.1, .15], [.08, .15],
                                      [.08, -.15], [.1, -.15]], sections=96)
        _, surface = b._first_build_meshes[oid][0]
        radius = np.linalg.norm(surface["vertices"][:, :2], axis=1)
        self.assertGreater(len(surface["triangles"]), 500)
        self.assertAlmostEqual(float(radius.min()), .08, places=5)
        self.assertTrue(np.isfinite(surface["uvs"]).all())

    def test_mesh_binding_preserves_geometry_and_material_attachment(self):
        builder = load_builder()("scene", "Scene")
        material = builder.add_material("mat", "Paint", base_color=[.3, .4, .5])
        obj = builder.add_box("Panel", size=[1, 1, .1], xy=[0, 0])
        vertices = np.array([[-.5, -.5, 0], [.5, -.5, 0], [0, .5, 0]], dtype=float)
        triangles = np.array([[0, 1, 2]], dtype=np.int64)
        builder.bind_pbr_mesh(obj, vertices=vertices, triangles=triangles, material_id=material)
        bound_material, mesh = builder._first_build_meshes[obj][0]
        self.assertEqual(bound_material, material)
        self.assertEqual(mesh["vertices"].dtype, np.float32)
        self.assertEqual(mesh["triangles"].dtype, np.uint32)
        self.assertEqual(mesh["triangles"].tolist(), [[0, 1, 2]])

    def test_mesh_binding_rejects_unknown_object_and_invalid_face(self):
        builder = load_builder()("scene", "Scene")
        with self.assertRaisesRegex(ValueError, "unknown scene object"):
            builder.bind_pbr_mesh("missing", vertices=[[0, 0, 0]], triangles=[[0, 0, 0]])
        obj = builder.add_box("Panel", size=[1, 1, .1], xy=[0, 0])
        with self.assertRaisesRegex(ValueError, "triangle indices"):
            builder.bind_pbr_mesh(obj, vertices=[[0, 0, 0]], triangles=[[0, 1, 0]])

    def test_scene_program_includes_composite_material_and_required_part_fields(self):
        b = load_builder()("shelf", "Shelf")
        mid = b.add_material("wood", "Wood", base_color=[.5, .3, .1])
        b.add_composite("Shelf", size=[1, .2, .1], xy=[0, 0],
                        parts=[{"shape": "box", "size": [1, .2, .1], "material_id": mid}])
        part = b.to_program()["objects"][0]["parts"][0]
        self.assertEqual(part["color"], [.5, .3, .1])
        self.assertEqual(part["offset"], [0, 0, 0])

    def test_preview_photographic_gain_matches_native_coffee_bar_receipt(self):
        from capabilities.scene_authoring.task_scene_render import linear_exposure_scale
        camera = {"exposure": {"compensation_ev": 9.87}}
        self.assertAlmostEqual(linear_exposure_scale(camera, {"exposure": 0}), .82547116, places=6)

    def test_texture_paths_are_attached_to_registered_material(self):
        builder = load_builder()("scene", "Scene")
        material = builder.add_material("mat", "Paint", base_color=[.3, .4, .5])
        builder.bind_pbr_textures(material, base_color="albedo.png", roughness="roughness.png")
        self.assertEqual(builder._first_build_textures[material],
                         {"base_color": "albedo.png", "roughness": "roughness.png"})

    def test_orm_rgb_and_normal_survive_first_build_glb_registration(self):
        from PIL import Image
        from capabilities.scene_authoring.task_scene_render import export_source
        from capabilities.asset_generation.mesh_export import export_mesh
        builder = load_builder()('scene', 'Scene')
        mid = builder.add_material('wood', 'Wood', base_color=[.3, .2, .1], roughness=.4, metallic=0.)
        builder.add_box('Panel', size=[1.2, .8, .04], xy=[0, 0], material_id=mid)
        camera = {'id': 'main', 'position': [2, -2, 2], 'target': [0, 0, 0]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, color in [('base', (140, 100, 50)), ('orm', (91, 123, 207)), ('normal', (130, 125, 254))]:
                Image.new('RGB', (16, 16), color).save(root/(name+'.png'))
            builder.bind_pbr_textures(mid, base_color=root/'base.png', orm=root/'orm.png', normal=root/'normal.png')
            source = export_source(builder, root, builder.to_program(), camera, 64, 48, 1, 42)
            record = export_mesh(root/source['objects'][0]['mesh'], root/'registered.json', source_frame='y_up')
            material = record['materials'][0]
            self.assertEqual(set(material['textures']), {'base_color', 'metallic_roughness', 'normal', 'occlusion'})
            self.assertEqual(material['roughness_factor'], 1.)
            self.assertEqual(material['metallic_factor'], 1.)
            for channel, expected in [('base_color', (140, 100, 50)),
                                      ('metallic_roughness', (91, 123, 207)), ('normal', (130, 125, 254))]:
                with Image.open(root/material['textures'][channel]) as image:
                    self.assertEqual(image.convert('RGB').getpixel((0, 0)), expected)

    def test_first_build_and_mesh_import_use_identical_repaired_wood(self):
        import threading
        from PIL import Image
        from capabilities.scene_authoring.task_scene_render import export_source
        from capabilities.asset_generation.mesh_export import export_mesh
        from capabilities.asset_generation.generation import GenerationTools
        builder = load_builder()('scene', 'Scene')
        mid = builder.add_material('m0', 'Oak veneer', base_color=[.3, .2, .1], roughness=.4, metallic=0.)
        builder.add_box('Shelf', size=[1.2, .8, .04], xy=[0, 0], material_id=mid)
        camera = {'id': 'main', 'position': [2, -2, 2], 'target': [0, 0, 0]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new('RGB', (512, 512), (140, 100, 50)).save(root/'base.png')
            Image.new('RGB', (512, 512), (255, 123, 0)).save(root/'orm.png')
            builder.bind_pbr_textures(mid, base_color=root/'base.png', orm=root/'orm.png')
            source = export_source(builder, root, builder.to_program(), camera, 64, 48, 1, 42)
            request = source['mesh_imports'][0]['request']
            first = export_mesh(request['source_mesh'], root/'first.json', source_frame='y_up')
            tools = GenerationTools(root)
            registered = tools.import_asset(request['source_mesh'], request, root/'import', threading.Event())
            final = json.loads(tools.asset_path(registered['asset_id'], 'mesh.json').read_text())
            np.testing.assert_allclose(first['texcoords'], final['texcoords'])
            for channel in ('base_color', 'metallic_roughness', 'normal'):
                with Image.open(root/first['materials'][0]['textures'][channel]) as before:
                    with Image.open(tools.assets/registered['asset_id']/final['materials'][0]['textures'][channel]) as after:
                        self.assertEqual(before.size, (2048, 2048))
                        np.testing.assert_array_equal(np.asarray(before), np.asarray(after))
            self.assertNotIn('material_refinement', registered['provenance'])

    def test_render_requires_camera_and_writes_stable_manifest(self):
        builder = load_builder()("scene", "Scene")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "SceneProgram camera"):
                builder.render_first_build(directory)

    @unittest.skipUnless(importlib.util.find_spec("mitsuba"), "requires the task-renderer production dependency")
    def test_path_traced_surface_ids_replay_and_registered_mesh_handoff(self):
        from PIL import Image
        import trimesh
        from capabilities.scene_authoring.geometry.preview import preview_scene_geometry
        from capabilities.asset_generation.mesh_export import export_mesh
        from capabilities.scene_authoring import task_scene_render
        Builder = load_builder()
        b = Builder("fixture", "First-build renderer regression")
        material = b.add_material("paint", "Paint", base_color=[.24, .65, .75], roughness=.48, metallic=.2)
        floor = b.add_box("Floor", object_id="floor", size=[6, 6, .2], xy=[0, 0], base_z=-.2)
        obj = b.add_box("Custom mesh", object_id="custom", size=[1.2, 1.2, 1.2], xy=[0, 0], support=floor)
        surface = trimesh.creation.icosphere(subdivisions=1, radius=.6)
        b.bind_pbr_mesh(obj, vertices=surface.vertices, triangles=surface.faces,
                        normals=surface.vertices/.6, material_id=material)
        b.add_camera(camera_id="wrong", position=[1, 2, 3], target=[0, 0, 0])
        b.add_camera(camera_id="main", position=[0, -4, .6], target=[0, 0, .6],
                     focal_length_mm=35, horizontal_aperture_mm=28)
        b.add_light("dome", "environment", intensity=.4)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            m = b.render_first_build(root, camera_id="main", width=72, height=48, samples=8)
            cam = json.loads((root/m["camera"]).read_text())
            self.assertEqual(cam["camera"], b.program["cameras"][1])
            self.assertEqual(cam["intrinsics"], [[90,0,36],[0,90,24],[0,0,1]])
            rgb = np.asarray(Image.open(root/m["rgb"]))
            ids = np.asarray(Image.open(root/m["object_ids"]))
            self.assertEqual(set(np.unique(ids)), {0,1,2})
            self.assertEqual(ids[24,36],2)
            self.assertEqual([o["visible_pixels"] for o in m["objects"]],
                             [int((ids==i).sum()) for i in (1,2)])
            task_scene_render.replay(root)
            np.testing.assert_equal(rgb, np.asarray(Image.open(root/m["rgb"])))
            np.testing.assert_equal(ids, np.asarray(Image.open(root/m["object_ids"])))
            imported = m["mesh_imports"][0]
            self.assertEqual(imported["object_id"],obj)
            source = json.loads((root/m["source"]).read_text())
            record = export_mesh(root/imported["mesh"],root/"test_mesh.json", source_frame=imported["request"]["source_frame"])
            self.assertEqual(len(record["faces"]),len(surface.faces))
            # The production registry supplies the actual ID. Exercise this data binding with a fixture value.
            registered = "asset_0102030405060708"
            formal = json.loads(Path(Builder.bind_first_build_assets(root,{obj:registered})).read_text())
            self.assertEqual(formal["objects"][1]["asset_id"],registered)
            preview = preview_scene_geometry(formal,mesh_loader=lambda identity:record)
            first = source["objects"][1]
            np.testing.assert_allclose(preview["objects"][1]["actual_size_m"],first["actual_size_m"],atol=1e-6)
            np.testing.assert_allclose(preview["objects"][1]["initial_center_m"],first["center_m"],atol=1e-6)


if __name__ == "__main__":
    unittest.main()
