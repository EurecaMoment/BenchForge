import json
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from capabilities.asset_generation.model_client import ModelClient
from service_access.provider_errors import CapacityRejected


class TrellisTimeoutTests(unittest.TestCase):
    # Use an independent receipt directory to repeatedly execute the same object reconstruction request.
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        image = self.work / 'reference.png'
        Image.new('RGB', (8, 8)).save(image)
        self.request = {'output_dir': self.work, 'objects': [
            {'object_id': 'cup', 'image': image, 'mask': image, 'seed': 1}]}
        self.client = ModelClient('FastTrellis2', {
            'url': 'http://localhost/v1', 'model': 'trellis', 'timeout_seconds': 1800})
        self.stop = Event()

    def test_full_queue_reuses_input_until_provider_accepts(self):
        self.client._json = Mock(side_effect=[CapacityRejected('full'), {'id': 'one-job'}])
        self.client._collect_mesh = Mock(return_value={})
        with patch('capabilities.asset_generation.model_client.time.sleep'):
            result = self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(result['assets'][0]['provider_job_id'], 'one-job')
        self.assertEqual(self.client._json.call_count, 2)
        self.client._collect_mesh.assert_called_once()

    def test_process_loss_after_post_does_not_allow_second_submission(self):
        self.client._json = Mock(side_effect=SystemExit)
        with self.assertRaises(SystemExit):
            self.client.trellis(self.request, self.work, self.stop)
        with self.assertRaisesRegex(RuntimeError, 'Acceptance is unknown'):
            self.client.trellis(self.request, self.work, self.stop)
        self.client._json.assert_called_once()

    def test_surface_repair_uses_the_original_image_and_is_recorded(self):
        self.request['objects'][0]['remesh'] = True
        self.client._json = Mock(return_value={'id': 'repair'})
        self.client._collect_mesh = Mock(return_value={})
        result = self.client.trellis(self.request, self.work, self.stop)
        payload = self.client._json.call_args.args[2]
        self.assertIs(payload['remesh'], True)
        self.assertTrue(payload['image'].startswith('data:image/png;'))
        self.assertTrue(payload['mask'].startswith('data:image/png;'))
        self.assertEqual(result['assets'][0]['provider_job_id'], 'repair')
        self.assertIs(result['assets'][0]['remesh'], True)

    # Submissions use the deployed timeout; re-entry upon unknown acceptance does not trigger resubmission.
    def test_submission_timeout_keeps_unknown_receipt(self):
        with patch('service_access.provider_transport.urlopen', side_effect=TimeoutError) as send:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, 'Acceptance is unknown'):
                    self.client.trellis(self.request, self.work, self.stop)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs['timeout'], 1800)
        receipt = json.loads((self.work / 'cup.job.json').read_text())
        self.assertEqual(receipt['state'], 'submission_unknown')

    # When holding an old receipt, continue retrieving results using the original ID after a temporary query timeout.
    @patch('capabilities.asset_generation.model_client.time.sleep')
    def test_poll_timeout_resumes_existing_job(self, sleep):
        receipt = self.work / 'cup.job.json'
        receipt.write_text('{"id": "original"}')
        self.client._json = Mock(side_effect=[
            TimeoutError(), {'status': 'completed', 'data': [{'file_id': 'mesh'}]}])
        self.client._download = Mock()
        self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual([c.args for c in self.client._json.call_args_list],
                         [('objects/generations/original',)] * 2)
        self.assertEqual(json.loads(receipt.read_text()), {'id': 'original', 'state': 'completed',
                                                             'artifact': {'file_id': 'mesh'}})

    @patch('capabilities.asset_generation.model_client.time.sleep')
    def test_status_gateway_failure_reads_same_job_and_retains_provider_error(self, sleep):
        from capabilities.asset_generation.model_client import ProviderJobFailed
        from pipelines.scene_production.service_failures import stage_failure
        receipt = self.work / 'cup.job.json'
        receipt.write_text('{"id":"original"}')
        lost = HTTPError('http://localhost', 502, 'Bad Gateway', {}, BytesIO(b'{}'))
        job = {'status': 'failed', 'error': {'code': 'service_restarted'}}
        with patch('service_access.provider_transport.urlopen',
                   side_effect=[lost, BytesIO(json.dumps(job).encode())]) as send:
            with self.assertRaises(ProviderJobFailed) as caught:
                self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual([req.args[0].method for req in send.call_args_list], ['GET', 'GET'])
        self.assertEqual([req.args[0].full_url.split('/')[-1] for req in send.call_args_list],
                         ['original', 'original'])
        self.assertEqual(stage_failure(caught.exception, 'generation')['provider_job'],
                         json.loads(receipt.read_text()))
        self.assertEqual(caught.exception.receipt['error']['code'], 'service_restarted')

    def test_deterministic_failure_waits_for_changed_input_or_implementation(self):
        from capabilities.asset_generation.model_client import ProviderJobFailed
        item = self.request['objects'][0]
        saved = {'id': 'original', 'state': 'failed', 'input': self.client._trellis_input_identity(item),
                 'error': {'code': 'empty_sparse_coordinates', 'deterministic': True, 'inference_revision': 'v1'}}
        (self.work / 'cup.job.json').write_text(json.dumps(saved))
        self.client._json = Mock(return_value={'inference_revision': 'v1'})
        with self.assertRaises(ProviderJobFailed):
            self.client.trellis(self.request, self.work, self.stop)
        self.client._json.assert_called_once_with('models/trellis')
        self.client._json = Mock(side_effect=[{'inference_revision': 'v2'}, {'id': 'new-job'}])
        self.client._collect_mesh = Mock(return_value={})
        self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(self.client._json.call_args.args[:2], ('objects/generations', 'POST'))

    def test_permanent_failure_without_revision_requires_changed_input(self):
        from capabilities.asset_generation.model_client import ProviderJobFailed

        item = self.request['objects'][0]
        self.client._json = Mock(return_value={'id': 'new-job'})
        self.client._collect_mesh = Mock(return_value={})
        for error in ({'deterministic': True}, {'code': 'invalid_image_size'}):
            saved = {'id': 'original', 'state': 'failed', 'input': self.client._trellis_input_identity(item),
                     'error': error}
            (self.work / 'cup.job.json').write_text(json.dumps(saved))
            with self.assertRaises(ProviderJobFailed):
                self.client.trellis(self.request, self.work, self.stop)
            self.client._json.assert_not_called()
        item['seed'] += 1
        self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(self.client._json.call_args.args[:2], ('objects/generations', 'POST'))

    def test_transient_failure_can_retry_same_input(self):
        item = self.request['objects'][0]
        saved = {'id': 'original', 'state': 'failed', 'input': self.client._trellis_input_identity(item),
                 'error': {'code': 'service_restarted'}}
        (self.work / 'cup.job.json').write_text(json.dumps(saved))
        self.client._json = Mock(return_value={'id': 'new-job'})
        self.client._collect_mesh = Mock(return_value={})
        self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(self.client._json.call_args.args[:2], ('objects/generations', 'POST'))

    def test_truncated_mesh_download_keeps_previous_file(self):
        target = self.work / 'cup.glb'
        target.write_bytes(b'original')
        response = BytesIO(b'short')
        response.headers = {'Content-Length': '12'}
        with patch.object(self.client, '_open', return_value=response):
            with self.assertRaisesRegex(ConnectionError, '5 of 12'):
                self.client._download('files/mesh/content', target)
        self.assertEqual(target.read_bytes(), b'original')

    def test_lost_submission_reply_cannot_submit_again(self):
        error = HTTPError('http://localhost', 502, 'Bad Gateway', {}, BytesIO(b'{}'))
        with patch('service_access.provider_transport.urlopen', side_effect=error) as send:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, 'Acceptance is unknown'):
                    self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(send.call_count, 1)

    def test_unchanged_stage_releases_observer_without_resubmitting(self):
        receipt = self.work / 'cup.job.json'
        receipt.write_text('{"id":"original"}')
        self.client._json = Mock(return_value={'status': 'in_progress', 'stage': 'postprocess'})
        with (patch('capabilities.asset_generation.model_client.time.sleep'),
              patch('capabilities.asset_generation.model_client.time.monotonic', side_effect=[0, 0, 0, 1799, 1800])):
            with self.assertRaisesRegex(TimeoutError, 'job original: no stage progress'):
                self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual([call.args for call in self.client._json.call_args_list],
                         [('objects/generations/original',)] * 2)
        self.assertEqual(json.loads(receipt.read_text()), {'id': 'original'})

    # Consecutive query timeouts are constrained by budget; original receipts remain recoverable.
    @patch('capabilities.asset_generation.model_client.time.sleep')
    @patch('capabilities.asset_generation.model_client.time.monotonic', side_effect=[0, 0, 1800, 1800])
    def test_poll_budget_exhaustion_keeps_job_id(self, clock, sleep):
        receipt = self.work / 'cup.job.json'
        receipt.write_text('{"id": "original"}')
        self.client._json = Mock(side_effect=TimeoutError)
        with self.assertRaisesRegex(TimeoutError, 'job original'):
            self.client.trellis(self.request, self.work, self.stop)
        self.assertEqual(self.client._json.call_count, 1)
        self.assertEqual(json.loads(receipt.read_text()), {'id': 'original'})
