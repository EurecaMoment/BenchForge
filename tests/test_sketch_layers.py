"""Regression checks for layered extraction and native rigid body authoring."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from pxr import Sdf, Usd
from capabilities.asset_generation.layout_draft import draft_program
from capabilities.asset_generation.layout_layers import _complete_at_border, instance_sources
from capabilities.isaac_sim.authoring import compile_scene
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
                   'center_of_mass':[0,0,.03],'diagonal_inertia':[.1,.1,.1]})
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
        self.assertAlmostEqual(body.GetAttribute('physxRigidBody:angularDamping').Get(), .3)
        self.assertIn('PhysxRigidBodyAPI', body.GetMetadata('apiSchemas').GetAddedOrExplicitItems())
        material = stage.GetPrimAtPath('/World/Physics/'+obj['id'])
        self.assertAlmostEqual(material.GetAttribute('physics:staticFriction').Get(), .6)
