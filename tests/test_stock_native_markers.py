import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np

from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.fixed_geometry import PROGRAMS
from capabilities.dataset_authoring.answer_contracts import production_binding_issue
from capabilities.task_catalog.catalog_source import catalog_definitions
from capabilities.task_catalog.execution_support import supports


class MarkerTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        directory = root / 'capture'
        directory.mkdir()
        entities = {'a': {'id': 'a', 'prim_path': '/a', 'kind': 'cube', 'current_center': [0, 0, 0]},
                    'b': {'id': 'b', 'prim_path': '/b', 'kind': 'sphere', 'current_center': [1, 0, 0]}}
        (directory/'evidence.json').write_text(json.dumps({'entities': entities}))
        for i in (0, 1):
            stem = f'view_{i}'
            (directory/f'{stem}.png').touch()
            matrix = np.eye(4)
            matrix[3, 0] = i
            view = {'frame_id': stem, 'image': f'{stem}.png', 'depth_kind': 'optical_axis_z_m',
                    'camera': {'T_world_camera_usd': matrix.tolist(), 'matrix_layout': 'usd_row_vectors',
                               'pixel_center_offset_px': [0, 0], 'K': np.eye(3).tolist()},
                    'objects': [{'object_id': key, 'mask': {'area_px': 64}} for key in entities],
                    'instance_info': {'idToLabels': {'1': '/a', '2': '/b'}}}
            (directory/f'{stem}.json').write_text(json.dumps(view))
            np.save(directory/f'{stem}_depth.npy', np.ones((1, 4)))
            np.save(directory/f'{stem}_valid.npy', np.ones((1, 4), dtype=bool))
            np.save(directory/f'{stem}_instance.npy', [[1, 1, 2, 2]] if i == 0 else [[1, 2, 2, 2]])
        self.capture = Capture({'media': ['view_0.png', 'view_1.png']}, directory,
                               {'source_directory': root, 'artifacts': list(directory.iterdir())})

    def test_fact_and_graph_bindings(self):
        for t in catalog_definitions():
            if t['id'] in ('C32-T02', 'C32-T03', 'C60-T03'):
                self.assertIsNone(production_binding_issue(t, supports(t['id'])))
        scene = {'objects': ['a', 'b'], 'views': [0, 1]}
        descriptions = {'i': [['a', 'kind', 'cube'], ['b', '+X', 'a']],
                        'j': [['a', 'kind', 'cube'], ['b', '-X', 'a']]}
        graphs = {'i': {'nodes': {'a': 'sphere', 'b': 'cube'}, 'edges': [['b', '+X', 'a']]},
                  'j': {'nodes': {'a': 'cube', 'b': 'sphere'}, 'edges': [['a', '-X', 'b']]}}
        self.assertEqual(PROGRAMS['C32-T02'](self.capture, {'scene': scene, 'descriptions': descriptions}),
                         {'choice_id': 'i'})
        self.assertEqual(PROGRAMS['C32-T03'](self.capture, {'scene': scene, 'graphs': graphs}), {'choice_id': 'j'})

    def test_persistent_surface_point(self):
        p = {'views': [0, 1], 'unit': 'cm',
             'pointA': {'id': 's', 'object': 'a', 'pixels': [[1, 0], [0, 0]]},
             'pointB': {'id': 't', 'object': 'b', 'pixels': [[2, 0], [1, 0]]}}
        self.assertEqual(PROGRAMS['C60-T03'](self.capture, p),
                         {'vector': [100, 0, 0], 'unit': 'cm', 'frame': 'world XYZ'})
        p['pointB']['pixels'][1][0] += 1
        with self.assertRaisesRegex(ValueError, 'inconsistent'):
            PROGRAMS['C60-T03'](self.capture, p)
