"""Exercise SAM3 gateway failover and durable prompt reuse without GPU jobs."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from PIL import Image
from pycocotools import mask as coco_mask

import sys
import pytest

if sys.platform != "linux":
    pytest.skip("Tianshu deployment requires Linux system calls", allow_module_level=True)

from server.deploy import model_pool
from server.deploy.sam_failover import SEGMENT_REVISION, SEGMENT_STREAM
from capabilities.asset_generation.model_client import ModelClient
from service_access.provider_errors import ResourceWait


@contextmanager
def listening(server_type, handler):
    with server_type(('127.0.0.1', 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class Sam3FailoverTest(TestCase):
    def setUp(self):
        self.received = []
        self.finish = Event()

    def worker_handler(self, *, stall=False):
        test = self

        class WorkerHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                test.received.append(body)
                self.send_response(200)
                self.send_header('Content-Type', SEGMENT_STREAM)
                self.end_headers()
                for index, prompt in enumerate(body['prompts']):
                    if stall and index == 1:
                        self.server.worker.sam_stalled = True
                        test.finish.wait(10)
                        return
                    detections = []
                    if prompt.get('boxes_xyxy'):
                        rle = coco_mask.encode(np.ones((4, 4), dtype=np.uint8, order='F'))
                        detections.append({'mask_rle': {**rle, 'counts': rle['counts'].decode()},
                                           'box_xyxy': [0, 0, 4, 4], 'score': .9})
                    row = {'prompt_index': index, 'detections': detections}
                    self.wfile.write(json.dumps(row).encode() + b'\n')

        return WorkerHandler

    @contextmanager
    def gateway(self, *, backup_ready):
        with listening(ThreadingHTTPServer, self.worker_handler(stall=True)) as stalled, \
                listening(ThreadingHTTPServer, self.worker_handler()) as backup:
            first = model_pool.Worker('242', 15, stalled.server_port, 'sam', 'worker', ready=True,
                                      sam_segment_revision=SEGMENT_REVISION)
            second = model_pool.Worker('243', 10, backup.server_port, 'sam', 'worker', ready=backup_ready,
                                       sam_segment_revision=SEGMENT_REVISION)
            stalled.worker = first
            pool = model_pool.Pool({'sam': [first, second]}, ':memory:', None, None, max_wait=.1)
            self.addCleanup(pool.db.close)
            pool.snapshots = {pool.host_names[w.host]: [SimpleNamespace(cards={w.gpu: (0, 0)})]
                              for w in (first, second)}
            with patch.object(model_pool, 'SAM_STALL_SECONDS', 3), \
                    listening(model_pool.PoolServer, model_pool.Handler) as gateway:
                gateway.family, gateway.pool, gateway.key = 'sam', pool, 'gateway'
                client = ModelClient('FastSAM3', {
                    'url': f'http://127.0.0.1:{gateway.server_port}/v1', 'model': 'sam3', 'timeout_seconds': 5,
                })
                client.headers['Authorization'] = 'Bearer gateway'
                try:
                    yield client, second, pool
                finally:
                    self.finish.set()

    def request(self, directory):
        image = directory / 'source.png'
        Image.new('RGB', (4, 4), 'red').save(image)
        return {'image': str(image), 'output_dir': str(directory / 'masks'),
                'confidence': .3, 'prompts': ['empty'],
                'instances': [{'id': 42, 'label': 'chair', 'box': [0, 0, 4, 4]}]}

    def assert_tail_only(self):
        self.assertEqual([[item['prompt'] for item in row['prompts']] for row in self.received],
                         [['empty', 'chair'], ['chair']])
        self.assertEqual(self.received[0]['image_base64'], self.received[1]['image_base64'])
        self.assertEqual(self.received[0]['prompts'][1], self.received[1]['prompts'][0])

    def test_same_call_fails_over_and_keeps_empty_completed_result(self):
        with TemporaryDirectory() as folder, self.gateway(backup_ready=True) as (client, _, pool):
            directory = Path(folder)
            request = self.request(directory)
            checkpoint = directory / 'checkpoint'
            result = client.sam3(request, None, checkpoint=checkpoint)
            self.assert_tail_only()
            self.assertEqual([segment['id'] for segment in result['segments']], [42])
            self.assertTrue((directory / 'masks' / 'mask_0000.png').is_file())
            self.assertEqual(pool.status('sam')[0]['pool_segment_revision'], SEGMENT_REVISION)
            self.assertFalse(pool.status('sam')[0]['accepting_placement'])
            self.assertEqual(client.sam3(request, None, checkpoint=checkpoint), result)
            self.assert_tail_only()

    def test_partial_result_survives_retry_and_rejects_changed_source(self):
        with TemporaryDirectory() as folder, self.gateway(backup_ready=False) as (client, backup, pool):
            directory = Path(folder)
            request = self.request(directory)
            checkpoint = directory / 'checkpoint'
            with self.assertRaises(ResourceWait):
                client.sam3(request, None, checkpoint=checkpoint)
            self.assertTrue((checkpoint / 'prompt_0000.json').is_file())
            self.assertFalse((checkpoint / 'prompt_0001.json').exists())
            with pool.ready:
                backup.ready = True
                pool.ready.notify_all()
            client.sam3(request, None, checkpoint=checkpoint)
            self.assert_tail_only()
            Image.new('RGB', (4, 4), 'blue').save(request['image'])
            with self.assertRaisesRegex(ValueError, 'different image'):
                client.sam3(request, None, checkpoint=checkpoint)
            self.assert_tail_only()


    def test_truncated_json_line_resumes_only_uncommitted_prompt(self):
        test = self

        class TruncatedHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                test.received.append(body)
                self.send_response(200)
                self.send_header('Content-Type', SEGMENT_STREAM)
                self.end_headers()
                self.wfile.write(b'{"prompt_index":0,"detections":[]}\n')
                if len(test.received) == 1:
                    self.wfile.write(b'{"prompt_index":1,')
                self.close_connection = True

        with TemporaryDirectory() as folder, listening(ThreadingHTTPServer, TruncatedHandler) as server:
            directory = Path(folder)
            request = self.request(directory)
            client = ModelClient('FastSAM3', {
                'url': f'http://127.0.0.1:{server.server_port}/v1', 'model': 'sam3',
            })
            checkpoint = directory / 'checkpoint'
            with self.assertRaises(ResourceWait):
                client.sam3(request, None, checkpoint=checkpoint)
            self.assertTrue((checkpoint / 'prompt_0000.json').is_file())
            self.assertEqual(client.sam3(request, None, checkpoint=checkpoint), {'segments': []})
            self.assert_tail_only()
