"""Upload backpressure, safe partial receipts, and bounded retry after an ambiguous write."""
import hashlib
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

import grpc
from capabilities.isaac_sim.asset_bundle import upload_asset_bundle
from capabilities.isaac_sim.grpc.transport import upload_slot


class RpcFailure(grpc.RpcError):
    def __init__(self, status):
        self.status = status

    def code(self):
        return self.status


class UploadFlowTests(unittest.TestCase):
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
