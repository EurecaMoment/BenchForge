"""One conversation namespace across scene, mesh and task-code inputs."""

from contextlib import chdir
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from capabilities.asset_generation.generation import GenerationTools
from capabilities.scene_authoring.program_submission import read_program_document
from database.access import AccessScope
from server.access_requests import authorize_request
from service_access.access_scope import TrustedAccess, access_context


class WorkspaceInputContractTests(unittest.TestCase):
    # Establish distinct sessions, private resource directories, and trusted identities for unified semantic testing of input paths.
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = self.root / 'session-a'
        self.workspace.mkdir()
        self.artifacts = self.root / 'private'
        self.artifacts.mkdir()
        self.access = TrustedAccess(AccessScope('host', 'session-a', 'workspace-a', 'owner', 1, 1),
                                    str(self.workspace))
        self.store = Mock(root=self.artifacts)

        # Restore write permissions to resource snapshots to facilitate test directory cleanup.
        def writable_cleanup():
            for file in self.artifacts.rglob('*'):
                if file.is_file():
                    file.chmod(0o600)
        self.addCleanup(writable_cleanup)

    @unittest.skipUnless(os.name == 'posix', 'Confined input reads require Linux descriptors')
    def test_denied_mesh_reports_only_the_submitted_field_and_preserves_403(self):
        from pipelines.scene_production.preflight import inspect_capture_submission
        from server.http_api import request_error_payload, request_error_status

        program = {'objects': [{'asset_id': 'asset_1111111111111111'},
                               {'parts/~': [{'asset_id': 'asset_2222222222222222'}]}]}
        scene = self.workspace / 'scene.json'
        scene.write_text(json.dumps(program))
        replies = []
        with access_context(self.access), patch(
                'capabilities.asset_generation.asset_access.registered_asset_path') as resolve:
            for reason in ('Asset is unavailable', 'private version at /hidden/storage'):
                resolve.side_effect = [None, PermissionError(reason)]
                with self.assertRaises(PermissionError) as denied:
                    inspect_capture_submission(self.artifacts, str(scene))
                self.assertEqual(request_error_status('POST', denied.exception), 403)
                replies.append(request_error_payload(denied.exception, 403))
            self.assertEqual(replies[0], replies[1])
            self.assertIn('/objects/1/parts~1~0/0/asset_id', replies[0]['detail'])
            self.assertIn('generated_assets', replies[0]['detail'])
            self.assertNotIn('hidden', replies[0]['detail'])
            self.assertFalse((self.artifacts / 'scene_preflights').exists())
            program['objects'][1]['parts/~'][0]['asset_id'] = 'asset_3333333333333333'
            scene.write_text(json.dumps(program))
            resolve.side_effect = [None, None]
            self.assertEqual(read_program_document(self.artifacts, str(scene))['program'], program)
            resolve.assert_called_with(self.artifacts, 'asset_3333333333333333', access=self.access)

    def test_shared_evidence_requires_receipt_and_lists_only_bound_views(self):
        from capabilities.capture.operator_evidence import evidence
        from server.http_api import _request_correction, request_error_status

        task = 'sf_selected.scene0'
        self.store.snapshot.return_value = {'tasks': [
            {'id': task, 'state': 'SUCCEEDED', 'unit': {'revision': 1}}]}
        folder = self.artifacts / task / 'revision_0' / 'capture'
        folder.mkdir(parents=True)
        for name in ('view_2.json', 'view_2.png', 'view_5.json', 'view_5.png'):
            (folder / name).write_text('{}')
        approved = [str(folder / name) for name in ('view_2.json', 'view_2.png', 'view_5.png')]
        with (
            access_context(self.access),
            patch('server.access_requests.require_run', side_effect=PermissionError('producer')),
            patch('capabilities.scene_library.acceptance.accepted_scene_source',
                  return_value=({'artifacts': approved}, None, None)) as accepted,
        ):
            with self.assertRaises(PermissionError) as omitted:
                authorize_request(self.store, '/evidence', {'task_id': task})
            accepted.assert_not_called()
            self.assertEqual(request_error_status('POST', omitted.exception), 403)
            self.assertIn('revision', _request_correction('/evidence', 403, str(omitted.exception)))
            request = {'task_id': task, 'revision': 0}
            bound = authorize_request(self.store, '/evidence', request)
            accepted.assert_called_once_with(self.store, task, 0)
            listing = evidence(self.store, **request, approved_artifacts=bound['_approved_scene_artifacts'])
            self.assertEqual(listing['view_indices'], [2])
            self.assertEqual(listing['object_lookup'], {**request, 'file': 'capture/view_2.json',
                                                        'json_pointer': '/objects'})
            with self.assertRaises(PermissionError) as denied:
                evidence(self.store, **request, file='capture/view_5.json', approved_artifacts=approved)
            self.assertIn('revisions[].files[].file', _request_correction('/evidence', 403, str(denied.exception)))

    def test_rejection_guidance_preserves_project_validation_and_acceptance_scope(self):
        from server.annotation_projection import project_scene_annotations
        from server.http_api import _request_correction, request_error_status

        with access_context(self.access), patch('server.annotation_projection.accepted_scene_source') as accepted:
            for fields in ({}, {'object_ids': []}, {'object_ids': ['*']}):
                with self.assertRaises(ValueError) as error:
                    project_scene_annotations(self.store, dict(action='project', task_id='sf_a.scene0',
                                                               revision=0, views=[0], **fields))
                self.assertEqual(request_error_status('POST', error.exception), 400)
                self.assertIn('json_pointer="/objects"', _request_correction('/task-code', 400, str(error.exception)))
            accepted.assert_not_called()
        self.assertIn('unavailable', _request_correction('/production/acceptance', 403, 'unowned operator task'))

    def test_projection_uses_accepted_revision_access_instead_of_run_ownership(self):
        from server.annotation_projection import project_scene_annotations

        request = {'action': 'project', 'task_id': 'sf_reused.scene0',
                   'revision': 1, 'views': [0], 'object_ids': ['chair']}
        with (
            access_context(self.access),
            patch('server.access_requests.require_run', side_effect=PermissionError('producer run')),
            patch('server.annotation_projection.accepted_scene_source',
                  side_effect=PermissionError('scene revision')) as accepted,
        ):
            self.assertEqual(authorize_request(self.store, '/task-code', request), request)
            with self.assertRaisesRegex(PermissionError, 'scene revision'):
                project_scene_annotations(self.store, request)
            accepted.assert_called_once_with(self.store, 'sf_reused.scene0', 1, read_grants=None)
            with self.assertRaisesRegex(PermissionError, 'producer run'):
                authorize_request(self.store, '/task-code', {**request, 'action': 'submit'})

    # Verify that relative scenarios and OBJ sources resolve against the session root, independent of the backend's current directory.
    @unittest.skipUnless(os.name == 'posix', 'Confined input reads require Linux descriptors')
    def test_relative_scene_and_obj_inputs_ignore_backend_cwd(self):
        task = self.workspace / 'tasks/prepare/work'
        task.mkdir(parents=True)
        scene = task / 'scene.json'
        scene.write_text(json.dumps({'objects': []}))
        mesh = task / 'mesh.obj'
        mesh.write_text('mtllib material.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n')
        (task / 'material.mtl').write_text('newmtl surface\nmap_Kd texture.png\n')
        (task / 'texture.png').write_bytes(b'texture')
        decoy = self.root / 'backend/tasks/prepare/work'
        decoy.mkdir(parents=True)
        (decoy / 'scene.json').write_text('{"wrong_source":true}')
        (decoy / 'mesh.obj').write_text('wrong_source')

        with chdir(self.root / 'backend'), access_context(self.access):
            request = {'scene_program_path': 'tasks/prepare/work/scene.json'}
            self.assertEqual(authorize_request(self.store, '/scene-preflight', request), request)
            submission = read_program_document(self.artifacts, request['scene_program_path'])
            self.assertEqual(submission['program'], {'objects': []})
            self.assertEqual(submission['source_path'], str(scene))
            tools = GenerationTools(self.artifacts)
            imported = tools.source_path('tasks/prepare/work/mesh.obj')
            self.assertEqual(imported.read_bytes(), mesh.read_bytes())
            self.assertEqual((imported.parent / 'texture.png').read_bytes(), b'texture')
            self.assertEqual(tools.source_path(imported), imported)

    # Verify missing session-relative inputs do not fall back to the backend directory to find files with the same name.
    def test_missing_relative_input_never_retries_backend_directory(self):
        (self.root / 'scene.json').write_text('{"wrong_source":true}')
        (self.root / 'mesh.obj').write_text('v 0 0 0')
        with chdir(self.root), access_context(self.access):
            tools = GenerationTools(self.artifacts)
            for consumer, file in ((tools.source_path, 'mesh.obj'),
                                   (lambda value: read_program_document(self.artifacts, value), 'scene.json')):
                with self.subTest(file=file), self.assertRaises(FileNotFoundError):
                    consumer(file)

    # Verify sources and production scenario paths from other sessions are rejected.
    def test_cross_session_source_and_production_scene_paths_are_denied(self):
        with access_context(self.access):
            tools = GenerationTools(self.artifacts, engine=Mock())
            for name in ('session-b', 'source', 'private/task-a'):
                folder = self.root / name
                folder.mkdir(parents=True)
                scene = folder / 'scene.json'
                scene.write_text('{"objects":[]}')
                mesh = folder / 'mesh.obj'
                mesh.write_text('v 0 0 0')
                with self.subTest(name=name):
                    with self.assertRaises(PermissionError):
                        read_program_document(self.artifacts, str(scene))
                    with patch('server.access_requests.require_run') as check_run:
                        with self.assertRaises(PermissionError):
                            authorize_request(self.store, '/scene-preflight', {'scene_program_path': str(scene)})
                        check_run.assert_not_called()
                    foreign = TrustedAccess(AccessScope('host', 'session-b', 'workspace-b', 'owner', 1, 1),
                                            str(folder))
                    with patch('service_access.task_access.task_access', return_value=foreign):
                        with self.assertRaises(PermissionError):
                            tools.source_path(str(mesh))

    # Verify that rejected linked inputs in the workspace do not fall back to owned service resource authorization.
    @unittest.skipUnless(os.name == 'posix', 'Symbolic link regression requires Linux')
    def test_linked_workspace_input_does_not_fall_through_to_owned_artifact(self):
        source = self.artifacts / 'task-a/mesh.obj'
        source.parent.mkdir()
        source.write_text('v 0 0 0')
        (self.workspace / 'mesh.obj').symlink_to(source)
        with access_context(self.access):
            tools = GenerationTools(self.artifacts)
            with patch('service_access.task_access.task_access') as task_access:
                for path in ('mesh.obj', str(self.workspace / 'mesh.obj')):
                    with self.subTest(path=path), self.assertRaises(PermissionError):
                        tools.source_path(path)
                task_access.assert_not_called()
