"""Regression coverage for dependency-local geometry and native camera reuse."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import numpy as np
from PIL import Image

from capabilities.isaac_sim.incremental_capture import (
    frame_artifacts, reusable_frames, restore_frames, save_checkpoint,
    SCHEMA, check_reuse_renderer, validate_native_render,
)
from capabilities.isaac_sim.native_intersections import CollisionMesh, TriangleBounds, triangle_crossing
from capabilities.scene_authoring.validation.incremental import revision_changes, read_record
from capabilities.scene_authoring.validation.evidence_versions import freeze_admitted_program, verify_admitted_program
from capabilities.scene_authoring.validation.preflight import inspect_program
from storage.files import write_json
from test_scene_diagnostics import sample


class IncrementalCaptureTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'revision_0'
        self.capture = self.source / 'capture'
        self.capture.mkdir(parents=True)
        self.program = {
            'objects': [{'id': 'surface', 'support': 'ground', 'dynamic': False, 'kind': 'box'},
                        {'id': 'prop', 'support': 'surface', 'dynamic': False, 'kind': 'box'},
                        {'id': 'other', 'support': 'ground', 'dynamic': False, 'kind': 'box'}],
            'cameras': [{'id': 'front'}, {'id': 'side'}],
        }

    def test_dirty_support_dependents_and_illumination(self):
        current = deepcopy(self.program)
        current['objects'][0]['xy'] = [3, 0]
        delta = revision_changes(self.program, current, brief={'relations': [
            {'source': 'other', 'target': 'ground'}, {'source': 'prop', 'target': 'surface'},
        ]})
        self.assertEqual(delta['changed_objects'], ['surface'])
        self.assertEqual(delta['affected_objects'], ['prop', 'surface'])
        self.assertEqual(delta['affected_relations'], [1])
        self.assertEqual(delta['affected_views'], [0, 1])

    def test_deep_support_chain_has_linear_dependency_reads(self):
        reads = []

        class ObjectRecord(dict):
            def get(self, key, default=None):
                if key == 'support':
                    reads.append(self['id'])
                return super().get(key, default)

        count = 512
        objects = [ObjectRecord(id=f'node-{i}', kind='box', dynamic=False,
                                support=f'node-{i - 1}' if i else 'ground') for i in range(count)]
        objects.append(ObjectRecord(id='independent', kind='box', dynamic=False, support='ground'))
        previous = {'objects': objects, 'cameras': []}
        current = deepcopy(previous)
        current['objects'][0]['xy'] = [1., 0.]
        delta = revision_changes(previous, current)
        self.assertEqual(delta['changed_objects'], ['node-0'])
        self.assertEqual(set(delta['affected_objects']), {f'node-{i}' for i in range(count)})
        self.assertLessEqual(len(reads), 4 * len(objects))

    def test_support_removal_mount_retarget_and_cycles_invalidate_dependents(self):
        previous = {'objects': [
            {'id': 'base', 'kind': 'box', 'support': 'ground'},
            {'id': 'top', 'kind': 'box', 'support': 'base'},
            {'id': 'lamp', 'kind': 'box', 'support': 'ground',
             'metadata': {'spatial_attachment': {'target': 'top'}}},
            {'id': 'independent', 'kind': 'box', 'support': 'ground'},
        ], 'cameras': []}
        current = deepcopy(previous)
        current['objects'] = current['objects'][1:]
        current['objects'][0]['support'] = 'ground'
        self.assertEqual(set(revision_changes(previous, current)['affected_objects']), {'base', 'top', 'lamp'})
        cycle = deepcopy(previous)
        cycle['objects'][0]['support'] = 'lamp'
        self.assertEqual(set(revision_changes(previous, cycle)['affected_objects']), {'base', 'top', 'lamp'})

    def test_formal_camera_bundle_reuse_requires_complete_frozen_artifacts(self):
        frames = [{'frame_id': f'view_{i}', 'quality': {'passed': True},
                   'render_settings': {'resolution': [1024, 1024], 'samples_per_pixel': 1024,
                                       'render_backend': 'tianshu', 'path_bounces': 32}} for i in range(2)]
        for i in range(2):
            for file in frame_artifacts(self.capture, i):
                if file.suffix == '.png':
                    Image.new('RGB', (16, 16), (80, 140, 200)).save(file)
                else:
                    file.write_bytes(file.name.encode())
        write_json(self.capture / 'program.json', self.program)
        write_json(self.capture / 'report.json', {'token': 'original', 'status': 'captured', 'mode': 'persistent_scene'})
        write_json(self.capture / 'evidence.json', {'token': 'original', 'session_id': 'session', 'frames': frames})
        base = {'schema': SCHEMA, 'program': self.program, 'mesh_versions': {},
                'settings': {'image_size': 2048}, 'textures': {}, 'physics': {'stable': True}, 'world_prims': []}
        cameras = ['/Camera/View0', '/Camera/View1']
        save_checkpoint(self.capture, base, frames, {'cameras': cameras}, 'original', [], {}, None, {})
        checkpoint = read_record(self.capture / 'incremental_capture.json')
        current = deepcopy(base)
        upgraded = reusable_frames(self.source, checkpoint, current, [0, 1], cameras, [],
                                   resolutions={0: 1024, 1: 1536}, spp=1024)
        self.assertEqual(set(upgraded), {0})
        current['program']['cameras'][1]['exposure'] = 1
        retained = reusable_frames(self.source, checkpoint, current, [0, 1], cameras, [])
        self.assertEqual(set(retained), {0})
        restored = self.root / 'copy'
        restored.mkdir()
        restored_frames = restore_frames(self.source, restored, retained)
        self.assertEqual([row['frame_id'] for row in restored_frames], ['view_0'])
        self.assertTrue(restored_frames[0]['quality']['passed'])
        self.assertIsNone(restored_frames[0]['quality']['exposure']['reason'])
        self.assertEqual(restored_frames[0], read_record(restored / 'view_0.json'))
        self.assertEqual((restored / 'view_0.png').read_bytes(), (self.capture / 'view_0.png').read_bytes())
        current['program']['objects'][2]['dynamic'] = True
        self.assertEqual(reusable_frames(self.source, checkpoint, current, [0, 1], cameras, []), {})
        current['program']['objects'][2]['dynamic'] = False
        current['settings']['image_size'] = 1024
        self.assertEqual(reusable_frames(self.source, checkpoint, current, [0, 1], cameras, []), {})
        current['settings'] = base['settings']
        (self.capture / 'view_0_valid.npy').unlink()
        self.assertEqual(reusable_frames(self.source, checkpoint, current, [0, 1], cameras, []), {})

    def test_renderer_bounce_change_invalidates_retained_frame(self):
        renderer = {'renderer': 'COREX path tracing', 'render_backend': 'tianshu', 'path_bounces': 32}
        reusable = {0: {'frame': {'render_settings': renderer}}}
        requests = Mock()
        frame = {**renderer, 'camera': '/Camera/View0', 'resolution': [64, 64], 'spp': 1}
        requests.extension.return_value = (Mock(job_id='probe'), {'physics_tick': 180, 'frames': [frame]})
        self.assertEqual(check_reuse_renderer(requests, 'scene', 180, ['/Camera/View0'], reusable,
                                              {'size': 2048, 'spp': 1024}), (reusable, 'probe'))
        frame['path_bounces'] = 16
        self.assertEqual(check_reuse_renderer(requests, 'scene', 180, ['/Camera/View0'], reusable,
                                              {'size': 2048, 'spp': 1024}), ({}, 'probe'))
        with self.assertRaisesRegex(ValueError, 'bounce'):
            validate_native_render({**frame, 'resolution': [2048, 2048], 'spp': 1024}, 2048, 1024)
        with self.assertRaisesRegex(ValueError, 'bounce'):
            validate_native_render({**frame, 'resolution': [1024, 1024], 'spp': 1024},
                                   1024, 1024, adaptive=True)

    def test_formal_render_mode_and_sampling_match_frozen_request(self):
        hybrid = {'resolution': [2048, 2048], 'render_mode': 'hybrid', 'render_backend': 'tianshu',
                  'requested_spp': 64, 'spp': 1, 'path_bounces': 0}
        for adaptive in (True, False):
            with self.subTest(adaptive=adaptive):
                validate_native_render(hybrid, 2048, 64, adaptive=adaptive, render_mode='hybrid')
                for changes in ({'spp': 64}, {'path_bounces': 32}, {'requested_spp': 32},
                                {'render_mode': 'path_trace'}, {'resolution': [1024, 1024]}):
                    with self.subTest(changes=changes), self.assertRaises(ValueError):
                        validate_native_render({**hybrid, **changes}, 2048, 64, adaptive=adaptive, render_mode='hybrid')
                with self.assertRaisesRegex(ValueError, 'render mode'):
                    validate_native_render(hybrid, 2048, 1, adaptive=adaptive, render_mode='path_trace')
        historical = {key: value for key, value in hybrid.items() if key not in ('render_mode', 'requested_spp')}
        historical.update(spp=64, path_bounces=32)
        validate_native_render(historical, 2048, 64, adaptive=True)
        with self.assertRaisesRegex(ValueError, 'render mode'):
            validate_native_render(historical, 2048, 64, adaptive=True, render_mode='hybrid')
        with self.assertRaisesRegex(ValueError, 'sampling'):
            validate_native_render({**historical, 'requested_spp': 48}, 2048, 64, adaptive=True)

    def test_hybrid_metadata_and_checkpoint_preserve_actual_and_requested_spp(self):
        from capabilities.isaac_sim.evidence import render_metadata

        original = {'resolution': [1024, 1024], 'render_mode': 'hybrid', 'render_backend': 'tianshu',
                    'renderer': 'PyTorch3D with CoreX PBR and ray-traced shadows',
                    'requested_spp': 64, 'spp': 1, 'path_bounces': 0}
        render = render_metadata(original)
        self.assertEqual((render['samples_per_pixel'], render['requested_spp'], render['render_mode']),
                         (1, 64, 'hybrid'))
        frame = {'frame_id': 'view_0', 'quality': {'passed': True}, 'render_settings': render}
        for file in frame_artifacts(self.capture, 0):
            if file.suffix == '.png':
                Image.new('RGB', (16, 16), (80, 140, 200)).save(file)
            else:
                file.touch()
        cameras = ['/Camera/View0']
        base = {'schema': SCHEMA, 'program': self.program, 'mesh_versions': {}, 'settings': {},
                'textures': {}, 'physics': {'stable': True}, 'world_prims': []}
        write_json(self.capture / 'program.json', self.program)
        write_json(self.capture / 'report.json', {'token': 'original', 'status': 'captured', 'mode': 'persistent_scene'})
        write_json(self.capture / 'evidence.json', {'token': 'original', 'frames': [frame]})
        save_checkpoint(self.capture, base, [frame], {'cameras': cameras}, 'original', [], {}, None, {})
        args = (self.source, read_record(self.capture / 'incremental_capture.json'), base, [0], cameras, [])
        self.assertEqual(set(reusable_frames(*args, resolutions={0: 1024}, spp=64, render_mode='hybrid')), {0})
        self.assertFalse(reusable_frames(*args, resolutions={0: 1024}, spp=32, render_mode='hybrid'))
        self.assertFalse(reusable_frames(*args, resolutions={0: 1024}, spp=1, render_mode='path_trace'))
        self.assertFalse(reusable_frames(*args, render_mode='path_trace'))
        self.assertEqual(set(reusable_frames(*args, resolutions={0: 1024}, spp={0: 64},
                                             render_mode={0: 'hybrid', 1: 'path_trace'})), {0})

    def test_program_geometry_preview_reuses_the_unaffected_object(self):
        initial = sample()
        other = deepcopy(initial['objects'][0])
        other.update(id='other', xy=[8, 0])
        initial['objects'].append(other)
        write_json(self.source / 'program.json', initial)
        first = inspect_program(self.root, initial, policy={})
        write_json(self.source / 'scene_admission.json', first)
        current = deepcopy(initial)
        current['objects'][0]['xy'] = [1, 0]
        report = inspect_program(self.root, current, policy={}, prior_scene_directory=self.source)
        self.assertEqual(report['geometry_preview']['reused_objects'], ['other'])
        self.assertEqual(report['geometry_checkpoint']['delta']['affected_objects'], ['unknown_object'])

    def test_capture_requires_exact_admitted_program_and_sources(self):
        unit = {'revision': 0, 'intent': {'capture_options': {'view_indices': [0]}},
                'scene_snapshot_required': True}
        meshes = {'asset': {'asset.glb': [10, 20, 30]}}
        write_json(self.source / 'program.json', self.program)
        with self.assertRaisesRegex(ValueError, 'snapshot is missing'):
            verify_admitted_program(self.source, unit, self.program, meshes)
        freeze_admitted_program(self.source, self.program, unit['intent']['capture_options'],
                               {'geometry_checkpoint': {'mesh_versions': meshes}})
        verify_admitted_program(self.source, unit, self.program, meshes)
        with self.assertRaisesRegex(ValueError, 'Registered mesh inputs'):
            verify_admitted_program(self.source, unit, self.program, {})
        changed_options = {**unit, 'intent': {'capture_options': {'view_indices': [1]}}}
        with self.assertRaisesRegex(ValueError, 'Capture options differ'):
            verify_admitted_program(self.source, changed_options, self.program, meshes)
        changed = deepcopy(self.program)
        changed['cameras'][0]['exposure'] = 1
        write_json(self.source / 'program.json', changed)
        with self.assertRaisesRegex(ValueError, 'SceneProgram differs'):
            verify_admitted_program(self.source, unit, self.program, meshes)

    def test_triangle_crossing_has_actual_interior_witness(self):
        horizontal = TriangleBounds(np.array([[[0., 0., 0.], [2., 0., 0.], [0., 2., 0.]]]))
        vertical = TriangleBounds(np.array([[[.5, .5, -1], [.5, .5, 1], [.5, 3., 0.]]]))
        witnessed = triangle_crossing(horizontal, vertical)
        self.assertEqual(witnessed['status'], 'crossing')
        self.assertEqual(witnessed['intersection_point_m'], [.5, 1.5, 0.])
        coplanar = TriangleBounds(np.array([[[.2, .2, 0.], [.5, .2, 0.], [.2, .5, 0.]]]))
        self.assertEqual(triangle_crossing(horizontal, coplanar)['status'], 'no_interior_crossing_found')

    def test_large_collider_clipping_keeps_native_triangle_indices(self):
        fixed = np.array([[0., 0., 0.], [2., 0., 0.], [0., 2., 0.]])
        crossing = np.array([[.5, .5, -1.], [.5, .5, 1.], [.5, 3., 0.]])
        far = np.array([fixed + [10. * (i + 1), 0., 0.] for i in range(39)])
        triangles = np.concatenate((far, crossing[None], far))
        faces = np.arange(triangles.size // 3).reshape(-1, 3)

        class ChunkedMesh(CollisionMesh):
            chunk_size = 16

        mesh = ChunkedMesh({'points': triangles.reshape(-1, 3), 'faces': faces}, None)
        clipped = mesh.near((fixed.min(axis=0), fixed.max(axis=0)))
        match = triangle_crossing(TriangleBounds(fixed[None]), clipped)
        self.assertEqual(match['collision_triangle_indices'], [0, 39])

        # A single witness must also survive the odd leaf at a BVH level.
        full = triangle_crossing(TriangleBounds(fixed[None]), TriangleBounds(triangles))
        self.assertEqual(full['collision_triangle_indices'], [0, 39])
        self.assertIsNone(mesh.near((np.array([-2., -2., -2.]), np.array([-1., -1., -1.]))))


if __name__ == '__main__':
    unittest.main()
