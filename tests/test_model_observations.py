"""Verify that actual evaluation requests carry only the declared public evidence."""
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from PIL import Image
import numpy as np

from capabilities.evaluation.benchmark.reports import model_eval, package
from storage.artifacts import jsonl, read


class ModelObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.requests = []
        received = self.requests

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"4"}}]}')

            def log_message(self, *_):
                pass

        http = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.model = {'url': f'http://127.0.0.1:{http.server_port}', 'model': 'fixture', 'retries': 0}

    def _image(self, name, color):
        Image.new('RGB', (16, 16), color).save(self.root / name)

    def _eval(self, row):
        path = self.root / 'questions.jsonl'
        jsonl(path, [row])
        return model_eval({'public_items': str(path)}, self.root / 'result', {'models': {'fixture': self.model}})

    def test_explicit_marked_images_are_sent_in_order_and_packaged(self):
        for name, color in [('original.png', 'gray'), ('first.png', 'red'), ('second.png', 'blue')]:
            self._image(name, color)
        rows = [{'id': 'q', 'question': 'Use the two marked images.', 'answer': 4,
                 'media': ['original.png'], 'assets': ['first.png', 'second.png'],
                 'question_presentation': {'image_display': {
                     'evaluation': [{'source': 'assets', 'index': 1, 'label': 'View A'},
                                    {'source': 'assets', 'index': 0, 'label': 'View B'}],
                     'related': [{'source': 'media', 'index': 0, 'label': 'Original'}]}}}]
        path = self.root / 'items.jsonl'
        jsonl(path, rows)
        bundled = package({'items': str(path)}, self.root / 'package', {})
        result = model_eval({'public_items': str(Path(bundled['public']) / 'items.jsonl')},
                            self.root / 'result', {'models': {'fixture': self.model}})
        self.assertEqual(result['status'], 'completed')
        content = self.requests[0]['messages'][0]['content']
        data = [b64decode(part['image_url']['url'].split(',')[1]) for part in content if part['type'] == 'image_url']
        self.assertEqual(data, [(self.root / name).read_bytes() for name in ['second.png', 'first.png']])
        self.assertNotIn('answer', json.loads(content[0]['text'].splitlines()[0]))
        receipt = read(self.root / 'result/model_0/response_000000.json')
        self.assertEqual([entry['label'] for entry in receipt['observation_inputs']], ['View A', 'View B'])

    def test_sensor_values_are_sent_and_missing_capability_is_explicit(self):
        self._image('view.png', 'green')
        np.save(self.root / 'samples.npy', np.array([[0.0, 3.25], [0.1, 3.5]]))
        (self.root / 'sensor.json').write_text(json.dumps({'schema': 'public-sensor-observations/v1',
            'sensor': 'measurements', 'columns': ['timestamp_s', 'range_m'], 'pages': ['samples.npy']}))
        row = {'id': 'q', 'question': 'Compare the recorded measurements.',
               'media': ['view.png'], 'assets': ['sensor.json', 'samples.npy'],
               'question_presentation': {'observation_inputs': [
                   {'source': 'media', 'index': 0, 'representation': 'image', 'label': 'RGB'},
                   {'source': 'assets', 'index': 0, 'representation': 'sensor_table', 'label': 'Range'},
               ]}}
        self.assertEqual(self._eval(row)['status'], 'incomplete')
        self.assertEqual(self.requests, [])
        self.model['observation_adapters'] = {'sensor_table': ['measurements']}
        self.assertEqual(self._eval(row)['status'], 'completed')
        table = json.loads(self.requests[0]['messages'][0]['content'][-1]['text'])
        self.assertEqual(table['data_pages'][0]['rows'], [[0.0, 3.25], [0.1, 3.5]])
        row['assets'].pop()
        self.assertEqual(self._eval(row)['status'], 'incomplete')
        self.assertEqual(len(self.requests), 1)
