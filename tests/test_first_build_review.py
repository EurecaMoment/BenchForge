import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from capabilities.asset_generation import first_build_review as review
from capabilities.asset_generation.layout import validate_layout
from service_access.access_scope import access_context, TrustedAccess
from database.access import AccessScope
from storage.files import write_json


import sys
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux production filesystem and renderer")

class FirstBuildReviewTests(unittest.TestCase):
    def test_reviewed_authored_mesh_stays_bound_to_the_admitted_asset(self):
        from capabilities.scene_authoring.validation import acceptance, evidence_versions

        asset_id = 'asset_1234567890abcdef'
        program = {'objects': [{'id': 'plant', 'kind': 'mesh', 'asset_id': asset_id}]}
        bindings = {'plant': asset_id}
        mesh_file_versions = {asset_id: {'mesh.glb': [100, 1, 2]}}
        admission = {'geometry_checkpoint': {'mesh_versions': mesh_file_versions}}
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence_versions.freeze_admitted_program(root, program, {}, admission, reviewed_mesh_bindings=bindings)
            with patch('capabilities.scene_authoring.validation.incremental.mesh_versions',
                       return_value=mesh_file_versions) as versions:
                self.assertEqual(evidence_versions.reviewed_capture_meshes(root, root, program), bindings)
                versions.return_value = {}
                with self.assertRaisesRegex(ValueError, 'changed after capture admission'):
                    evidence_versions.reviewed_capture_meshes(root, root, program)

            changed = {'objects': [{**program['objects'][0], 'asset_id': 'asset_fedcba0987654321'}]}
            with self.assertRaisesRegex(ValueError, 'different SceneProgram'):
                evidence_versions.reviewed_capture_meshes(root, root, changed)
            with patch.object(acceptance, '_policy_for_mode', return_value={'production': True}), patch.object(
                    acceptance, 'inspect_program', return_value={'passed': True}) as inspect:
                acceptance.admit_program(root, program, reviewed_mesh_bindings=bindings)
                self.assertEqual(inspect.call_args.kwargs['reviewed_authored_meshes'], {'plant'})
                acceptance.admit_program(root, changed, reviewed_mesh_bindings=bindings)
                self.assertFalse(inspect.call_args.kwargs['reviewed_authored_meshes'])

    def test_trellis_provenance_from_service_record_after_access_check(self):
        from capabilities.scene_authoring.validation.first_build_assets import trellis_registration

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = root / 'shared.json'
            private = root / 'private.json'
            asset_id = 'asset_1234567890abcdef'
            write_json(shared, {'asset_id': asset_id, 'status': 'generated'})
            write_json(private, {'asset_id': asset_id, 'status': 'generated', 'source': ['fasttrellis2']})
            target = 'capabilities.scene_authoring.validation.first_build_assets.registered_asset_record'
            with patch(target, return_value=json.loads(private.read_text())) as asset_path:
                self.assertTrue(trellis_registration(root, asset_id, access=object()))
                self.assertEqual(asset_path.call_count, 1)
            with patch(target, side_effect=PermissionError('asset is outside this scope')) as asset_path:
                self.assertFalse(trellis_registration(root, asset_id, access=object()))
                asset_path.assert_called_once()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.design_id, self.ref_id, self.render_id = [f'sf_{i:016x}.scene0' for i in range(3)]
        self.store = SimpleNamespace(root=root, repo=SimpleNamespace(engine=None),
            directory=lambda tid, revision: root / tid / f'revision_{revision}')
        self.design = self.store.directory(self.design_id, 0)
        self.build = root / 'first'
        self.build.mkdir()
        source = {'kind': 'scene_plan', 'path': '/plan', 'scene_design_id': 'shelf'}
        self.camera = {'id': 'front', 'position': [0, -2, 1], 'target': [0, 0, 1]}
        self.program = {'scene_id': 'shelf', 'provenance': {'sources': [source]},
                        'cameras': [self.camera], 'objects': [
                          {'id': 'cup', 'kind': 'cylinder', 'xy': [0, 0]},
                          {'id': 'shelf', 'kind': 'box', 'xy': [0, 0]}]}
        write_json(self.design / 'layout_reference.json', {'scene_design': {'source': source},
                   'instance_analysis': {'status': 'deferred_until_first_scene_render'}})
        write_json(self.build / 'scene_program.json', self.program)
        write_json(self.build / 'camera.json', {'camera': self.camera})
        write_json(self.build / 'manifest.json', {
            'schema': 'benchforge.pbr-first-build/v1', 'scene_id': 'shelf', 'camera_id': 'front',
            'camera': 'camera.json', 'program': 'scene_program.json', 'rgb': 'rgb.png',
            'object_ids': 'object_ids.png', 'height': 16, 'width': 16,
            'objects': [{'object_id': 'cup', 'pixel_id': 1}, {'object_id': 'shelf', 'pixel_id': 2}]})
        # Both object masks cover exactly the actual cup pixels, with contrasting materials.
        ids = np.zeros((16, 16), dtype=np.uint16)
        ids[2:10, 4:9] = 1
        ids[10:16] = 2
        Image.fromarray(ids).save(self.build / 'object_ids.png')
        self.tasks = {}
        for task_id, source_image, color, tool in [
            (self.design_id, self.design / 'layout_reference.png', [200, 20, 20], 'layout'),
            (self.render_id, self.build / 'rgb.png', [20, 20, 200], 'sam3'),
            (self.ref_id, self.design / 'layout_reference.png', [200, 20, 20], 'sam3')]:
            rgb = np.zeros((16, 16, 3), dtype=np.uint8)
            rgb[ids == 1] = color
            Image.fromarray(rgb).save(source_image)
            directory = self.store.directory(task_id, 0)
            self.tasks[task_id.split('.')[0]] = {'id': task_id, 'state': 'SUCCEEDED',
                'unit': {'revision': 0, 'workflow': tool if tool == 'layout' else 'generation',
                         'intent': {'tool': tool}}}
            if tool == 'sam3':
                mask = directory / 'generation_stage' / 'segmentation' / 'mask.png'
                mask.parent.mkdir(parents=True)
                Image.fromarray(np.uint8(ids == 1) * 255).save(mask)
                write_json(directory / 'generation_stage.json', {'tool': 'sam3',
                    'parameters': {'source_image': str(source_image), 'instances': [{'id': 'cup'}]},
                    'segments': [{'instance_id': 'cup', 'mask': 'mask.png', 'source_path': str(mask)}]})
        self.store.snapshot = lambda run: {'state': 'SUCCEEDED', 'tasks': [self.tasks[run]]}
        self.request = {'design_task_id': self.design_id, 'first_build_manifest_path': str(self.build / 'manifest.json'),
                        'reference_sam_task_id': self.ref_id, 'render_sam_task_id': self.render_id,
                        'defects': [{'object_id': 'cup', 'reason': 'The reference cup is red; the rendered cup is blue.'}]}
        self.enterContext(access_context(TrustedAccess(AccessScope('host', 's', 'w', 'o', 1, 1), str(root))))
        self.enterContext(patch.object(review, 'require_run'))
        self.enterContext(patch('capabilities.asset_generation.generation.GenerationTools.source_path',
                                side_effect=Path))

    def test_aggregate_view_list_requires_renderer_manifest(self):
        path = self.build / 'manifest.json'
        manifest = json.loads(path.read_text())
        manifest['views'] = [{'camera_id': manifest.pop('camera_id'), 'rgb': 'rgb.png'}]
        write_json(path, manifest)
        with self.assertRaisesRegex(ValueError, r'missing camera_id.*manifest\.json'):
            review.review_first_build(self.store, self.request)

    def test_empty_and_unreviewed_tool(self):
        result = review.review_first_build(self.store, {**self.request, 'defects': []})
        self.assertEqual([], result['approved_refinements'])
        review.validate_review_program(self.store.root, self.design, result['review_id'], self.program)
        review.bind_reviewed_generation(self.store, {'source_image': 'ordinary.png', 'objects': []})
        self.assertEqual(result['review_id'], validate_layout({'mode': 'reference',
            'design_task_id': self.design_id, 'first_build_review_id': result['review_id']})['first_build_review_id'])

    def test_scene_plan_binding_uses_identity_fields(self):
        program = copy.deepcopy(self.program)
        source, = program['provenance']['sources']
        source.update(notes='layout reference only', design_task_id=self.design_id)
        path = self.build / 'scene_program.json'
        write_json(path, program)
        result = review.review_first_build(self.store, {**self.request, 'defects': []})
        review.validate_review_program(self.store.root, self.design, result['review_id'], program)
        source['notes'] = 'Published camera reference'
        review.validate_review_program(self.store.root, self.design, result['review_id'], program)

        for invalid_sources in ([{**source, 'scene_design_id': 'other'}],
                                [{**source, 'path': '/other-plan'}], [source, source]):
            program['provenance']['sources'] = invalid_sources
            write_json(path, program)
            with self.assertRaisesRegex(ValueError, 'same S1 design'):
                review.review_first_build(self.store, {**self.request, 'defects': []})

    def test_camera_acceptance_metadata_does_not_change_preview_identity(self):
        program = copy.deepcopy(self.program)
        camera, = program['cameras']
        camera.update(required_object_ids=['cup'], label='Front view', role='external')
        path = self.build / 'scene_program.json'
        write_json(path, program)
        request = {**self.request, 'defects': []}
        review.review_first_build(self.store, request)

        camera['position'] = [0, -3, 1]
        write_json(path, program)
        with self.assertRaisesRegex(ValueError, 'front: position'):
            review.review_first_build(self.store, request)

    def test_threejs_can_review_without_sam_but_must_replay_coverage(self):
        manifest = self.build / 'manifest.json'
        write_json(manifest, {**json.loads(manifest.read_text()), 'renderer': 'threejs'})
        write_json(self.build / 'render_source.json', {'scene_id': self.program['scene_id']})
        request = {k: v for k, v in self.request.items() if not k.endswith('_sam_task_id')}
        request['defects'] = []
        environment = {'passed': True}
        with (patch.object(review, '_sam_result') as segment,
              patch('capabilities.scene_authoring.task_scene_coverage.boundary_issues', return_value=[]),
              patch('capabilities.scene_authoring.task_scene_render.replay_coverage',
                    return_value=environment) as replay):
            result = review.review_first_build(self.store, request)
        segment.assert_not_called()
        replay.assert_called_once()
        self.assertEqual(result['environment_coverage'], environment)
        self.assertEqual(result['approved_refinements'], [])

    def test_threejs_snapshot_accepts_current_and_archived_dependency_versions(self):
        from capabilities.threejs.capture import freeze_project

        publisher = self.build / 'scene.js'
        publisher.write_text('export const scene = {};')
        metadata = publisher.stat()
        stamp = [metadata.st_size, str(metadata.st_mtime_ns), str(metadata.st_ino),
                 str(metadata.st_ctime_ns)]
        receipt = self.build / 'threejs_source.json'
        for length in (2, 4):
            with self.subTest(length=length):
                write_json(receipt, {'project': '.', 'entry': publisher.name,
                                     'inputs': {publisher.name: stamp[:length]}})
                destination = self.store.root / f'frozen-{length}'
                result = freeze_project(self.store.root, self.build, destination,
                                        {'objects': []}, {'objects': []})
                self.assertEqual((destination / publisher.name).read_bytes(), publisher.read_bytes())
                self.assertEqual(result['source_identity']['inputs'][publisher.name], list(map(int, stamp)))

        write_json(receipt, {'project': '.', 'entry': publisher.name,
                             'inputs': {publisher.name: stamp[:3]}})
        with self.assertRaisesRegex(ValueError, 'dependency version: scene.js'):
            freeze_project(self.store.root, self.build, self.store.root / 'invalid',
                           {'objects': []}, {'objects': []})

    def test_approved_only_same_mask_and_camera(self):
        result = review.review_first_build(self.store, self.request)
        approved = result['approved_refinements'][0]
        request = {'first_build_review_id': result['review_id'], 'design_task_id': self.design_id,
                   'source_image': result['source_image'], 'objects': [approved]}
        review.bind_reviewed_generation(self.store, request)
        for row in ({**approved, 'object_id': 'shelf'}, {**approved, 'source_mask': '/other/mask.png'}):
            with self.assertRaisesRegex(ValueError, 'approved first-build defect'):
                review.bind_reviewed_generation(self.store, {**request, 'objects': [row]})
        asset = {'object_id': 'cup', 'asset_id': 'asset_0123456789abcdef'}
        review.record_reviewed_asset(self.store, request, asset, 'test-job')
        revised = copy.deepcopy(self.program)
        revised['objects'][0].update(kind='mesh', asset_id=asset['asset_id'])
        review.validate_review_program(self.store.root, self.design, result['review_id'], revised)
        revised['cameras'][0]['target'] = [1, 0, 1]
        with self.assertRaisesRegex(ValueError, 'camera'):
            review.validate_review_program(self.store.root, self.design, result['review_id'], revised)

    def test_rejects_declared_defect_without_visual_difference(self):
        (self.build / 'rgb.png').write_bytes((self.design / 'layout_reference.png').read_bytes())
        with self.assertRaisesRegex(ValueError, 'discrepancy'):
            review.review_first_build(self.store, self.request)

    def test_authored_texture_must_reach_formal_scene(self):
        manifest_path = self.build / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        mesh = self.build / 'shelf.glb'
        mesh.write_bytes(b'asset fixture')
        manifest['mesh_imports'] = [{'object_id': 'shelf', 'request': {'source_mesh': str(mesh)}}]
        write_json(manifest_path, manifest)
        result = review.review_first_build(self.store, {**self.request, 'defects': []})
        with self.assertRaisesRegex(ValueError, 'shelf: expected a registered mesh'):
            review.validate_review_program(self.store.root, self.design, result['review_id'], self.program)

    def test_published_import_uses_private_registration_after_access_check(self):
        result = review.review_first_build(self.store, {**self.request, 'defects': []})
        receipt_path = self.design / 'first_build_reviews' / (result['review_id'] + '.json')
        receipt = json.loads(receipt_path.read_text())
        receipt['first_build_imports']['shelf'] = '/frozen/shelf.glb'
        write_json(receipt_path, receipt)
        aid = 'asset_0123456789abcdef'
        public, private = self.build / 'published.json', self.build / 'registration.json'
        write_json(public, {'asset_id': aid})
        write_json(private, {'asset_id': aid, 'source': ['mesh_import'],
                             'provenance': {'input': {'path': '/frozen/shelf.glb'}}})
        submitted = copy.deepcopy(self.program)
        submitted['objects'][1].update(kind='mesh', asset_id=aid)
        submitted['provenance']['revision'] = 'bound'
        with patch('capabilities.asset_generation.asset_access.registered_asset_record',
                   return_value=json.loads(private.read_text())) as resolve:
            review.validate_review_program(self.store.root, self.design, result['review_id'], submitted)
            self.assertIsNotNone(resolve.call_args_list[0].kwargs['access'])
        with patch('capabilities.asset_generation.asset_access.registered_asset_record',
                   side_effect=PermissionError('private')) as denied:
            with self.assertRaises(PermissionError):
                review.validate_review_program(self.store.root, self.design, result['review_id'], submitted)
            self.assertEqual(denied.call_count, 1)

    def test_missing_sam_mask_uses_visible_native_owner_for_shape_and_color(self):
        owner = np.zeros((16, 16), dtype=bool)
        owner[3:13, 3:13] = True
        mask = self.build / 'reference_mask.png'
        Image.fromarray(np.uint8(owner) * 255).save(mask)
        ref_rgb = np.zeros((16, 16, 3), dtype=np.uint8)
        ref_rgb[owner] = [100, 60, 40]
        render_rgb = ref_rgb.copy()
        render_rgb[owner] = [120, 60, 40]
        stats = review._comparison(self.store.root, (mask, None), (ref_rgb, render_rgb),
                                   owner, prefer_native_owner=True)
        self.assertEqual(stats['render_mask_basis'], 'authored_first_build_pixel_ids')
        self.assertEqual(stats['silhouette_iou'], 1)
        self.assertEqual(stats['median_rgb_distance'], 20)

    def test_first_build_reports_environment_and_asset_defects_together(self):
        from capabilities.scene_authoring.task_scene_coverage import COVERAGE_SCHEMA

        manifest_path = self.build / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['coverage'] = {'schema': COVERAGE_SCHEMA, 'passed': True}
        write_json(manifest_path, manifest)
        leak = {'code': 'camera_outside_enclosure', 'view_id': 'front'}
        with patch('capabilities.scene_authoring.task_scene_coverage.boundary_issues',
                   return_value=[leak]):
            result = review.review_first_build(self.store, self.request)
        self.assertEqual(result['status'], 'environment_needs_repair')
        self.assertEqual(result['environment_coverage']['issues'], [leak])
        self.assertIn('cup', {entry['object_id'] for entry in result['asset_issues']})
        self.assertEqual(result['approved_refinements'], [])

    def test_legacy_layout_cannot_skip_coverage_for_an_authored_room(self):
        program_path = self.build / 'scene_program.json'
        program = json.loads(program_path.read_text())
        program['rooms'] = [{'id': 'study'}]
        write_json(program_path, program)
        with self.assertRaisesRegex(ValueError, 'require_environment_coverage'):
            review.review_first_build(self.store, self.request)

    def test_camera_focal_length_must_match_render(self):
        write_json(self.build / 'camera.json', {'camera': {**self.camera, 'focal_length_mm': 70}})
        with self.assertRaisesRegex(ValueError, 'camera disagrees'):
            review.review_first_build(self.store, self.request)

    def test_clipped_first_build_cannot_claim_no_defects(self):
        Image.new('RGB', (16, 16), 'white').save(self.build / 'rgb.png')
        with self.assertRaisesRegex(ValueError, 'overexposed'):
            review.review_first_build(self.store, {**self.request, 'defects': []})

    def test_rejects_stale_sam_input(self):
        receipt = self.store.directory(self.render_id, 0) / 'generation_stage.json'
        record = json.loads(receipt.read_text())
        record['parameters']['source_image'] = str(self.design / 'layout_reference.png')
        write_json(receipt, record)
        with self.assertRaisesRegex(ValueError, 'changed'):
            review.review_first_build(self.store, self.request)

    def test_cross_conversation_denied(self):
        with patch.object(review, 'require_run', side_effect=PermissionError('other conversation')):
            with self.assertRaisesRegex(PermissionError, 'other conversation'):
                review.review_first_build(self.store, self.request)
