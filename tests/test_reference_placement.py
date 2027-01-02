from unittest import TestCase
from capabilities.scene_authoring.geometry.reference_placement import retain_reference_placement


class ReferencePlacementTests(TestCase):
    def test_renamed_asset_and_reference_camera_survive_repair(self):
        camera = {'position': [0, 0, 1.8], 'target': [0, 1, 1.7]}
        anchor = {'id': 'bench_front', 'kind': 'mesh', 'asset_id': 'bench1',
                  'xy': [-2, 5], 'size': [2, .7, .8], 'support': 'ground'}
        estimate = {'scene_program_draft': {'objects': [anchor], 'cameras': [camera]}}
        obj = {**anchor, 'id': 'bench_a', 'xy': [0, 10]}
        program = {'cameras': [{'id': 'entry', 'position': [0, 0, 5]}], 'objects': [obj]}
        result = retain_reference_placement(program, estimate)
        self.assertEqual(result['objects'][0]['xy'], [-2, 5])
        self.assertEqual(result['cameras'][0], {'id': 'entry', **camera})
        self.assertEqual(obj['xy'], [0, 10])
        obj['metadata'] = {'reference_adjustment': {'reason': 'collision', 'fields': ['xy'],
                                                   'evidence': 'The seat intersects the left wall.'}}
        self.assertEqual(retain_reference_placement(program, estimate)['objects'][0]['xy'], [0, 10])
        obj['metadata']['reference_adjustment']['reason'] = 'severe_mesh_damage'
        obj['metadata']['reference_adjustment'].pop('fields')
        self.assertEqual(retain_reference_placement(program, estimate)['objects'][0]['xy'], [-2, 5])
