from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from PIL import Image

from capabilities.dataset_authoring.camera_publication import publish_certified_rgbd
from capabilities.dataset_authoring.fixed_native import Capture
from capabilities.dataset_authoring.stock_calibrated_views import _matrix_choice
from capabilities.dataset_authoring.stock_object_views import bind_instance_markers, match_objects
from storage.artifacts import write


class CorrespondenceBindings(TestCase):
    def test_bind_and_publish_only_verified_instance_pixels(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / 'capture'
            capture.mkdir()
            entities = {key: {'id': key, 'prim_path': '/' + key} for key in ('first', 'second')}
            write(capture / 'evidence.json', {'entities': entities})
            media = []
            for frame in ('view_4', 'view_7'):
                image = capture / (frame + '.png')
                media.append(str(image))
                Image.new('RGB', (128, 80), 'gray').save(image)
                write(capture / (frame + '.json'), {
                    'frame_id': frame, 'image': image.name,
                    'objects': [{'object_id': key, 'mask': {'area_px': 3000}} for key in entities],
                    'instance_info': {'idToLabels': {'1': '/first', '2': '/second'}}})
                mask = np.ones((80, 128), np.uint16)
                mask[:, 64:] = 2
                mask[35:45, 27:37] = 0
                np.save(capture / (frame + '_instance.npy'), mask)
            receipt = {'source_directory': folder, 'artifacts': list(capture.iterdir())}
            record = {'media': media}
            source = Capture(record, root, receipt)
            authored = {'objects': ['A', 'B'],
                        'viewA': {'index': 0, 'marker_entities': {'A': 'first', 'B': 'second'}},
                        'viewB': {'index': 1, 'marker_entities': {'X': 'second', 'Y': 'first'}}}
            bound = bind_instance_markers(source, authored)
            self.assertNotIn('first', str(bound))
            self.assertEqual(match_objects(source, bound), {'matches': {'A': 'Y', 'B': 'X'}})
            self.assertEqual(bind_instance_markers(source, bound), bound)
            record.update(parameters=bound, question_spec={
                'stem': 'Match the objects in Figure 1 and Figure 2.', 'context': [],
                'conditions': ['Match by object identity.'], 'response': 'Return a JSON map.',
                'media_labels': ['Figure 1', 'Figure 2'], 'options': [], 'parameter_bindings': bound})
            deps = publish_certified_rgbd(record, {'id': 'C27-T03'}, root, receipt, root / 'public', {})
            self.assertEqual(len(record['assets']), 2)
            self.assertIn(capture / 'view_7_instance.npy', deps)
            self.assertEqual([ref['role'] for ref in record['question_spec']['observation_inputs'][-2:]],
                             ['marker_image', 'marker_image'])
            with self.assertRaisesRegex(ValueError, 'independent of the original capture'):
                source.view(7)
            with self.assertRaisesRegex(ValueError, 'without simultaneous'):
                bind_instance_markers(source, {**authored, 'viewB': {**authored['viewB'], 'markers': {}}})
            del bound['viewB']['markers']['Y']
            with self.assertRaisesRegex(ValueError, 'Missing destination'):
                match_objects(source, bound)

    def test_wrong_axis_candidates_remain_rejected_with_conversion_hint(self):
        options = {'A': np.eye(3).tolist(), 'B': np.diag([-1, -1, 1]).tolist()}
        with self.assertRaisesRegex(ValueError, '0 matches.*R_B @ R_A'):
            _matrix_choice(options, np.diag([-1, 1, -1]))
