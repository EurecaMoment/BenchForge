"""Regression checks for layered extraction and native rigid body authoring."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from pxr import Sdf, Usd
from capabilities.asset_generation.layout_draft import draft_program
from capabilities.asset_generation.layout_layers import _complete_at_border, _reveal, instance_sources
from capabilities.isaac_sim.authoring import compile_scene
from capabilities.scene_authoring.validation.program import validate_program
from service_access.configuration import sketch_review_model
from service_access.request_context import RunContext
from server.scene_requests import _bind_new_design
from test_scene_diagnostics import sample


class SketchLayerTests(unittest.TestCase):
    def test_partial_mesh_keeps_proportions_and_uses_whole_object_scale(self):
        camera = {'position':[0,-2,1], 'target':[0,0,0]}
        fit = {'normalized_mesh_size_m':[.7,.42,.35], 'scene_program_geometry_fields':{
            'xy':[1.,2.], 'size':[.7,.42,.35], 'mesh_transform':{'orientation_deg_xyz':[0.,0.,0.]}}}
        row = {'object_id':'sofa', 'label':'sofa', 'representation':'trellis', 'mesh_asset_id':'asset_sofa',
               'support':'ground', 'position_estimate':{'trellis_fit':fit}}
        for limits, expected in (([1.4,2.5],[1.4,.84,.7]), ([.6,2.5],[.7,.42,.35]),
                                 (None,[.7,.42,.35])):
            program = draft_program([{**row,'longest_dimension_range_m':limits}], camera, 'Lounge')
            for actual, wanted in zip(program['objects'][0]['size'], expected):
                self.assertAlmostEqual(actual, wanted)
            self.assertEqual(program['objects'][0]['xy'], [1.,2.])
        self.assertEqual(fit['normalized_mesh_size_m'], [.7,.42,.35])

    def test_reference_support_adjusts_only_the_local_child(self):
        camera = {"position": [0, 0, 1], "target": [0, 1, 1],
                  "focal_length_mm": 100, "horizontal_aperture_mm": 100}

        def row(identity, xy, size, support, mask=None):
            return {
                "object_id": identity, "label": identity, "representation": "trellis",
                "mesh_asset_id": "asset_" + identity, "support": support, "mask": mask or {},
                "position_estimate": {
                    "base_z_if_supported_by_ground_m": 0,
                    "trellis_fit": {
                        "normalized_mesh_size_m": size,
                        "scene_program_geometry_fields": {
                            "xy": xy, "size": size,
                            "mesh_transform": {"orientation_deg_xyz": [0, 0, 0]},
                        },
                    },
                },
            }

        rows = [
            row("desk", [0, 2], [1, 1, .9], "ground"),
            row("cup", [.62, 2], [.2, .2, .2], "desk",
                {"center_px": [70, 50], "bbox_xyxy_px": [65, 45, 75, 55]}),
            row("chair", [-1, 1], [.4, .4, .9], "ground"),
        ]
        frozen = deepcopy(rows)
        old = draft_program(rows, camera, "Office")
        refined = draft_program(rows, camera, "Office", image_size=[100, 100])
        before, after = old["objects"], refined["objects"]
        self.assertEqual(refined["cameras"], old["cameras"])
        self.assertEqual(rows, frozen)
        self.assertEqual([after[0], after[2]], [before[0], before[2]])
        self.assertEqual(after[1], {**before[1], "xy": [.395, 2.]})
        self.assertIn("within support desk bounds", refined["assumptions"][-1])

        rows.append(row("blocker", [.39, 2], [.2, .2, .2], "desk"))
        blocked = draft_program(rows, camera, "Office", image_size=[100, 100])
        self.assertEqual(blocked["objects"][1]["xy"], before[1]["xy"])
        self.assertIn("outside declared support desk", blocked["assumptions"][-1])

    def test_reference_support_keeps_occluded_or_unsupported_objects(self):
        camera = {"position": [0, 0, 1.4], "target": [0, 1, 1.2]}
        rows = []
        for name, xy, size, support in (
                ("table", [0, 2], [1, 1, .9], "ground"),
                ("book", [.15, 2], [.2, .2, .08], "table"),
                ("chair", [0, 1], [.5, .5, .9], "ground")):
            rows.append({
                "object_id": name, "label": name, "representation": "trellis",
                "mesh_asset_id": "asset_" + name, "support": support,
                "position_estimate": {
                    "base_z_if_supported_by_ground_m": 0,
                    "trellis_fit": {
                        "normalized_mesh_size_m": size,
                        "scene_program_geometry_fields": {
                            "xy": xy, "size": size,
                            "mesh_transform": {"orientation_deg_xyz": [0, 0, 0]},
                        },
                    },
                },
            })
        rows[1].update(mask={"center_px": [65, 63], "bbox_xyxy_px": [60, 58, 70, 68]},
                       occluded_by=["chair"])
        baseline = draft_program(rows, camera, "Meeting room")
        result = draft_program(rows, camera, "Meeting room", image_size=[100, 100])
        self.assertEqual(result, baseline)

    def rows(self, folder, edges):
        image = folder / 'sketch.png'
        Image.new('RGB', (48, 32), 'white').save(image)
        rows = []
        for i, (name, blockers) in enumerate(edges.items()):
            path = folder / (name + '.png')
            mask = Image.new('L', (48, 32))
            ImageDraw.Draw(mask).rectangle((4*i+1, 3, 4*i+3, 12), fill=255)
            mask.save(path)
            rows.append({'object_id': name, 'label': name, 'representation': 'trellis',
                         'mask_path': str(path), 'occluded_by': blockers})
        return image, rows

    def test_revealed_instance_uses_coherent_pixels_and_preserves_measured_extent(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            image, (front, back) = self.rows(folder, {'a':[], 'b':['a']})
            back.update(reference_box=[0., 0., .2, .5], segmentation_prompt='box')
            def execute(tool, spec, work, stop):
                if tool == 'diffusion':
                    Image.new('RGB', (48,32), 'blue').save(spec['output'])
                    return {}
                self.assertEqual(Path(spec['image']).name, 'flux.png')
                output = Path(spec['output_dir'])
                output.mkdir()
                mask = Image.new('L', (48,32))
                ImageDraw.Draw(mask).rectangle((1,3,10,12), fill=255)
                mask.save(output/'box.png')
                return {'segments':[{'instance_id':'b','mask':'box.png'}]}
            result = _reveal(Mock(execute=execute), image, [front], [back], folder/'layer', Event(), 42)
            rgb, silhouette = result['b']
            with Image.open(rgb) as source, Image.open(silhouette) as mask:
                self.assertEqual(source.getpixel((2,6)), (0,0,255))
                self.assertEqual(mask.getpixel((10,6)), 255)
            with Image.open(back['reference_extent_mask']) as extent, Image.open(image) as original:
                self.assertEqual(extent.getpixel((2,6)), 255)
                self.assertEqual(extent.getpixel((10,6)), 0)
                self.assertEqual(original.getpixel((2,6)), (255,255,255))

    def test_mutual_occlusion_and_five_layer_budget(self):
        def reveal(tools, image, removed, targets, directory, stop, seed):
            return {r['object_id']: (image, Path(r['mask_path'])) for r in targets}
        for edges, expected, cyclic in (
            ({'a':['b'], 'b':['a'], 'c':['a']}, 3, True),
            ({'a':['b','c'], 'b':['a'], 'c':['a'], 'd':['a']}, 4, True),
            ({str(i): [str(i-1)] if i else [] for i in range(7)}, 5, False),
        ):
            with self.subTest(edges=edges), TemporaryDirectory() as temporary:
                folder = Path(temporary)
                image, rows = self.rows(folder, edges)
                batches = []
                with patch('capabilities.asset_generation.layout_layers._reveal', side_effect=reveal) as edit:
                    sources, layers = instance_sources(None, image, rows, folder, Event(), 42, batches.append)
                self.assertEqual(len(sources), expected)
                self.assertLessEqual(len(layers), 5)
                self.assertEqual(any(r['mutual_occlusion'] for r in layers), cyclic)
                self.assertEqual(sum(len(batch) for batch in batches), expected)
                if cyclic:
                    self.assertEqual(len(edit.call_args_list[0].args[3]), 1)
                for batch in batches:
                    for _, rgb, mask in batch:
                        with Image.open(rgb) as pixels, Image.open(mask) as seg:
                            self.assertEqual(pixels.size, seg.size)
                            self.assertLess(pixels.width, 48)

    def test_border_completion_uses_coherent_asset_and_preserves_original_evidence(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/'image.png'
            mask = root/'original_mask.png'
            reference = Image.new('RGB',(48,48),'white')
            selected = Image.new('L',(48,48))
            ImageDraw.Draw(reference).rectangle((0,12,20,32),fill='red')
            ImageDraw.Draw(selected).rectangle((0,12,20,32),fill=255)
            reference.save(source)
            selected.save(mask)
            def execute(tool, request, _, stop):
                if tool == 'diffusion':
                    Image.new('RGB',(48,48),'blue').save(request['output'])
                    return {}
                directory = Path(request['output_dir'])
                directory.mkdir()
                Image.new('L',(48,48),255).save(directory/'part.png')
                return {'segments':[{'mask':'part.png'}]}
            tools = Mock(execute=execute)
            out, segmented = _complete_at_border(tools,source,mask,{'label':'chair','segmentation_prompt':'chair'},
                                                 root/'complete',Event(),42)
            with Image.open(out) as pixels, Image.open(segmented) as result_mask:
                self.assertEqual(pixels.getpixel((24,24)), (0,0,255))
                self.assertEqual(pixels.getpixel((0,0)), (0,0,255))
                self.assertEqual(result_mask.getbbox(), (0,0,48,48))
            with Image.open(source) as original:
                self.assertEqual(original.getpixel((10,20)), (255,0,0))

    def test_session_vision_route_precedes_scene_override_for_sketches(self):
        config = {'providers': {'DSpark4A100': {'model':'default', 'roles':{'scene':{'model':'other'}}}},
                  'models': {'a':{'dsh_provider':'demo','model':'visual','url':'http://test/v1','input':['image']}}}
        selected = sketch_review_model(config, RunContext(review_provider='demo',review_model='visual'))
        self.assertEqual(selected['model'], 'visual')

    def test_production_gate_only_applies_to_a_new_scene(self):
        store = Mock()
        for submission in ({}, {'prior_scene_directory':'existing'}):
            _bind_new_design(store, {'execution_mode':'production'}, submission)
        with self.assertRaisesRegex(ValueError, 'benchforge_layout'):
            _bind_new_design(store, {'execution_mode':'production'}, {'new_scene_design':True})

    def test_authored_usd_transports_body_and_contact_parameters(self):
        program = sample()
        obj = program['objects'][0]
        obj.update(dynamic=True, mass_kg=2.5, physics={'gravity_enabled':False,'linear_damping':.2,
                   'angular_damping':.3,'static_friction':.6,'dynamic_friction':.4,'restitution':.1,
                   'center_of_mass':[0,0,.03],'diagonal_inertia':[.1,.1,.1],
                   'principal_axes':[1,0,0,0],'starts_asleep':False,'kinematic_enabled':False,
                   'linear_velocity_m_s':[0,0,1],'angular_velocity_deg_s':[0,45,0]})
        validate_program(program)
        with TemporaryDirectory() as directory:
            result = compile_scene(program,Path(directory),{})
        layer = Sdf.Layer.CreateAnonymous('physics.usda')
        self.assertTrue(layer.ImportFromString(result['usd']))
        stage = Usd.Stage.Open(layer)
        camera = stage.GetPrimAtPath('/World/Cameras/View0')
        self.assertAlmostEqual(camera.GetAttribute('clippingRange').Get()[0], .01)
        self.assertEqual(camera.GetAttribute('verticalAperture').Get(), camera.GetAttribute('horizontalAperture').Get())
        body = stage.GetPrimAtPath('/World/Objects/'+obj['id'])
        self.assertEqual(body.GetAttribute('physics:mass').Get(), 2.5)
        self.assertTrue(body.GetAttribute('physxRigidBody:disableGravity').Get())
        self.assertFalse(body.GetAttribute('physics:kinematicEnabled').Get())
        self.assertFalse(body.GetAttribute('physics:startsAsleep').Get())
        self.assertEqual(tuple(body.GetAttribute('physics:velocity').Get()), (0,0,1))
        self.assertEqual(tuple(body.GetAttribute('physics:angularVelocity').Get()), (0,45,0))
        self.assertEqual(body.GetAttribute('physics:principalAxes').Get().GetReal(), 1)
        self.assertAlmostEqual(body.GetAttribute('physxRigidBody:angularDamping').Get(), .3)
        self.assertIn('PhysxRigidBodyAPI', body.GetMetadata('apiSchemas').GetAddedOrExplicitItems())
        material = stage.GetPrimAtPath('/World/Physics/'+obj['id'])
        self.assertAlmostEqual(material.GetAttribute('physics:staticFriction').Get(), .6)

    def test_density_mass_and_collision_switch_reach_usd(self):
        program = sample()
        obj = program['objects'][0]
        obj.update(dynamic=True, mass_kg=0, physics={'density_kg_m3':780})
        validate_program(program)
        other = {**sample()['objects'][0], 'id':'decor', 'physics':{'collision_enabled':False}}
        program['objects'].append(other)
        with TemporaryDirectory() as directory:
            result = compile_scene(program,Path(directory),{})
        layer = Sdf.Layer.CreateAnonymous('density.usda')
        self.assertTrue(layer.ImportFromString(result['usd']))
        stage = Usd.Stage.Open(layer)
        body = stage.GetPrimAtPath('/World/Objects/'+obj['id'])
        self.assertFalse(body.GetAttribute('physics:mass').HasAuthoredValue())
        self.assertEqual(body.GetAttribute('physics:density').Get(), 780)
        visual = stage.GetPrimAtPath('/World/Objects/'+other['id']+'/Part0')
        self.assertFalse(visual.GetAttribute('physics:collisionEnabled').Get())
        del obj['physics']['density_kg_m3']
        with self.assertRaisesRegex(ValueError, 'mass_kg'):
            validate_program(program)
