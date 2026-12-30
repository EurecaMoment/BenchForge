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
        from storage.artifacts import rows as read_rows

        failure, = read_rows(self.root / 'result/model_0/failures.jsonl')
        self.assertEqual(failure['kind'], 'input_unsupported')
        self.model['observation_adapters'] = {'sensor_table': ['measurements']}
        self.assertEqual(self._eval(row)['status'], 'completed')
        table = json.loads(self.requests[0]['messages'][0]['content'][-1]['text'])
        self.assertEqual(table['data_pages'][0]['rows'], [[0.0, 3.25], [0.1, 3.5]])
        row['assets'].pop()
        self.assertEqual(self._eval(row)['status'], 'incomplete')
        self.assertEqual(len(self.requests), 1)


    def test_visibility_reference_must_not_mark_an_evaluated_frame(self):
        from PIL import ImageDraw
        from capabilities.dataset_authoring.question_writing import require_independent_visibility_reference

        observation = self.root / 'view.png'
        reference = self.root / 'target_reference.png'
        base = Image.new('RGB', (200, 200), 'white')
        base.save(observation)
        base.save(reference)
        with self.assertRaisesRegex(ValueError, 'identical to evaluated image 1'):
            require_independent_visibility_reference([observation], [reference])
        annotated = base.copy()
        ImageDraw.Draw(annotated).rectangle((20, 20, 35, 35), outline='red', width=2)
        annotated.save(reference)
        with self.assertRaisesRegex(ValueError, 'annotation region'):
            require_independent_visibility_reference([observation], [reference])
        Image.new('RGB', (200, 200), 'gray').save(reference)
        require_independent_visibility_reference([observation], [reference])

    def test_visibility_question_cannot_disclose_mask_pixel_counts(self):
        from capabilities.dataset_authoring.question_writing import require_no_visibility_answer_hint
        safe = {'stem':'Which image shows the target?', 'context':['Visible means pixels greater than zero.'], 'conditions':[]}
        require_no_visibility_answer_hint(safe)
        with self.assertRaisesRegex(ValueError, 'discloses the answer'):
            require_no_visibility_answer_hint({**safe, 'conditions':['The instance mask pixel counts for the two images are 294k and 0, respectively.']})

    def test_public_detection_vocabulary_matches_the_frozen_class_codes(self):
        from capabilities.dataset_authoring.observation_inputs import (
            DETECTION_VOCABULARY, require_public_detection_vocabulary,
        )
        parameters = {'class_dictionary': {'obj-1': {'class': 'chair', 'entity_id': 'obj-1'},
                                          'obj-2': {'class': 'chair', 'entity_id': 'obj-2'},
                                          'obj-3': {'class': 'table', 'entity_id': 'obj-3'}}}
        valid = {'schema': DETECTION_VOCABULARY, 'allowed_classes': ['chair', 'table']}
        require_public_detection_vocabulary(parameters, [({}, None, valid, [])])
        for document in ({}, {**valid, 'objects': ['obj-1']}, {**valid, 'allowed_classes': ['chair']}):
            with self.assertRaisesRegex(ValueError, 'public detection vocabulary'):
                require_public_detection_vocabulary(parameters, [({}, None, document, [])])

    def test_public_detection_vocabulary_exposes_only_exact_frozen_semantic_labels(self):
        from capabilities.dataset_authoring.observation_inputs import (
            DETECTION_VOCABULARY, require_public_detection_vocabulary,
        )
        parameters = {'class_dictionary': {
            'entity-1': {'class': 'counter', 'display_label': 'Business counter', 'entity_id': 'entity-1'},
            'entity-2': {'class': 'scale', 'display_label': 'Weighing table', 'entity_id': 'entity-2'},
        }}
        valid = {'schema': DETECTION_VOCABULARY,
                 'allowed_classes': ['counter', 'scale'],
                 'class_labels': {'counter': 'Business counter', 'scale': 'Weighing table'}}
        require_public_detection_vocabulary(parameters, [({}, None, valid, [])])
        invalid = (
            {**valid, 'class_labels': {'counter': 'entity-1', 'scale': 'Weighing table'}},
            {**valid, 'entity_ids': ['entity-1', 'entity-2']},
            {**valid, 'positions': {'counter': 'left'}},
            {**valid, 'class_labels': {'counter': 'Business counter', 'scale': 'Postal box'}},
        )
        for document in invalid:
            with self.assertRaisesRegex(ValueError, 'public detection vocabulary'):
                require_public_detection_vocabulary(parameters, [({}, None, document, [])])

    def test_named_public_attachments_must_be_in_evaluation_bundle(self):
        from capabilities.dataset_authoring.observation_inputs import (
            required_named_attachment_files, require_claimed_named_attachments,
        )

        claims = [
            ('The same-camera instance mask bench_d__bench_d.png has been provided as an attached file.', 'bench_d__bench_d.png'),
            ('Calculate based on the world coordinates exposed in the attached file centers_item96.json.', 'centers_item96.json'),
            ('Use the public attachment centers_item145.json.', 'centers_item145.json'),
        ]
        ref = {'representation': 'image', 'label': 'Public Attachment'}
        for text, filename in claims:
            with self.subTest(filename=filename):
                spec = {'stem': 'Read public observations', 'context': [text], 'conditions': []}
                self.assertEqual(required_named_attachment_files(spec), {filename})
                with self.assertRaisesRegex(ValueError, 'Explicitly named public attachments'):
                    require_claimed_named_attachments(spec, [])
                require_claimed_named_attachments(spec, [(ref, Path(filename), None, [])])
                require_claimed_named_attachments(spec, [(ref, Path('manifest.json'), {}, [Path(filename)])])
        unrelated = {'stem': 'Example of file notes.json, unrelated to this problem', 'context': [], 'conditions': []}
        self.assertEqual(required_named_attachment_files(unrelated), set())
        require_claimed_named_attachments(unrelated, [])

    def test_published_media_name_must_match_explicit_attachment_claim(self):
        from capabilities.dataset_authoring.production import validate_visible_input_claims

        row = {'media': ['media/item/observation_0.png'],
               'question_presentation': {'stem': 'Use the attached file original.png.',
                                         'context': [], 'conditions': []}}
        with self.assertRaisesRegex(ValueError, 'original.png'):
            validate_visible_input_claims(row, lambda _: Path('original.png'), published_media=True)
        row['question_presentation']['stem'] = 'Use the attached file observation_0.png.'
        validate_visible_input_claims(row, lambda _: Path('original.png'), published_media=True)

    def test_raw_rgbd_sensor_needs_a_registered_movable_carrier_and_bound_rgb(self):
        from copy import deepcopy
        from capabilities.dataset_authoring.production import validate_observation_sensor_assets
        from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT

        requirements = {'channels': ['rgb', 'depth_m', 'valid'], 'sensor_mount_contract': MOUNT_CONTRACT}
        spec = {'observation_inputs': [{'source': 'media', 'index': 0, 'label': 'RGB', 'representation': 'image'}]}
        with self.assertRaisesRegex(ValueError, 'verified embodied camera mount'):
            validate_observation_sensor_assets(spec, 1, [], None, requirements=requirements)
        mount = {'kind': 'rigid_camera_carrier', 'carrier_motion': 'dynamic',
                 'T_body_camera_usd': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, .3], [0, 0, 0, 1]]}
        carrier = '/World/Carrier'
        episode = {'id': 'episode', 'sensor_mount': mount, 'sensor_carrier_path': carrier,
                   'frames': [{'job_id': 'capture', 'view_id': 'view_0', 'physics_tick': 10,
                               'frame': {'sensor_mount': {**mount, 'carrier_path': carrier}}}]}
        source = {'retained_frames': [{'batch_id': 'episode', 'job_id': 'capture', 'view_id': 'view_0'}]}
        validate_observation_sensor_assets(spec, 1, [], None, requirements=requirements,
                                           sensor_episode=episode, source=source)
        wrong = deepcopy(episode)
        wrong['frames'][0]['frame']['sensor_mount']['carrier_path'] = '/World/Other'
        with self.assertRaisesRegex(ValueError, 'same registered movable camera carrier'):
            validate_observation_sensor_assets(spec, 1, [], None, requirements=requirements,
                                               sensor_episode=wrong, source=source)

    def test_embodied_raw_camera_template_requires_a_native_mount_even_without_sensor_table(self):
        from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
        from capabilities.dataset_authoring.trajectory_evidence import item_episode_options, validate_native_episode
        from capabilities.task_catalog.catalog_source import catalog_definitions
        from capabilities.task_catalog.execution_support import episode_requirements

        template = next(row for row in catalog_definitions() if row['id'] == 'C02-T01')
        template = {**template, 'observation_requirements': {
            'channels': ['rgb', 'depth_m'], 'sensor_mount_contract': MOUNT_CONTRACT}}
        self.assertTrue(episode_requirements(template, {})['registered_trajectory'])
        options = item_episode_options(template)
        record = {'template_id': 'C02-T01', 'provenance': {'native_episode_id': 'episode'}}
        episode = {'id': 'episode', 'action': 'record_trajectory', 'samples': 3, 'succeeded': True}
        receipt = {'native_episodes': [episode]}
        with self.assertRaisesRegex(ValueError, 'rigid mounting transform'):
            validate_native_episode(record, receipt, **options)

    def test_public_usd_depth_convention_rejects_the_known_inconsistent_projection_note(self):
        from capabilities.dataset_authoring.observation_inputs import require_consistent_public_calibration

        ref = {'representation': 'public_json', 'label': 'calibration'}
        card = {'K': [[1, 0, 0], [0, 1, 0], [0, 0, 1]], 'image_size': [10, 10],
                'convention': 'USD camera -Z forward +Y up', 'depth_kind': 'optical_axis_z_m',
                'note': 'Zc=dot(p-pos,T[2]); depth=Zc (optical axis z, meters)'}
        with self.assertRaisesRegex(ValueError, 'signed negative Z'):
            require_consistent_public_calibration([(ref, Path('calibration.json'), card, [])])
        corrected = {**card, 'note': 'Z_usd=dot(p-pos,T[2]); positive optical axis depth d=-Z_usd (meters)'}
        require_consistent_public_calibration([(ref, Path('calibration.json'), corrected, [])])

    def test_rgbd_claim_checks_same_declared_bundle_as_review_and_model(self):
        from capabilities.dataset_authoring.observation_inputs import public_file, require_claimed_rgbd
        from capabilities.dataset_authoring.production import observation_bundles
        from capabilities.dataset_authoring.question_writing import validate_spec
        from capabilities.evaluation.benchmark.delivery_quality import review_item

        for folder in ('media', 'assets'):
            (self.root / folder).mkdir()
        for name, color in [('media/preview.png', 'gray'), ('assets/marked.png', 'red'),
                            ('assets/depth_mm.png', 'blue'), ('assets/valid.png', 'white'),
                            ('assets/unselected.png', 'black')]:
            self._image(name, color)
        calibration = self.root / 'assets/calibration.json'
        calibration.write_text(json.dumps({'schema': 'public-camera-sensor/v1',
            'depth': {'asset': 'depth_mm.png', 'valid_mask': 'valid.png'}}))
        assets = ['assets/' + name for name in
                  ('marked.png', 'calibration.json', 'depth_mm.png', 'valid.png', 'unselected.png')]
        row = {'id': 'q', 'item_id': 'q', 'question': 'Use the attached depth image and calibration.',
               'media': ['media/preview.png'], 'assets': assets}
        marked = {'source': 'assets', 'index': 0, 'label': 'Marked'}
        spec = {'stem': row['question'], 'response': 'Give the distance in metres.',
                'conditions': ['Use T_world_camera_usd.'], 'context': [], 'options': [],
                'parameter_bindings': {}, 'media_labels': ['Preview'],
                'image_display': {'evaluation': [marked]}}
        read_bytes = lambda path, **_: path.read_bytes()
        def check(presentation):
            row['question_presentation'] = presentation
            bundles = observation_bundles(row, lambda value: public_file(self.root, value), read_bytes)
            require_claimed_rgbd(presentation, bundles)

        presentation = validate_spec(spec, {}, 1, assets)
        self.assertEqual(presentation['image_display']['related'], [])
        self.assertEqual(presentation['conditions'], ['Use camera-to-world transformation matrix.'])
        with self.assertRaisesRegex(ValueError, 'missing from evaluation'):
            check(presentation)
        self.assertEqual(len(review_item(self.root, row, None)['attachments']), 1)
        unworded = {**presentation, 'stem': 'Use both images to determine the distance.'}
        with self.assertRaisesRegex(ValueError, 'missing from evaluation'):
            require_claimed_rgbd(unworded, [], ['Two-camera calibration card', '16-bit millimeter depth map'])

        spec['observation_inputs'] = [
            {**marked, 'representation': 'image'},
            {'source': 'assets', 'index': 1, 'label': 'Calibration', 'representation': 'public_json'},
        ]
        check(validate_spec(spec, {}, 1, assets))
        reviewed = review_item(self.root, row, None)['attachments']
        self.assertEqual([Path(ref['file']).name for ref in reviewed],
                         ['marked.png', 'calibration.json', 'depth_mm.png', 'valid.png'])
        self.assertEqual(self._eval(row)['status'], 'completed')
        parts = self.requests[0]['messages'][0]['content']
        images = [b64decode(part['image_url']['url'].split(',')[1])
                  for part in parts if part['type'] == 'image_url']
        self.assertEqual(images, [(self.root / path).read_bytes() for path in (assets[0], *assets[2:4])])

        calibration.write_text(json.dumps({'ground_truth': 4}))
        with self.assertRaisesRegex(ValueError, 'private answer'):
            review_item(self.root, row, None)
        self.assertEqual(self._eval(row)['status'], 'incomplete')
        self.assertEqual(len(self.requests), 1)
