"""Exercise durable camera cohort assembly, fresh capture, authorization, and lossless view routing."""
from concurrent.futures import as_completed, ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from io import BytesIO
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

import numpy as np
from PIL import Image

from capabilities.isaac_sim.grpc import native_pb2 as native
from capabilities.isaac_sim.grpc import simulation_pb2 as wire
from capabilities.isaac_sim.grpc.transport import A100Client, RemoteJobFailed
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL
from capabilities.isaac_sim.retained_views import IncompleteViewBatch, RetainedViewFailure, RetainedViewService
from database.access import AccessScope
from service_access.access_scope import TrustedAccess, access_context, current_access
from storage.files import write_json


class NativeCapture:
    endpoint = '127.0.0.1:25052'
    timeout = 5

    def __init__(self):
        self.payloads = []
        self.files = {}
        self.acked = []
        self.jobs = {}

    def submit(self, payload, request_id, *, feature=False):
        self.payloads.append(payload)
        extension = payload['extension']
        assert extension['operation'] == 'scene.capture'
        args = extension['arguments']
        frames = []
        job = native.Job(job_id='capture-' + str(len(self.payloads)), request_id=request_id,
                         operation='extension.scene.capture', state=native.SUCCEEDED)
        for view in args['camera_views']:
            output = {}
            value = int(view['position'][0])
            size = args['size']
            rgb = BytesIO()
            Image.new('RGB', (size, size), (value, 1, 2)).save(rgb, 'PNG')
            npz = BytesIO()
            numbers = np.full((size, size), value, dtype=np.float32)
            np.savez(npz, depth_m=numbers, range_m=numbers, instance_id=numbers.astype(np.int32),
                     semantic_id=numbers.astype(np.int32), valid=numbers >= 0,
                     normal_world=np.zeros((size, size, 3), dtype=np.float32))
            for name, data in [('image', rgb.getvalue()), ('arrays', npz.getvalue()),
                               ('labels', b'{"instances":{},"classes":{}}')]:
                artifact = view['id'] + '-' + name
                self.files[artifact] = data
                job.artifacts.add(artifact_id=artifact, name=name, size_bytes=len(data))
                output[name] = 'artifact://' + artifact
            world = np.eye(4)
            world[:3, 3] = view['position']
            frames.append({'camera': '/World/' + view['id'], 'view_id': view['id'], 'image': output['image'],
                'annotations': {'arrays': output['arrays'], 'labels': output['labels']},
                'camera_world': world.tolist(), 'resolution': [size, size], 'spp': args['spp'],
                'fov_degrees': np.degrees(2 * np.arctan(view['horizontal_aperture_mm'] / (2 * view['focal_length_mm'])))})
        if args.get('render_mode') == 'hybrid':
            for frame in frames:
                frame.update(render_mode='hybrid', requested_spp=args['spp'], spp=1, path_bounces=0)
        job.artifacts.add(artifact_id='unrelated', name='other')
        job.result.update({'frames': frames, 'physics_tick': 180, 'session_id': args['session_id']})
        self.jobs[job.job_id] = job
        return job

    def get(self, job_id):
        return self.jobs[job_id]

    def wait(self, job, *, stop=None, on_status, timeout=None):
        on_status(job)
        return job

    def download(self, job, directory, *, stop=None):
        rows = []
        for item in job.artifacts:
            path = directory / item.artifact_id / item.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.files[item.artifact_id])
            rows.append({'artifact_id': item.artifact_id, 'source_path': str(path),
                         'sha256': hashlib.sha256(self.files[item.artifact_id]).hexdigest()})
        return rows

    def artifact_checksums(self, job, *, required):
        return {a.artifact_id: hashlib.sha256(self.files[a.artifact_id]).hexdigest() for a in job.artifacts}

    def ack(self, job_id, *, timeout):
        self.acked.append(job_id)

    def close(self):
        pass


class MemoryGraph:
    def __init__(self):
        self.requests, self.subscribers = [], {}

    def subscribe_capture(self, group_id, spec, *, scene_version_id=None, resume_cancelled=True):
        row = next((row for row in self.requests if row['spec'] == spec), None)
        if row is None:
            row = {'request_id': f"request-{len(self.requests)}", 'spec': spec,
                   'version': 1, 'state': 'pending', 'result': {}}
            self.requests.append(row)
        if group_id is not None:
            self.subscribers.setdefault(row['request_id'], set()).add(group_id)
        return row

    def capture_request(self, request_id):
        return next(dict(row) for row in self.requests if row['request_id'] == request_id)

    def record_capture(self, request_id, state, *, job_id=None, result=None,
                       expected_version=None, expected_batch_id=None):
        row = next(row for row in self.requests if row['request_id'] == request_id)
        row.update(state=state)
        if job_id is not None:
            row['job_id'] = job_id
        if result is not None:
            row['result'] = result
        return row


class RetainedViewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workspace = self.root / 'conversation'
        workspace.mkdir()
        self.owner = TrustedAccess(AccessScope('host', 'session', 'workspace', 'owner', 1, 1), str(workspace))
        self.store = SimpleNamespace(root=self.root, repo=SimpleNamespace(engine=object()))
        self.backend = NativeCapture()
        config = {'providers': {'IsaacSim4A100': {'grpc': {'host': '127.0.0.1', 'port': 25052}}}}
        self.service = RetainedViewService(self.store, config, client_factory=lambda _: self.backend)
        self.addCleanup(self.drain)
        self.graph = MemoryGraph()
        graph = patch('capabilities.isaac_sim.retained_requests.production_graph',
                      return_value=(self.graph, 'scene:sf_example.scene0:r0'))
        graph.start()
        self.addCleanup(graph.stop)
        scoped = patch('capabilities.isaac_sim.retained_views.task_access', side_effect=self.check_scope)
        scoped.start()
        self.addCleanup(scoped.stop)
        shared_source = patch('capabilities.scene_library.acceptance.accepted_scene_source',
                              side_effect=PermissionError('Scene version is not shared'))
        shared_source.start()
        self.addCleanup(shared_source.stop)
        self.directory = self.root / 'sf_example.scene0/revision_0'
        self.attempt = self.directory / 'isaac_sim/attempt_0'
        jobs = self.attempt / 'jobs'
        write_json(self.directory / 'capture/report.json', dict(token='capture-token', status='captured',
            protocol=PROTOCOL, mode='persistent_scene', native_receipts=str(jobs), session_id='retained-scene'))
        write_json(self.attempt / 'session.json', dict(capture_token='capture-token', session_id='retained-scene'))
        write_json(self.attempt / 'capture.json', dict(capture_token='capture-token', settings={'image_size': 8,
                                                                                               'samples_per_pixel': 4}))
        for key, op, values in [('settle', 'physics.step', dict(steps=180, physics_tick=180)),
                                 ('close', 'scene.close', dict(retained=True, closed=True))]:
            args = dict(session_id='retained-scene', **({'delete': False} if key == 'close' else {'steps': 180}))
            write_json(jobs / key / 'request.json', dict(endpoint=self.backend.endpoint, request_id=key,
                       payload={'extension': {'operation': op, 'arguments': args}}))
            write_json(jobs / key / 'receipt.json', dict(request_id=key, state='SUCCEEDED',
                operation='extension.' + op, result=dict(session_id='retained-scene', **values)))

    def check_scope(self, engine, task_id):
        if current_access() != self.owner or task_id != 'sf_example.scene0':
            raise PermissionError('Wrong owner')
        return self.owner

    def drain(self):
        delivery = self.service.delivery
        with delivery.condition:
            self.assertTrue(delivery.condition.wait_for(lambda: not delivery.active, timeout=10))

    def body(self, i, **extra):
        return dict(task_id='sf_example.scene0', revision=0, request_id=f'camera-{i:02d}',
            camera={'position': [i, 0, 1], 'target': [i, 0, 0]}, **extra)

    def capture(self, body):
        with access_context(self.owner):
            return self.service.capture(body)

    def test_configured_capture_route_keeps_the_authorized_published_source(self):
        config = {'providers': {'IsaacSim4A100': {'grpc': {'host': '127.0.0.1', 'port': 25052,
            'token_env': 'TEST_CREDENTIAL', 'retainedCaptureEndpoint': '127.0.0.1:25062',
            'retainedCaptureStrategy': 'sample_parallel'}}}}
        seen = []
        def routed_client(options):
            connection = options['providers']['IsaacSim4A100']['grpc']
            seen.append((connection['host'], connection['port'], connection['token_env']))
            self.backend.endpoint = '127.0.0.1:25062'
            return self.backend
        self.service = RetainedViewService(self.store, config, client_factory=routed_client)
        self.capture(self.body(0))
        self.drain()
        self.assertEqual(seen, [('127.0.0.1', 25062, 'TEST_CREDENTIAL')])
        self.assertEqual(self.backend.payloads[0]['extension']['arguments']['gpu_strategy'], 'sample_parallel')
        self.assertEqual(config['providers']['IsaacSim4A100']['grpc']['port'], 25052)
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            self.capture(self.body(1, gpu_strategy='view_parallel'))

    def test_sixteen_independent_callers_get_exactly_their_own_new_frame(self):
        bodies = [self.body(i, batch_id='fresh', expected_views=16) for i in range(16)]
        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = {pool.submit(self.capture, body): i for i, body in enumerate(bodies)}
            replies = [None] * len(bodies)
            for future in as_completed(futures):
                replies[futures[future]] = future.result()
        self.assertEqual(len(self.backend.payloads), 1)
        self.drain()
        self.assertEqual(self.backend.acked, ['capture-1'])
        for i, data in enumerate(replies):
            with zipfile.ZipFile(BytesIO(data)) as archive:
                frame = json.loads(archive.read('frame.json'))
                self.assertEqual(frame['request_id'], bodies[i]['request_id'])
                self.assertEqual(frame['job_id'], 'capture-1')
                self.assertEqual(frame['camera_world'][0][3], i)
                self.assertAlmostEqual(frame['K'][0][0], 8 * 24 / 36)
                view = frame['view_id']
                self.assertEqual(archive.read('rgb.png'), self.backend.files[view + '-image'])
                self.assertEqual(archive.read('annotations.npz'), self.backend.files[view + '-arrays'])
                with np.load(BytesIO(archive.read('annotations.npz')), allow_pickle=False) as gt:
                    self.assertEqual(gt['depth_m'][0, 0], i)
        self.capture(bodies[0])
        self.assertEqual(len(self.backend.payloads), 1)
        self.capture(self.body(0, batch_id='another-exposure', expected_views=1))
        self.assertEqual(len(self.backend.payloads), 2)

    def test_owner_revision_incomplete_group_and_raw_handle_rejected(self):
        with self.assertRaises(PermissionError):
            self.service.capture(self.body(0))
        wrong = TrustedAccess(AccessScope('host', 'other', 'other', 'other', 1, 1), str(self.root))
        with access_context(wrong), self.assertRaises(PermissionError):
            self.service.capture(self.body(0))
        with self.assertRaises(ValueError):
            self.capture(self.body(0, session_id='arbitrary'))
        self.service.assembly_timeout = .05
        with self.assertRaises(IncompleteViewBatch):
            self.capture(self.body(0, batch_id='missing', expected_views=2))
        with self.assertRaises(IncompleteViewBatch):
            self.capture(self.body(1, batch_id='missing', expected_views=2))
        (self.attempt / 'jobs/close/receipt.json').unlink()
        with self.assertRaises(FileNotFoundError):
            self.capture(self.body(1))
        self.assertFalse(self.backend.payloads)

    def test_s3_capture_candidates_preserve_order_and_validate_before_dispatch(self):
        cameras = [dict(self.body(i)['camera'], id=f'camera-{i}') for i in (2, 7)]
        spec = {'template_id': 'C27-T01', 'views_per_item': 2}
        request = {'task_id': 'sf_example.scene0', 'revision': 0, 'cameras': cameras}
        output = self.root / 'operation'
        output.mkdir()
        with access_context(self.owner):
            for invalid in ({**spec, 'views_per_item': 3}, {**spec, 'views_per_item': True},
                            {**spec, 'split': 'bad'}, {**spec, 'answer': 'a'}):
                with self.assertRaises(ValueError):
                    self.service.publish_views({**request, 's3_collection': invalid}, 'bad', output)
            self.assertFalse(self.backend.payloads)
            for template_id in ('C15-T03', 'C16-T01'):
                with self.assertRaisesRegex(ValueError, 'prepare_trajectory_batch'):
                    self.service.publish_views({**request, 's3_collection': {**spec, 'template_id': template_id}},
                                               'requires-episode', output)
            self.assertFalse(self.backend.payloads)
            result = self.service.publish_views({**request, 's3_collection': spec}, 'capture-pair', output)
            ledger = Path(result['s3_collection']['evidence'])
            row = json.loads(ledger.read_text())
            self.assertEqual(row['template_id'], 'C27-T01')
            self.assertNotIn('split', row)
            self.assertEqual([r['view_id'] for r in row['provenance']['retained_frames']],
                             [view['view_id'] for view in result['views']])
            self.assertEqual(self.service.publish_views({**request, 's3_collection': spec},
                                                        'capture-pair', output), result)
            self.assertEqual(len(self.backend.payloads), 1)

    def test_workspace_operation_publishes_the_list_once_and_retries_exact_archives(self):
        from server.operations import isaac_sim
        cameras = [dict(self.body(i)['camera'], id=name) for i, name in [(7, 'right'), (2, 'left')]]
        args = {'action': 'capture_views', 'request': {'task_id': 'sf_example.scene0', 'revision': 0,
                'cameras': cameras}, '_dsh_context': {'session_id': 'session', 'call_id': 'turn:123'}}
        output = self.root / 'private-operation'
        output.mkdir()
        config = {'artifacts': str(self.root)}
        with self.assertRaises(PermissionError):
            isaac_sim(args, output, config)
        with (access_context(self.owner),
              patch('pipelines.scene_production.service.create_store', return_value=self.store),
              patch('capabilities.isaac_sim.retained_views.RetainedViewService', return_value=self.service)):
            result = isaac_sim(args, output, config)
            self.assertEqual([row['id'] for row in result['views']], ['right', 'left'])
            for row, camera in zip(result['views'], cameras):
                with zipfile.ZipFile(row['zip_path']) as archive:
                    frame = json.loads(archive.read('frame.json'))
                    self.assertEqual(frame['request_id'], camera['id'])
                    self.assertEqual(frame['requested_camera']['position'], camera['position'])
                    self.assertEqual(archive.read('rgb.png'), self.backend.files[row['view_id'] + '-image'])
            self.assertEqual(isaac_sim(args, output, config), result)
            self.assertEqual(isaac_sim({**args, 'action': 'invoke', 'feature_id': 'benchforge.capture_views'},
                                       output, config), result)
            channel_dir = self.root / 'channel-subset'
            channel_dir.mkdir()
            channel_args = {**args, 'request_id': 'channel-subset', 'request': {
                **args['request'], 'cameras': [cameras[1]], 'channels': ['depth_m', 'rgb'],
            }}
            subset = isaac_sim(channel_args, channel_dir, config)
            self.assertEqual(subset['job_ids'], result['job_ids'])
            self.assertEqual(subset['views'][0]['evidence_request_id'], result['views'][1]['evidence_request_id'])
            with zipfile.ZipFile(subset['views'][0]['zip_path']) as alias:
                with zipfile.ZipFile(result['views'][1]['zip_path']) as original:
                    for name in ('frame.json', 'rgb.png', 'annotations.npz', 'labels.json'):
                        self.assertEqual(alias.read(name), original.read(name))
            channel_args['request']['channels'] = ['thermal']
            with self.assertRaisesRegex(ValueError, 'channels must be a nonempty list'):
                isaac_sim(channel_args, channel_dir, config)
            cameras[0]['position'][0] += 1
            with self.assertRaisesRegex(ValueError, 'cannot change its camera'):
                isaac_sim(args, output, config)
            cameras[0]['id'] = 'left'
            with self.assertRaisesRegex(ValueError, 'must be distinct'):
                isaac_sim(args, output, config)
        self.assertEqual(len(self.backend.payloads), 1)

    def test_pending_hybrid_batch_resumes_the_same_job_after_default_changes(self):
        self.service.default_mode = 'hybrid'
        submit = self.backend.submit

        def start_running(*args, **kwargs):
            job = submit(*args, **kwargs)
            job.state = native.RUNNING
            return job

        cameras = [dict(self.body(i)['camera'], id=f'camera-{i}') for i in (2, 7)]
        request = {'task_id': 'sf_example.scene0', 'revision': 0, 'cameras': cameras}
        out = self.root / 'pending-operation'
        out.mkdir()
        with access_context(self.owner), patch.object(self.backend, 'submit', side_effect=start_running):
            first = self.service.publish_views(request, 'resume-original', out, defer=True)
            self.assertEqual(first['state'], 'pending')
            self.assertEqual(first['job_id'], 'capture-1')
            self.assertEqual(first['resume']['request_id'], 'resume-original')
            self.assertEqual(list(out.iterdir()), [])
            self.assertEqual(self.backend.payloads[0]['extension']['arguments']['render_mode'], 'hybrid')

            self.service.default_mode = 'path_trace'
            second = self.service.publish_views(request, 'resume-original', out, defer=True)
            self.assertEqual(second, first)
            self.backend.jobs['capture-1'].state = native.SUCCEEDED
            result = self.service.publish_views(request, 'resume-original', out, defer=True)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['job_ids'], ['capture-1'])
        self.assertEqual(len(result['views']), 2)
        with zipfile.ZipFile(result['views'][0]['zip_path']) as archive:
            render = json.loads(archive.read('frame.json'))['native_render']
        self.assertEqual((render['render_mode'], render['spp'], render['requested_spp'], render['path_bounces']),
                         ('hybrid', 1, 4, 0))
        self.assertEqual(len(self.backend.payloads), 1)

    def test_shared_views_reuse_native_jobs_across_aliases_and_question_groups(self):
        cameras = [dict(self.body(i)['camera'], id=f'initial-{i}') for i in (2, 7)]
        request = {'task_id': 'sf_example.scene0', 'revision': 0, 'cameras': cameras,
                   'question_group_ids': ['group-a']}
        first_dir, second_dir = self.root / 'first-batch', self.root / 'second-batch'
        first_dir.mkdir()
        second_dir.mkdir()
        with access_context(self.owner):
            first = self.service.publish_views(request, 'first', first_dir)
            changed = [{**cameras[1], 'id': 'renamed'},
                       dict(self.body(9)['camera'], id='new-camera')]
            second = self.service.publish_views({**request, 'cameras': changed,
                                                'question_group_ids': ['group-b']}, 'second', second_dir)
        self.assertEqual([len(row['extension']['arguments']['camera_views'])
                          for row in self.backend.payloads], [2, 1])
        self.assertEqual(second['capture_requests'][0]['request_id'], first['capture_requests'][1]['request_id'])
        self.assertEqual([row['reused'] for row in second['capture_requests']], [True, False])
        self.assertEqual([row['id'] for row in second['views']], ['renamed', 'new-camera'])
        shared_id = second['capture_requests'][0]['request_id']
        self.assertEqual(self.graph.subscribers[shared_id], {'group-a', 'group-b'})
        with zipfile.ZipFile(first['views'][1]['zip_path']) as original, zipfile.ZipFile(second['views'][0]['zip_path']) as reused:
            self.assertEqual(original.read('rgb.png'), reused.read('rgb.png'))
            self.assertEqual(original.read('frame.json'), reused.read('frame.json'))
        self.assertEqual(len(second['job_ids']), 2)

    @unittest.skipUnless(__import__("sys").platform == "linux", "Requires Linux descriptor-based publication")
    def test_reuse_verified_frame_and_replace_only_its_failed_peer(self):
        cameras = [dict(self.body(i)['camera'], id=f'camera-{i}') for i in (2, 7)]
        request = {'task_id': 'sf_example.scene0', 'revision': 0, 'cameras': cameras}
        original, reused, recovered = (self.root / key for key in ('original', 'reused', 'recovered'))
        for directory in (original, reused, recovered):
            directory.mkdir()
        checksums = self.backend.artifact_checksums

        def corrupt_peer(job, *, required):
            digests = checksums(job, required=required)
            if 'view_1-image' in digests:
                digests['view_1-image'] = 'incorrect'
            return digests

        with access_context(self.owner):
            with patch.object(self.backend, 'artifact_checksums', side_effect=corrupt_peer):
                with self.assertRaisesRegex(RetainedViewFailure, 'transport checksum'):
                    self.service.publish_views(request, 'original', original)
                self.drain()
            with patch.object(self.service.delivery, 'job_status', side_effect=AssertionError('frame is local')):
                result = self.service.publish_views({**request, 'cameras': [cameras[0]]},
                                                    'reused', reused, defer=True)
            self.assertEqual(result['job_ids'], ['capture-1'])
            self.assertTrue(result['capture_requests'][0]['reused'])
            with zipfile.ZipFile(original / 'camera-00.zip') as first, zipfile.ZipFile(reused / 'camera-00.zip') as alias:
                self.assertEqual(first.read('frame.json'), alias.read('frame.json'))
                self.assertEqual(first.read('rgb.png'), alias.read('rgb.png'))
            self.backend.jobs['capture-1'].state = native.FAILED
            submit = self.backend.submit

            def start_running(*args, **kwargs):
                job = submit(*args, **kwargs)
                job.state = native.RUNNING
                return job

            with patch.object(self.backend, 'submit', side_effect=start_running):
                pending = self.service.publish_views(request, 'recovered', recovered, defer=True)
            self.assertEqual((pending['state'], pending['job_ids']), ('pending', ['capture-2']))
            from capabilities.isaac_sim.capture_receipts import observe_retained_batch

            operation_id = '0' * 16
            workspace = Path(self.owner.root_path)
            write_json(workspace / 'operations' / operation_id / 'result.json',
                       {'action': 'capture_views', **pending})
            with (patch('capabilities.isaac_sim.capture_receipts.read_transaction'),
                  patch('capabilities.isaac_sim.retained_views.RetainedViewService', return_value=self.service),
                  patch.object(self.backend, 'get', wraps=self.backend.get) as native_status):
                observed = observe_retained_batch(lambda: self.store, workspace, operation_id, self.service.config)
            self.assertEqual([job['job_id'] for job in observed['jobs']], ['capture-2'])
            native_status.assert_called_once_with('capture-2')
            self.backend.jobs['capture-2'].state = native.SUCCEEDED
            result = self.service.publish_views(request, 'recovered', recovered, defer=True)
            self.assertEqual(result['job_ids'], ['capture-1', 'capture-2'])
            self.assertEqual([row['reused'] for row in result['capture_requests']], [True, False])
            with self.assertRaisesRegex(RetainedViewFailure, 'transport checksum'):
                self.service.publish_views(request, 'original', original)
        self.assertEqual([len(payload['extension']['arguments']['camera_views'])
                          for payload in self.backend.payloads], [2, 1])

    def test_deferred_terminal_failure_keeps_original_attempt_and_retries_under_new_batch(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(2)['camera'], id='camera')]}
        original, retry = self.root / 'failed', self.root / 'replacement'
        original.mkdir()
        retry.mkdir()
        submit = self.backend.submit

        def start_running(*args, **kwargs):
            job = submit(*args, **kwargs)
            job.state = native.RUNNING
            return job

        with access_context(self.owner):
            with patch.object(self.backend, 'submit', side_effect=start_running):
                result = self.service.publish_views(request, 'failed', original, defer=True)
            self.assertEqual(result['state'], 'pending')
            job = self.backend.jobs[result['job_id']]
            job.state = native.FAILED
            job.result.Clear()
            failed = self.service.publish_views(request, 'failed', original, defer=True)
            self.assertEqual((failed['state'], failed['job_id']), ('failed', 'capture-1'))
            replacement = self.service.publish_views(request, 'replacement', retry, defer=True)
            self.assertEqual((replacement['state'], replacement['job_id']), ('completed', 'capture-2'))
            self.assertEqual(self.service.publish_views(request, 'failed', original, defer=True), failed)
        self.assertEqual(len(self.backend.payloads), 2)
        self.assertEqual(len(self.graph.requests), 1)

    def test_missing_native_attribute_is_rejected_before_render(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   's3_collection': {'template_id': 'C19-T01'},
                   'cameras': [dict(self.body(3)['camera'], id='desk')]}
        with access_context(self.owner), patch('capabilities.scene_library.acceptance.accepted_scene_source',
                                               return_value=({}, None, None)):
            with self.assertRaisesRegex(ValueError, 'front_axis'):
                self.service.publish_views(request, 'no-axis', self.root)
        self.assertEqual(len(self.backend.payloads), 0)

    def test_duplicate_pose_within_batch_reserves_one_observation(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(3)['camera'], id=name) for name in ('before', 'after')]}
        directory = self.root / 'equal-poses'
        directory.mkdir()
        with access_context(self.owner):
            result = self.service.publish_views(request, 'equal-poses', directory)
            replay = self.service.publish_views(request, 'equal-poses', directory)
        self.assertEqual(len(self.backend.payloads), 1)
        self.assertEqual(result['distinct_views'], 1)
        self.assertEqual(len(result['views']), 2)
        self.assertEqual(len({item['view_id'] for item in result['views']}), 1)
        self.assertEqual(result['job_id'], replay['job_id'])

    def test_concurrent_identical_camera_requests_submit_one_native_job(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(3)['camera'], id='desk')]}
        def capture_batch(index):
            directory = self.root / f'parallel-{index}'
            directory.mkdir()
            with access_context(self.owner):
                return self.service.publish_views(request, f'parallel-{index}', directory)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(capture_batch, range(4)))
        self.assertEqual(len(self.backend.payloads), 1)
        self.assertEqual(len({row['views'][0]['evidence_request_id'] for row in results}), 1)
        self.assertEqual(len({row['job_id'] for row in results}), 1)

    def test_interrupted_reservation_resumes_the_original_native_batch(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(3)['camera'], id='desk')]}
        original, subsequent = self.root / 'original-operation', self.root / 'subsequent-operation'
        original.mkdir()
        subsequent.mkdir()
        with access_context(self.owner):
            with patch.object(self.graph, 'record_capture', side_effect=ConnectionError('lost connection')):
                with self.assertRaisesRegex(ConnectionError, 'lost connection'):
                    self.service.publish_views(request, 'original-operation', original)
            index_path, = self.root.glob('**/shared_requests.json')
            index = json.loads(index_path.read_bytes())
            reserved_batch = index['requests'][0]['batch_id']
            self.assertEqual(len(self.backend.payloads), 0)

            result = self.service.publish_views(request, 'subsequent-operation', subsequent)
            resumed = self.service.publish_views(request, 'original-operation', original)
        self.assertEqual(result['batch_id'], reserved_batch)
        self.assertEqual(resumed['job_id'], result['job_id'])
        self.assertTrue(result['capture_requests'][0]['reused'])
        self.assertEqual(len(self.backend.payloads), 1)

    def test_legacy_assignment_restores_missing_graph_state_without_resubmission(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(2)['camera'], id='camera')]}
        original, resumed = self.root / 'legacy', self.root / 'restored'
        original.mkdir()
        resumed.mkdir()
        submit = self.backend.submit

        def running(*args, **kwargs):
            job = submit(*args, **kwargs)
            job.state = native.RUNNING
            return job

        with access_context(self.owner), patch.object(self.backend, 'submit', side_effect=running):
            first = self.service.publish_views(request, 'legacy', original, defer=True)
            row = self.graph.requests[0]
            original_batch = row['result']['batch_id']
            row.update(state='pending', result={}, job_id=None)
            restored = self.service.publish_views(request, 'restored', resumed, defer=True)
            self.assertEqual(first['job_id'], restored['job_id'])
            self.assertEqual(row['result']['batch_id'], original_batch)
            self.assertEqual(len(self.backend.payloads), 1)
            self.service.publish_views(request, 'legacy', original, defer=True)
            self.assertEqual(row['job_id'], first['job_id'])

    def test_new_operation_reuses_cohort_with_legacy_observer_deadline(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(i)['camera'], id=f'camera-{i}') for i in range(2)]}
        original, resumed = self.root / 'expired-operation', self.root / 'reused-operation'
        original.mkdir()
        resumed.mkdir()
        submit = self.backend.submit
        finished = []

        def running(*args, **kwargs):
            job = submit(*args, **kwargs)
            job.revision = 4
            finished.append(job)
            pending = native.Job(job_id=job.job_id, request_id=job.request_id, operation=job.operation,
                                 state=native.RUNNING, revision=1)
            self.backend.jobs[job.job_id] = pending
            return pending

        with access_context(self.owner), patch.object(self.backend, 'submit', side_effect=running):
            pending = self.service.publish_views(request, 'expired', original, defer=True)
        self.assertEqual(pending['state'], 'pending')
        frozen_job, = finished
        path, = self.root.glob('**/batch-evidence-*/jobs/capture/receipt.json')
        group = path.parents[2]
        failure = native.Job(job_id=frozen_job.job_id, request_id=frozen_job.request_id,
                             operation=frozen_job.operation, state=native.FAILED, revision=3)
        failure.failure.code = 'DEADLINE_EXCEEDED'
        failure.failure.message = 'Observation expired; accepted work is still retained on the simulator.'
        self.backend.jobs[frozen_job.job_id] = failure
        error = RemoteJobFailed(failure)
        write_json(path, error.job)
        write_json(group / 'failure.json', {'message': f'Retained batch failed: {str(error)[:500]}'})

        def resume(payload, request_id, *, feature=False):
            self.assertEqual(payload, self.backend.payloads[0])
            self.assertEqual(request_id, frozen_job.request_id)
            self.backend.jobs[frozen_job.job_id] = frozen_job
            return frozen_job

        with access_context(self.owner), patch.object(self.backend, 'submit', side_effect=resume) as replay:
            result = self.service.publish_views(request, 'reused', resumed, defer=True)
        self.drain()
        replay.assert_called_once()
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['job_id'], pending['job_id'])
        self.assertEqual(result['batch_id'], group.name.removeprefix('batch-'))
        self.assertTrue(all(view['reused'] for view in result['capture_requests']))
        self.assertEqual(self.backend.acked, [frozen_job.job_id])
        self.assertFalse((group / 'failure.json').exists())

    def test_render_resolution_change_invalidates_only_that_camera_request(self):
        request = {'task_id': 'sf_example.scene0', 'revision': 0,
                   'cameras': [dict(self.body(3)['camera'], id='desk')]}
        for index, size in enumerate((8, 16, 8)):
            directory = self.root / f'resolution-{index}'
            directory.mkdir()
            with access_context(self.owner):
                result = self.service.publish_views({**request, 'size': size}, f'resolution-{index}', directory)
            self.assertEqual(result['capture_requests'][0]['reused'], index == 2)
        self.assertEqual(len(self.backend.payloads), 2)
        self.assertEqual([row['extension']['arguments']['size'] for row in self.backend.payloads], [8, 16])

    def test_remote_error_reaches_every_member_without_partial_publication(self):
        error = RuntimeError('renderer unavailable')
        bodies = [self.body(i, batch_id='failure', expected_views=2) for i in range(2)]
        with patch.object(self.backend, 'submit', side_effect=error) as submit, ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.capture, b) for b in bodies]
            for future in futures:
                with self.assertRaisesRegex(RetainedViewFailure, 'renderer unavailable'):
                    future.result(timeout=5)
        self.assertEqual(submit.call_count, 1)
        self.assertFalse(self.backend.acked)

    def test_one_corrupt_frame_does_not_block_a_verified_peer_or_ack(self):
        original = self.backend.artifact_checksums
        def corrupted(job, *, required):
            digests = original(job, required=required)
            if 'view_1-image' in digests:
                digests['view_1-image'] = '0' * 64
            return digests
        bodies = [self.body(i, batch_id='bad-digest', expected_views=2) for i in range(2)]
        with (patch.object(self.backend, 'artifact_checksums', side_effect=corrupted),
              ThreadPoolExecutor(2) as pool):
            good, bad = [pool.submit(self.capture, b) for b in bodies]
            with zipfile.ZipFile(BytesIO(good.result(timeout=8))) as archive:
                self.assertEqual(json.loads(archive.read('frame.json'))['request_id'], 'camera-00')
            with self.assertRaisesRegex(RetainedViewFailure, 'transport checksum'):
                bad.result(timeout=8)
            self.drain()
            self.assertEqual(self.backend.acked, [])
            self.capture(bodies[0])
            self.assertEqual(len(self.backend.payloads), 1)

    def test_timeout_resumes_the_published_frame_and_the_same_native_job(self):
        bodies = [self.body(i, batch_id='reconnect', expected_views=2) for i in range(2)]
        finished = []
        def disconnect(job, *, stop, on_status, timeout):
            finished.append(job)
            partial = native.Job()
            partial.CopyFrom(job)
            partial.state = native.RUNNING
            partial.revision = 2
            del partial.result.fields['frames'].list_value.values[1]
            on_status(partial)
            raise TimeoutError('observer detached')
        with patch.object(self.backend, 'wait', side_effect=disconnect), ThreadPoolExecutor(2) as pool:
            first, second = [pool.submit(self.capture, b) for b in bodies]
            saved = first.result(timeout=5)
            with self.assertRaisesRegex(RetainedViewFailure, 'observer detached'):
                second.result(timeout=5)
            self.drain()
        self.assertFalse(self.backend.acked)
        with patch.object(self.backend, 'get', create=True, return_value=finished[0]):
            result = self.capture(bodies[1])
            self.drain()
        self.assertTrue(result)
        self.assertEqual(self.backend.acked, ['capture-1'])
        with zipfile.ZipFile(BytesIO(self.capture(bodies[0]))) as retried, zipfile.ZipFile(BytesIO(saved)) as original:
            self.assertEqual(retried.read('frame.json'), original.read('frame.json'))
        self.assertEqual(len(self.backend.payloads), 1)

    def test_gateway_deadline_recovers_same_job_and_legacy_marker(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                batch = 'gateway-deadline-' + str(legacy).lower()
                bodies = [self.body(i, batch_id=batch, expected_views=2) for i in range(2)]
                finished = []
                deadlines = []
                receivers = set()
                both_waiting = Event()
                condition_wait = self.service.delivery.condition.wait

                def waiting(*args, **kwargs):
                    receivers.add(current_thread())
                    if len(receivers) == 2:
                        both_waiting.set()
                    return condition_wait(*args, **kwargs)

                def disconnect(job, *, stop, on_status, timeout):
                    finished.append(job)
                    partial = native.Job()
                    partial.CopyFrom(job)
                    partial.state = native.RUNNING
                    partial.revision = 2
                    del partial.result.fields['frames'].list_value.values[1]
                    self.assertTrue(both_waiting.wait(4))
                    on_status(partial)
                    failure = native.Job(job_id=job.job_id, request_id=job.request_id, operation=job.operation,
                                         state=native.FAILED, revision=3)
                    failure.failure.code = 'DEADLINE_EXCEEDED'
                    failure.failure.message = 'Scene observation expired; accepted work is still retained on the simulator.'
                    deadlines.append(failure)
                    self.backend.jobs[job.job_id] = failure
                    on_status(failure)
                    raise RemoteJobFailed(failure)
                with (patch.object(self.backend, 'wait', side_effect=disconnect),
                      patch.object(self.service.delivery.condition, 'wait', side_effect=waiting),
                      ThreadPoolExecutor(2) as pool):
                    first, second = [pool.submit(self.capture, body) for body in bodies]
                    saved = first.result(timeout=5)
                    with self.assertRaisesRegex(RetainedViewFailure, 'DEADLINE_EXCEEDED'):
                        second.result(timeout=5)
                    self.drain()
                group, = self.root.glob('**/batch-' + batch)
                marker = group / 'failure.json'
                self.assertFalse(marker.exists())
                saved_receipt = (group / 'delivered/view_0.json').read_bytes()
                request = group / 'jobs/capture/request.json'
                frozen = json.loads(request.read_bytes())
                native_job, = finished
                native_job.revision = 4
                expected_prior_ack = self.backend.acked[:]
                if legacy:
                    write_json(marker, {'message': 'Unrelated permanent failure'})
                    with patch.object(self.backend, 'get', wraps=self.backend.get) as status:
                        with self.assertRaisesRegex(RetainedViewFailure, 'Unrelated permanent failure'):
                            self.capture(bodies[1])
                        status.assert_not_called()
                    write_json(marker, {'message': f'Retained batch failed: {str(RemoteJobFailed(deadlines[0]))[:500]}'})
                def resume(payload, request_id, *, feature=False):
                    self.assertEqual(payload, frozen['payload'])
                    self.assertEqual(request_id, native_job.request_id)
                    self.assertEqual(self.backend.acked, expected_prior_ack)
                    self.backend.jobs[native_job.job_id] = native_job
                    return native_job
                with patch.object(self.backend, 'submit', side_effect=resume) as replay:
                    if legacy:
                        roster = json.loads((group / 'members.json').read_bytes())
                        status = self.service.delivery.job_status(group, roster['identity'],
                            sorted(roster['members'].values(), key=lambda row: row['request_id']), existing_only=True)
                        self.assertEqual((status['job_id'], status['state']), (native_job.job_id, 'SUCCEEDED'))
                    retry = self.capture(bodies[1])
                    self.drain()
                self.assertTrue(retry)
                replay.assert_called_once()
                self.assertEqual(self.backend.acked, [*expected_prior_ack, native_job.job_id])
                self.assertEqual(json.loads(request.read_bytes()), frozen)
                self.assertFalse(marker.exists())
                self.assertEqual((group / 'delivered/view_0.json').read_bytes(), saved_receipt)
                with zipfile.ZipFile(BytesIO(self.capture(bodies[0]))) as retried, zipfile.ZipFile(BytesIO(saved)) as original:
                    self.assertEqual(retried.read('frame.json'), original.read('frame.json'))
        self.assertEqual(len(self.backend.payloads), 2)


    def test_running_frames_require_matching_native_and_wire_artifacts(self):
        client = object.__new__(A100Client)
        packet = wire.Job(id='job')
        packet.native_job.job_id = 'job'
        packet.native_job.artifacts.add(artifact_id='pixels', size_bytes=3)
        job = client._unpack(packet, 'job')
        with self.assertRaisesRegex(ValueError, 'no transport checksum'):
            client.artifact_checksums(job, required=True)
        wire_row = packet.artifacts.add(artifact_id='pixels', size_bytes=4, sha256='3'*64)
        job = client._unpack(packet, 'job')
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            client.artifact_checksums(job, required=True)
        wire_row.size_bytes = 3
        job = client._unpack(packet, 'job')
        self.assertEqual(client.artifact_checksums(job, required=True), {'pixels':'3'*64})

    def test_http_requires_scope_and_delivers_a_later_index_before_the_last_camera(self):
        from server import http_api
        ready = Event()
        finish = Event()
        servers = []
        complete = []
        original_submit = self.backend.submit

        def submit(*args, **kwargs):
            job = original_submit(*args, **kwargs)
            complete.append(job)
            return native.Job(job_id=job.job_id, request_id=job.request_id, state=native.RUNNING, revision=1)

        def watch(job, *, stop, on_status, timeout):
            on_status(job)
            final = complete[0]
            partial = native.Job()
            partial.CopyFrom(final)
            partial.state = native.RUNNING
            partial.revision = 2
            del partial.result.fields['frames'].list_value.values[0]
            on_status(partial)
            if not finish.wait(8):
                raise RuntimeError('HTTP waited for the other camera')
            final.revision = 3
            on_status(final)
            return final

        def listen(_address, handler):
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            servers.append(server)
            ready.set()
            return server

        config = {**self.service.config, 'artifacts': str(self.root), 'operator_token': 'fixture-only'}
        with (
            patch('sys.argv', ['http_api', '--config', 'fixture.json']),
            patch('service_access.runtime_config.load_service_config', return_value=config),
            patch('service_access.runtime_config.apply_runtime_environment'),
            patch('storage.scene_jobs.migrate_capture.migrate_capture', return_value={}),
            patch('service_access.access_scope.resolve_ticket', return_value=self.owner),
            patch('server.access_requests.require_run', side_effect=lambda e, run: self.check_scope(e, run + '.scene0')),
            patch('capabilities.isaac_sim.retained_views.RetainedViewService', return_value=self.service),
            patch.object(http_api, 'create_store', return_value=self.store),
            patch.object(http_api, 'coordinate', return_value=None),
            patch.object(http_api, 'ThreadingHTTPServer', side_effect=listen),
            patch.object(self.backend, 'submit', side_effect=submit),
            patch.object(self.backend, 'wait', side_effect=watch),
            ThreadPoolExecutor(3) as pool,
        ):
            thread = pool.submit(http_api.main)
            self.assertTrue(ready.wait(5))
            server = servers[0]
            try:
                url = f'http://127.0.0.1:{server.server_port}/capture/retained-view'
                body = json.dumps(self.body(2)).encode()
                headers = {'Authorization': 'Bearer fixture-only', 'Content-Type': 'application/json'}
                with self.assertRaises(HTTPError) as denied:
                    urlopen(Request(url, data=body, headers=headers), timeout=5)
                self.assertEqual(denied.exception.code, 403)
                headers['X-BenchForge-Scope'] = 'signed-owner-fixture'
                def post(i):
                    value = self.body(i, batch_id='live-http', expected_views=2)
                    with urlopen(Request(url, data=json.dumps(value).encode(), headers=headers), timeout=10) as response:
                        self.assertEqual(response.headers['Content-Type'], 'application/zip')
                        with zipfile.ZipFile(BytesIO(response.read())) as archive:
                            self.assertEqual(set(archive.namelist()), {'frame.json', 'rgb.png', 'annotations.npz', 'labels.json'})
                            return json.loads(archive.read('frame.json'))
                last = pool.submit(post, 1)
                first = pool.submit(post, 2)
                result = first.result(timeout=5)
                self.assertEqual(result['request_id'], 'camera-02')
                self.assertEqual(result['view_id'], 'view_1')
                timing = result['delivery_timing']
                self.assertLessEqual(timing['native_ready_observed_unix_s'], timing['download_started_unix_s'])
                self.assertLessEqual(timing['download_verified_unix_s'], time.time())
                self.assertFalse(last.done())
                self.assertFalse(self.backend.acked)
                self.assertEqual(post(2), result)
                finish.set()
                self.assertEqual(last.result(timeout=5)['request_id'], 'camera-01')
                self.drain()
                self.assertEqual(self.backend.acked, ['capture-1'])
            finally:
                finish.set()
                server.shutdown()
                thread.result(timeout=5)
