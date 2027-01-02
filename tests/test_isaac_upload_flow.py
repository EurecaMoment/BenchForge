"""Upload backpressure, safe partial receipts, and bounded retry after an ambiguous write."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import grpc
from capabilities.isaac_sim.asset_bundle import upload_asset_bundle
from capabilities.isaac_sim.compiled_upload import publish_compiled_usd
from capabilities.isaac_sim.grpc.transport import upload_slot
from service_access.request_context import RunCancelled


class RpcFailure(grpc.RpcError):
    def __init__(self, status):
        self.status = status

    def code(self):
        return self.status


class UploadFlowTests(unittest.TestCase):
    def test_certified_export_over_transport_cap_streams_original_members(self):
        from zipfile import ZipFile
        from capabilities.isaac_sim.accepted_scene_upload import upload_scene_package

        with tempfile.TemporaryDirectory() as staging:
            package = Path(staging) / 'scene.usdz'
            members = {'root.usda': b'#usda 1.0', 'materials/texture.png': b'native texture'}
            with ZipFile(package, 'w') as archive:
                for name, payload in members.items():
                    archive.writestr(name, payload)
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            client, resources = Mock(), Mock()
            calls = []

            def upload(path, *, asset_id, relative_path):
                self.assertEqual(path.read_bytes(), members[relative_path])
                calls.append((asset_id, relative_path))
                return {'asset_id': 'native-asset', 'relative_path': relative_path}

            client.upload.side_effect = upload
            capabilities = {'capabilities': [{'name': 'asset_upload', 'details': {'max_upload_bytes': 64}}]}
            with patch('capabilities.isaac_sim.accepted_scene_upload.document', return_value=capabilities), \
                    patch('capabilities.isaac_sim.accepted_scene_upload.remember_upload'):
                result = upload_scene_package(client, resources, package, digest)
                self.assertEqual(result['relative_path'], 'root.usda')
                self.assertEqual(calls, [('', 'root.usda'), ('native-asset', 'materials/texture.png')])
                with self.assertRaisesRegex(ValueError, 'changed since download'):
                    upload_scene_package(client, resources, package, '0' * 64)

    def test_two_slots_bound_one_endpoint_and_other_endpoints_remain_available(self):
        key = f'upload-test-{time.monotonic_ns()}'
        with upload_slot(key, time.monotonic() + 2, None), upload_slot(key, time.monotonic() + 2, None):
            with self.assertRaises(TimeoutError):
                with upload_slot(key, time.monotonic() + .01, None):
                    self.fail('acquired a third slot')
            with upload_slot(key + '-other', time.monotonic() + 1, None):
                pass
        with upload_slot(key, time.monotonic() + 1, None):
            pass

    def test_resume_only_reuses_verified_files_from_the_same_private_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scene = root / 'scene.usdc'
            scene.write_bytes(b'scene')
            texture = root / 'texture.png'
            texture.write_bytes(b'texture')
            deps = [{'relative_path': texture.name, 'path': texture}]
            client = Mock(endpoint='owned', job_timeout=5)
            names, ids = [], []
            fail = True

            def upload(path, *, asset_id, relative_path, sha256, **options):
                names.append(relative_path)
                ids.append(asset_id)
                if fail and relative_path == texture.name:
                    raise RpcFailure(grpc.StatusCode.UNAVAILABLE)
                data = path.read_bytes()
                self.assertEqual(sha256, hashlib.sha256(data).hexdigest())
                return dict(asset_id=asset_id, relative_path=relative_path, sha256=sha256, size_bytes=len(data))

            client.upload.side_effect = upload
            with self.assertRaises(RpcFailure):
                upload_asset_bundle(client, scene, root, deps)
            self.assertFalse((root / 'asset.json').exists())
            fail = False
            result = upload_asset_bundle(client, scene, root, deps)
            self.assertEqual(names, [scene.name, texture.name, texture.name, texture.name])
            self.assertEqual(set(ids), {result['asset_id']})
            self.assertFalse((root / 'asset-upload-progress.json').exists())

    def test_lost_receipt_never_trusts_an_existing_unverified_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'scene.usdc'
            source.write_bytes(b'private')
            client = Mock(endpoint='owned', job_timeout=5)
            ids = []

            def upload(path, *, asset_id, relative_path, sha256, **options):
                ids.append(asset_id)
                if len(ids) == 1:
                    raise RpcFailure(grpc.StatusCode.DEADLINE_EXCEEDED)
                if len(ids) == 2:
                    raise RpcFailure(grpc.StatusCode.ALREADY_EXISTS)
                return dict(asset_id=asset_id, relative_path=relative_path, sha256=sha256, size_bytes=path.stat().st_size)

            client.upload.side_effect = upload
            receipt = upload_asset_bundle(client, source, root)
            self.assertEqual(ids[0], ids[1])
            self.assertNotEqual(receipt['asset_id'], ids[0])
            self.assertEqual(receipt['asset_id'], ids[2])

    def test_shared_usd_resumes_committed_prefix_and_publishes_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'scene-layered.usda'
            data = b'#usda 1.0\ndef Xform "World" {}\n'
            source.write_bytes(data)
            assets = root / 'assets'
            assets.mkdir()
            asset_id = 'benchforge-' + '1' * 32
            destination = assets / asset_id / source.name
            expected = {'relative_path': source.name, 'size_bytes': len(data),
                        'sha256': hashlib.sha256(data).hexdigest()}
            staging = assets / '.benchforge-usd-upload' / asset_id / source.name
            progress = staging / 'progress.json'
            stop = Mock()
            stop.is_set.side_effect = progress.is_file
            with patch('capabilities.isaac_sim.compiled_upload._BLOCK_BYTES', 8):
                with self.assertRaises(RunCancelled):
                    publish_compiled_usd(assets, source, asset_id, expected,
                                         deadline=time.monotonic() + 5, stop=stop)
                self.assertFalse(destination.exists())
                self.assertEqual(json.loads(progress.read_bytes())['confirmed_bytes'], 8)
                with (staging / 'data.usda').open('ab') as stream:
                    stream.write(b'unconfirmed tail')
                published = publish_compiled_usd(assets, source, asset_id, expected,
                                                 deadline=time.monotonic() + 5)
                replayed = publish_compiled_usd(assets, source, asset_id, expected,
                                                deadline=time.monotonic() + 5)
                with self.assertRaisesRegex(ValueError, 'differs from the frozen file'):
                    publish_compiled_usd(assets, source, asset_id, {**expected, 'sha256': '0' * 64},
                                         deadline=time.monotonic() + 5)
            self.assertEqual(published, {**expected, 'asset_id': asset_id})
            self.assertEqual(replayed, published)
            self.assertEqual(destination.read_bytes(), data)
            self.assertFalse(staging.exists())

    def test_concurrent_publishers_share_checkpoint_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'scene.usda'
            data = b'#usda 1.0\ndef Xform "World" {}\n'
            source.write_bytes(data)
            assets = root / 'assets'
            assets.mkdir()
            asset_id = 'benchforge-' + '3' * 32
            expected = {'relative_path': source.name, 'size_bytes': len(data),
                        'sha256': hashlib.sha256(data).hexdigest()}
            checkpoint = threading.Event()
            resume = threading.Event()
            from storage.files import write_json

            def pause_writer(path, state):
                write_json(path, state)
                checkpoint.set()
                self.assertTrue(resume.wait(5))

            def publish(timeout):
                return publish_compiled_usd(assets, source, asset_id, expected,
                                            deadline=time.monotonic() + timeout)

            with patch('capabilities.isaac_sim.compiled_upload.write_json', pause_writer):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    writer = pool.submit(publish, 10)
                    try:
                        self.assertTrue(checkpoint.wait(5))
                        with self.assertRaises(TimeoutError):
                            publish(.15)
                        replay = pool.submit(publish, 10)
                    finally:
                        resume.set()
                    self.assertEqual(writer.result(), replay.result())
            self.assertEqual((assets / asset_id / source.name).read_bytes(), data)
            self.assertFalse((assets / '.benchforge-usd-upload' / asset_id).exists())

    def test_shared_usd_checks_dependency_confinement_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'scene-layered.usda'
            data = b'#usda 1.0\n(subLayers = [@../outside.usda@])\n'
            source.write_bytes(data)
            assets = root / 'assets'
            assets.mkdir()
            asset_id = 'benchforge-' + '2' * 32
            expected = {'relative_path': source.name, 'size_bytes': len(data),
                        'sha256': hashlib.sha256(data).hexdigest()}
            with self.assertRaises(PermissionError):
                publish_compiled_usd(assets, source, asset_id, expected, deadline=time.monotonic() + 5)
            self.assertFalse((assets / asset_id / source.name).exists())
