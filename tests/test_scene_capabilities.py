import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capabilities.scene_library.capability_catalog import register_accepted_scene, scene_capabilities
from database.access import AccessScope
from service_access.access_scope import TrustedAccess


class SceneCapabilitiesTests(unittest.TestCase):
    def test_native_measurements_and_unobserved_candidates_remain_distinct(self):
        program = {
            'scene_id': 'room',
            'objects': [{'id': 'chair', 'asset_id': 'asset_chair', 'xy': [1, 2],
                         'size': [1, 1, 2], 'dynamic': True, 'joints': ['declared_hinge']}],
            'cameras': [{'id': 'view_0'}, {'id': 'view_1'}],
        }
        evidence = {
            'entities': {'chair': {'id': 'chair', 'current_center': [1, 2, 0.9],
                                   'collision': {'paths': ['/Chair/Collision']}}},
            'frames': [{'frame_id': 'view_0', 'camera': {'K': [[1, 0, 0], [0, 1, 0], [0, 0, 1]]},
                        'image_size': {'width': 1024, 'height': 1024}, 'objects': [
                            {'object_id': 'chair', 'valid_for_question_generation': True,
                             'mask': {'area_px': 1800}},
                            {'object_id': 'hidden', 'valid_for_question_generation': False},
                        ]}],
            'interaction': {'validated': False},
        }
        result = scene_capabilities(program, evidence, {'passed': True, 'enforced': True})
        chair, = result['objects']
        self.assertEqual(chair['verified']['current_center'], [1, 2, 0.9])
        self.assertNotIn('joints', chair['verified'])
        self.assertEqual(chair['declared']['joints'], ['declared_hinge'])
        self.assertEqual(chair['visible_in'], ['view_0'])
        self.assertEqual(result['views'][0]['object_ids'], ['chair'])
        self.assertEqual(result['candidates']['cameras'], [{'id': 'view_1'}])
        self.assertFalse(result['interaction']['validated'])

    def test_registration_uses_the_authorized_plan_owner_and_frozen_program(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / 'capture').mkdir()
            program = {'scene_id': 'room', 'objects': [], 'cameras': []}
            (folder / 'program.json').write_text(json.dumps(program), encoding='utf-8')
            (folder / 'capture/evidence.json').write_text('{}', encoding='utf-8')
            scene = {'task_id': 'sf_test.scene0', 'revision': 2, 'source_directory': str(folder)}
            acceptance = {'passed': True, 'enforced': True}
            task = {'result': {'scene_review': {'production_acceptance': acceptance}}}
            scope = AccessScope('host', 'parent', 'workspace', 'owner', 1, 1)
            owner = TrustedAccess(scope, str(folder))
            with patch('storage.question_groups.ProductionGraph') as graph:
                graph.return_value.register_scene.return_value = {'scene_version_id': 'scene-version-2'}
                result = register_accepted_scene(scene, task, owner)
            graph.assert_called_once_with(str(folder), session_id='parent')
            args, kwargs = graph.return_value.register_scene.call_args
            self.assertEqual(args, ('sf_test.scene0', 2, program))
            self.assertEqual(kwargs['acceptance'], acceptance)
            self.assertEqual(result['scene_version_id'], 'scene-version-2')


if __name__ == '__main__':
    unittest.main()
