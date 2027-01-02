"""Check revision-local USD and vertex reuse through the persistent compile worker."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from pxr import Usd

from capabilities.isaac_sim.asset_bundle import scene_layer_dependencies, write_mesh_layer
from capabilities.isaac_sim.authoring import compile_scene
from capabilities.isaac_sim.compile_worker import load_compiled, main
from capabilities.scene_authoring.task_scene_builder import SceneProgramBuilder
from capabilities.scene_authoring.validation.incremental import mesh_versions


class CompileLayersTests(unittest.TestCase):
    def test_camera_material_and_pose_keep_mesh_layers(self):
        mesh = {'vertices': [[0, 0, 0], [1, 0, 0], [0, 1, 1]], 'triangles': [[0, 1, 2]],
                'normals': [[0, 0, 1]] * 3, 'coordinate_frame': 'z_up'}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            assets = root / 'generated_assets'
            builder = SceneProgramBuilder('mesh_case', 'Mesh Case')
            for i in range(2):
                asset = 'asset_' + str(i) * 16
                (assets / asset).mkdir(parents=True)
                (assets / asset / 'mesh.json').write_text(json.dumps(mesh))
                builder.add_object('Mesh', object_id=f'mesh{i}', kind='mesh', size=[1, 1, 1],
                                   xy=[2 * i, 0], asset_id=asset)
            builder.add_camera(position=[0, -3, 1], target=[0, 0, 0])
            baseline = builder.to_program()
            layers = {}
            for change, expected in [('baseline', set()), ('camera', {'cameras'}),
                                     ('material', {'materials'}), ('pose', set()), ('mesh', {'mesh'})]:
                program = deepcopy(baseline)
                if change == 'camera':
                    program['cameras'][0]['position'][1] -= 1
                if change == 'material':
                    program['objects'][0]['appearance'] = {'roughness': 0.2}
                if change == 'pose':
                    program['objects'][0]['xy'][1] += 1
                    program['objects'][0]['yaw_deg'] = 15
                if change == 'mesh':
                    source = assets / program['objects'][0]['asset_id'] / 'mesh.json'
                    source.write_text(json.dumps({**mesh, 'triangles': [[2, 1, 0]]}))
                attempt = root / change
                attempt.mkdir()
                (attempt / 'capture.json').write_text(json.dumps({'program': program, 'settings': {}}))
                (attempt / 'mesh-versions.json').write_text(json.dumps(mesh_versions(root, program)))
                with patch.object(sys, 'argv', ['compile_worker', str(attempt), str(assets)]):
                    main()
                layers[change] = {row['relative_path']: row['path'] for row in
                                  scene_layer_dependencies(attempt / 'scene.usdc')}
                original = layers['baseline']
                self.assertEqual({name.split('-')[0] for name in original.keys() ^ layers[change].keys()}, expected)
                for name in original.keys() & layers[change].keys():
                    self.assertTrue(original[name].samefile(layers[change][name]))

                packed = {}
                direct = compile_scene(program, assets, {}, packed_meshes=packed, array_vertices=True)
                write_mesh_layer(direct['usd'], packed, attempt / 'direct.usdc')
                actual = Usd.Stage.Open(str(attempt / 'scene.usdc'))
                standard = Usd.Stage.Open(str(attempt / 'direct.usdc'))
                expected_specs = standard.Flatten(addSourceFileComment=False).ExportToString().splitlines()
                actual_specs = actual.Flatten(addSourceFileComment=False).ExportToString().splitlines()
                self.assertEqual(expected_specs, [line for line in actual_specs
                                                  if not line.strip().startswith('reorder nameChildren')])
                staged = load_compiled(attempt / 'compiled-inputs.json')
                for identity in direct['entities']:
                    np.testing.assert_equal(staged['entities'][identity]['geometry_parts'][0]['vertices'],
                                            direct['entities'][identity]['geometry_parts'][0]['vertices'])
