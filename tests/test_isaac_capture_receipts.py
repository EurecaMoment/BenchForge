"""Scoped native export round trips and receipt-only observation of retained cameras."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from capabilities.isaac_sim import capture_receipts as receipts
from capabilities.isaac_sim.tool_api import execute
from database.access import AccessScope
from service_access.access_scope import TrustedAccess, access_context
from storage.files import write_json


class CaptureReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.workspace = root / 'workspace'
        self.directory = self.workspace / 'operations/new'
        self.directory.mkdir(parents=True)
        self.store = Mock(root=root / 'service')
        self.source = {'task_id': 'sf_test.scene0', 'revision': 0}
        self.capture = self.store.root / 'sf_test.scene0/revision_0'
        self.attempt = self.capture / 'isaac_sim/attempt_0'
        self.client = Mock(endpoint='native:50051')
        self.owner = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(self.workspace))
        self.enterContext(access_context(self.owner))
        self.enterContext(patch.object(receipts, '_source', side_effect=self.source_identity))
        self.enterContext(patch('capabilities.isaac_sim.tool_api.A100Client', return_value=self.client))
        self.resources = self.enterContext(patch('capabilities.isaac_sim.tool_api.NativeResources')).return_value
        self.resources.access = self.owner
        self.package = self.capture / 'capture/scene.usdz'
        self.package.parent.mkdir(parents=True)
        with ZipFile(self.package, 'w') as archive:
            archive.writestr('scene.usda', '#usda 1.0\ndef Xform "Scene" {}\n')
            archive.writestr('0/OmniPBR.mdl', 'mdl 1.0;')
            archive.writestr('1/MI_Props.mdl', 'mdl 1.0;')
        self.path = self.workspace / 'evidence_c70ec2d7_scene.usdz'
        shutil.copyfile(self.package, self.path)
        self.digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        files = [{'artifact_id': 'package', 'name': 'scene.usdz', 'size_bytes': self.package.stat().st_size,
                  'sha256': self.digest}]
        export = self.attempt / 'jobs/export'
        write_json(export / 'artifacts/files.json', {'job_id': 'export', 'files': files})
        write_json(export / 'request.json', {'endpoint': self.client.endpoint, 'request_id': 'request',
            'payload': {'extension': {'operation': 'scene.export', 'arguments': {
                'session_id': 'world', 'format': 'usdz'}}}})
        write_json(export / 'receipt.json', {'job_id': 'export', 'state': 'SUCCEEDED', 'request_id': 'request',
            'operation': 'extension.scene.export', 'result': {'session_id': 'world', 'package': 'artifact://package'}})

    def source_identity(self, store, task_id, revision, endpoint):
        if task_id != self.source['task_id'] or revision != self.source['revision']:
            raise PermissionError('Task belongs to another conversation')
        return self.attempt, {}, {'endpoint': endpoint, 'session_id': 'world', 'capture_token': 'token',
            'physics_tick': 180, 'owner': ['host', 'session', 'workspace', 'owner', 1, 1],
            'source_task_id': task_id, 'source_revision': revision}

    def upload(self, **options):
        request = {'action': 'upload', 'source_path': str(self.path), **options}
        with (patch('capabilities.isaac_sim.upload_access.copy_input',
                    side_effect=lambda root, src, dest, *, limit: shutil.copyfile(src, dest)),
              patch.object(receipts, '_recent_scenes', return_value=[self.source]),
              patch.object(receipts, 'accepted_scenes', return_value={'scenes': [{'capture_token': 'token'}]})):
            return execute(request, self.directory, {}, capture_store=lambda: self.store)

    def test_open_scene_uses_the_accepted_export_and_reuses_its_native_import(self):
        asset = {'asset_id': 'granted', 'relative_path': 'scene.usdz'}
        job = Mock(job_id='import-job')
        self.client.upload.return_value = asset
        from capabilities.isaac_sim.grpc import native_pb2
        self.client.call.return_value = native_pb2.Capabilities()

        @contextmanager
        def private_outputs(destination, config, *, kind):
            folder = self.store.root / 'requests' / destination.name
            folder.mkdir(parents=True, exist_ok=True)
            yield folder

        with (patch.object(receipts, 'accepted_scenes', return_value={'scenes': [{'capture_token': 'token'}]}),
              patch('capabilities.isaac_sim.tool_api.persistent_outputs', side_effect=private_outputs),
              patch('capabilities.isaac_sim.tool_api.NativeJobs') as owners,
              patch('capabilities.isaac_sim.tool_api.DurableTasks') as tasks,
              patch('capabilities.isaac_sim.tool_api.document', return_value={'job_id': 'import-job'}),
              patch('capabilities.scene_library.trajectory_lineage.remember_upload')):
            tasks.return_value.submit.return_value = job
            context = {'session_id': 'session', 'call_id': 'call'}
            args = {'action': 'invoke', 'feature_id': 'benchforge.open_scene', 'request': self.source,
                    '_dsh_context': context}
            for _ in range(2):
                result = execute(args, self.directory, {}, capture_store=lambda: self.store)
                self.assertEqual(result['action'], 'open_scene')
                self.assertEqual(result['job']['job_id'], 'import-job')
            self.client.upload.assert_called_once_with(self.package, relative_path='scene.usdz', sha256=self.digest)
            passed = tasks.return_value.submit.call_args.args[1]
            self.assertEqual(passed, {'extension': {'operation': 'asset.import', 'arguments': {
                'source': asset, 'path': '/World/Scene',
            }}})
            owners.return_value.remember.assert_called_with(self.client.endpoint, job, 'session')
            with self.assertRaisesRegex(PermissionError, 'another conversation'):
                execute({**args, 'request': {'task_id': 'sf_other.scene0', 'revision': 0}},
                        self.directory, {}, capture_store=lambda: self.store)

    @unittest.skipUnless(importlib.util.find_spec('pxr'), 'USD parser is not installed')
    def test_accepted_copy_uploads_verbatim_with_existing_manifest_digest(self):
        def send(path, *, asset_id, relative_path, sha256):
            self.assertFalse(path.is_relative_to(self.workspace))
            self.assertEqual(path.read_bytes(), self.package.read_bytes())
            self.assertEqual(sha256, self.digest)
            self.assertEqual(asset_id, '')
            return {'asset_id': 'granted', 'relative_path': relative_path}
        self.client.upload.side_effect = send
        self.assertEqual(self.upload(request={})['asset']['asset_id'], 'granted')
        self.resources.remember.assert_called_once_with('asset', 'granted', origin='upload')

    @unittest.skipUnless(importlib.util.find_spec('pxr'), 'USD parser is not installed')
    def test_mdl_requires_matching_bytes_and_owner_even_with_an_evidence_filename(self):
        with self.assertRaisesRegex(PermissionError, 'another conversation'):
            self.upload(request={'task_id': 'sf_other.scene0', 'revision': 0})
        with self.path.open('r+b') as stream:
            stream.seek(-2, 2)
            stream.write(b'\x00\x01')  # Same length, different archive footer.
        with self.assertRaisesRegex(ValueError, 'unchanged capture/scene.usdz'):
            self.upload()
        self.client.upload.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec('pxr'), 'USD parser is not installed')
    def test_explicit_accepted_source_supports_renamed_copy_and_rejects_unapproved_scene(self):
        renamed = self.workspace / 'meeting-room.usdz'
        self.path.rename(renamed)
        self.path = renamed
        self.client.upload.return_value = {'asset_id': 'granted', 'relative_path': renamed.name}
        self.assertEqual(self.upload(request=self.source)['asset']['relative_path'], renamed.name)
        with patch.object(receipts, 'accepted_scenes', side_effect=ValueError('No service acceptance')):
            with self.assertRaisesRegex(ValueError, 'No service acceptance'):
                receipts.certified_package_digest(renamed, self.source, lambda: self.store, self.client.endpoint)

    def saved_status(self):
        _, _, source = self.source_identity(self.store, 'sf_test.scene0', 0, self.client.endpoint)
        group = self.attempt / 'retained_views/batch-one'
        write_json(group / 'members.json', {'identity': {**source, 'batch_id': 'one',
                                                         'capture_endpoint': 'capture:50052'}})
        write_json(group / 'jobs/capture/request.json', {'endpoint': 'capture:50052', 'request_id': 'r',
            'payload': {'extension': {'operation': 'scene.capture', 'arguments': {'session_id': 'world'}}}})
        write_json(group / 'jobs/capture/receipt.json', {'job_id': 'retained', 'state': 'SUCCEEDED',
            'request_id': 'r', 'revision': '14', 'operation': 'extension.scene.capture',
            'result': {'physics_tick': 180, 'session_id': 'world'}})
        return dict(action='capture_views', source_task_id='sf_test.scene0', source_revision=0,
                    batch_id='one', job_id='retained')

    def test_retained_status_reads_private_receipt_without_grant_or_rpc(self):
        result = self.saved_status()
        operation = 'cde0463e878b4867'
        published = self.workspace / 'operations' / operation / 'result.json'
        published.parent.mkdir()
        published.write_text(json.dumps(result), encoding='utf-8')
        owners = self.enterContext(patch('capabilities.isaac_sim.tool_api.NativeJobs')).return_value
        owners.require.side_effect = PermissionError('unregistered')
        connection = Mock()
        connection.execute.return_value.scalars.return_value.all.return_value = [operation]

        @contextmanager
        def readonly(engine, scope, *, enforce_role):
            self.assertEqual(scope, self.owner.scope)
            yield connection

        with (patch.object(receipts, 'read_transaction', readonly),
              patch('capabilities.isaac_sim.tool_api.write_json'),
              patch.object(receipts, 'open_read', side_effect=lambda root, path: (root / path).open('rb'))):
            observed = execute({'action': 'status', 'job_id': 'retained', 'operation_id': operation},
                               self.directory, {}, capture_store=lambda: self.store)
            self.assertEqual(observed['job']['state'], 'SUCCEEDED')
            self.assertEqual(observed['capture_operation_id'], operation)
            published.write_text(json.dumps({**result, 'job_id': 'foreign'}), encoding='utf-8')
            with self.assertRaisesRegex(PermissionError, 'unregistered'):
                execute({'action': 'status', 'job_id': 'foreign'}, self.directory, {}, capture_store=lambda: self.store)
            for action in ('wait', 'download', 'cancel'):
                with self.subTest(action=action), self.assertRaisesRegex(PermissionError, 'unregistered'):
                    execute({'action': action, 'job_id': 'retained'}, self.directory, {})
        owners.remember.assert_not_called()
        self.client.get.assert_not_called()
        self.client.cancel.assert_not_called()
        self.resources.observe.assert_not_called()
