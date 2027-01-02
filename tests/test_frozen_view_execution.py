"""Regression checks for one durable attempt with multiple authored camera jobs."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from capabilities.isaac_sim.grpc import native_pb2 as pb
from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.transport import ObservationWindowExpired
from capabilities.isaac_sim.view_execution import capture_authored_views, frozen_render_modes, frozen_view_execution


class RetainedClient:
    endpoint = "test-fleet"
    timeout = 2

    def __init__(self):
        self.jobs = {}
        self.events = []
        self.manifest = None
        self.disconnect = True

    def submit(self, payload, identity, *, feature=False):
        arguments = payload["extension"]["arguments"]
        cameras = arguments.get("frozen_cameras", arguments.get("cameras"))
        job = pb.Job(job_id=f"job-{len(self.jobs)}", request_id=identity, state=pb.SUCCEEDED)
        job.result.update({"frames": [{"camera": camera} for camera in cameras]})
        self.jobs[job.job_id] = job
        self.manifest = job.job_id
        self.events.append(("submit", job.job_id, arguments))
        return job

    def get(self, identity):
        self.manifest = identity
        return self.jobs[identity]

    def wait(self, job, *, stop, on_status, timeout):
        self.events.append(("wait", job.job_id))
        on_status(job)
        if self.disconnect:
            raise ConnectionError("observation disconnected")
        return job

    def download(self, job, directory, *, stop):
        if self.manifest != job.job_id:
            raise AssertionError("download used another job's artifact manifest")
        return {"scene-frame": str(directory)}


class FrozenViewExecutionTests(unittest.TestCase):
    def test_production_default_supersedes_legacy_scene_renderer(self):
        live = {'capabilities': [{'name': 'extension.scene.capture', 'availability': 'AVAILABLE',
                                  'details': {'hybrid_render_ready': True}}]}
        program = {'render_environment': {'renderer': 'PathTracing', 'samples_per_pixel': 1024}}
        scope = {'view_indices': [0, 1], 'view_render_modes': {'1': 'path_trace'}}
        with TemporaryDirectory() as temp:
            self.assertEqual(frozen_render_modes(Path(temp), program, scope, live, default_mode='hybrid'),
                             {0: 'hybrid', 1: 'path_trace'})
        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, 'no ready hybrid renderer'):
                frozen_render_modes(Path(temp), program, scope, {}, default_mode='hybrid')

    def test_modes_bound_to_roster_survive_a_disconnect(self):
        scope = {'view_indices': [2, 0, 1], 'view_render_modes': {'0': 'path_trace'}}
        live = {'capabilities': [{'name': 'extension.scene.capture', 'availability': 'AVAILABLE',
                                  'details': {'hybrid_render_ready': True}}]}
        cameras = ['/A', '/B', '/C']
        with TemporaryDirectory() as temp:
            attempt = Path(temp)
            modes = frozen_render_modes(attempt, {}, scope, live)
            self.assertEqual(modes, {2: 'hybrid', 0: 'path_trace', 1: 'hybrid'})
            with self.assertRaisesRegex(ValueError, 'no ready hybrid renderer'):
                frozen_render_modes(attempt, {}, scope, {})
            client = RetainedClient()
            def run():
                jobs = DurableTasks(client, attempt / 'jobs', 'attempt')
                return list(capture_authored_views(jobs, 'session', cameras, scope['view_indices'],
                    {'size': 1024}, frozen=True, samples={2: 1, 0: 32, 1: 1}, modes=modes))
            with self.assertRaises(ConnectionError):
                run()
            client.disconnect = False
            frames = run()
            self.assertEqual([job.job_id for _, job, *_ in frames], ['job-0', 'job-1', 'job-2'])
            sent = [e[2] for e in client.events if e[0] == 'submit']
            self.assertEqual([(a['frozen_cameras'], a['render_mode'], a['spp']) for a in sent],
                             [(['/C'], 'hybrid', 1), (['/A'], 'path_trace', 32), (['/B'], 'hybrid', 1)])
        with TemporaryDirectory() as temp:
            self.assertIsNone(frozen_render_modes(Path(temp), {}, {'view_indices': [0]}, {}))
            self.assertIsNone(frozen_render_modes(Path(temp), {}, {'view_indices': [0]}, live))
        with TemporaryDirectory() as temp:
            modes = frozen_render_modes(Path(temp), {'render_environment': {'renderer': 'PathTracing'}},
                                        {'view_indices': [0]}, live)
            self.assertEqual(modes, {0: 'path_trace'})

    def test_shards_are_admitted_before_wait_and_resume_terminal_job_ids(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            client = RetainedClient()
            indices = [2, 0, 1]
            cameras = ["/World/Z", "/World/X", "/World/Y"]
            quality = {"size": 2048, "spp": 1024, "annotations": True}
            self.assertTrue(frozen_view_execution(root, indices, True))
            jobs = DurableTasks(client, root / "jobs", "attempt")
            with self.assertRaises(ConnectionError):
                list(capture_authored_views(jobs, "retained", cameras, indices, quality, frozen=True))
            self.assertEqual([event[0] for event in client.events], ["submit", "submit", "submit", "wait"])
            self.assertTrue(frozen_view_execution(root, indices, False))
            client.disconnect = False
            replay = DurableTasks(client, root / "jobs", "attempt")
            result = list(capture_authored_views(replay, "retained", cameras, indices, quality, frozen=True))
            self.assertEqual([group for group, _, _, _ in result], [[2], [0], [1]])
            self.assertEqual([job.job_id for _, job, _, _ in result], ["job-0", "job-1", "job-2"])
            self.assertEqual([row["frames"][0]["camera"] for _, _, row, _ in result],
                             ["/World/Y", "/World/Z", "/World/X"])
            self.assertEqual(
                [event[2] for event in client.events if event[0] == "submit"],
                [{"session_id": "retained", "frozen_cameras": [cameras[index]], **quality} for index in indices],
            )
            with self.assertRaisesRegex(ValueError, "roster changed"):
                frozen_view_execution(root, [0, 1], True)

    def test_adaptive_jobs_keep_camera_bindings_and_resolution_across_recovery(self):
        for frozen in (True, False):
            with self.subTest(frozen=frozen), TemporaryDirectory() as path:
                root = Path(path)
                client = RetainedClient()
                cameras = ['/Camera/A', '/Camera/B', '/Camera/C', '/Camera/D']
                indices = [3, 0, 1, 2]
                sizes = {0: 1024, 1: 1536, 2: 2048, 3: 1024}
                quality = {'spp': 1024, 'annotations': True}
                def run():
                    return list(capture_authored_views(
                        DurableTasks(client, root / 'jobs', 'attempt'), 'retained',
                        cameras, indices, quality, frozen=frozen, resolutions=sizes))
                with self.assertRaises(ConnectionError):
                    run()
                client.disconnect = False
                finished = run()
                expected = [[3], [0], [1], [2]] if frozen else [[3, 0], [1], [2]]
                self.assertEqual([group for group, *_ in finished], expected)
                submits = [event for event in client.events if event[0] == 'submit']
                self.assertEqual(len(submits), len(expected))
                for (_, _, args), group in zip(submits, expected):
                    self.assertEqual(args['size'], sizes[group[0]])
                    self.assertEqual(args['spp'], 1024)
                    self.assertEqual(args['frozen_cameras' if frozen else 'cameras'],
                                     [cameras[index] for index in group])

    def test_ready_view_is_published_and_refills_while_an_earlier_view_is_running(self):
        class OutOfOrderClient(RetainedClient):
            def submit(self, payload, identity, **kwargs):
                job = super().submit(payload, identity, **kwargs)
                if job.job_id == 'job-0':
                    job.state = pb.RUNNING
                return job

            def wait(self, job, **kwargs):
                if job.state != pb.SUCCEEDED:
                    raise AssertionError("A ready camera must be received before watching a slow camera")
                return super().wait(job, **kwargs)

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            client = OutOfOrderClient()
            client.disconnect = False
            cameras = [f'/Camera/{index}' for index in range(9)]
            requests = DurableTasks(client, root / 'jobs', 'attempt')
            stream = capture_authored_views(requests, 'retained', cameras, list(range(9)),
                                            {'size': 1024, 'spp': 32}, frozen=True, yield_windows=True)
            first = next(stream)
            self.assertEqual([row[0] for row in first], [[index] for index in range(1, 8)])
            self.assertEqual(first[0][1].job_id, 'job-1')
            self.assertEqual(client.jobs['job-0'].state, pb.RUNNING)
            self.assertEqual(len(client.jobs), 9)
            self.assertTrue((root / 'jobs/views-8/request.json').is_file())
            stream.close()

            client.jobs['job-0'].state = pb.SUCCEEDED
            resumed = list(capture_authored_views(
                DurableTasks(client, root / 'jobs', 'attempt'), 'retained', cameras,
                list(range(9)), {'size': 1024, 'spp': 32}, frozen=True))
            self.assertEqual([row[0] for row in resumed], [[index] for index in range(9)])
            self.assertEqual(len(client.jobs), 9)

    def test_bounded_observation_rotates_without_waiting_for_the_first_job_to_finish(self):
        class WatchingClient(RetainedClient):
            def submit(self, payload, identity, **kwargs):
                job = super().submit(payload, identity, **kwargs)
                job.state = pb.RUNNING
                return job

            def wait(self, job, *, stop, on_status, timeout):
                self.events.append(('watch', job.job_id, timeout))
                on_status(job)
                if job.job_id == 'job-0':
                    raise ObservationWindowExpired('still running')
                job.state = pb.SUCCEEDED
                return job

        with TemporaryDirectory() as temporary:
            client = WatchingClient()
            stream = capture_authored_views(
                DurableTasks(client, Path(temporary) / 'jobs', 'attempt'), 'retained',
                ['/A', '/B'], [0, 1], {'size': 1024, 'spp': 32}, frozen=True)
            self.assertEqual(next(stream)[0], [1])
            self.assertEqual([event for event in client.events if event[0] == 'watch'],
                             [('watch', 'job-0', 1), ('watch', 'job-1', 1)])
            stream.close()

    def test_completion_refresh_rejects_a_changed_request_identity(self):
        class ChangedClient(RetainedClient):
            def get(self, identity):
                job = pb.Job()
                job.CopyFrom(super().get(identity))
                job.request_id = 'another-request'
                return job

        with TemporaryDirectory() as temporary:
            client = ChangedClient()
            with self.assertRaisesRegex(ValueError, 'Different native job'):
                list(capture_authored_views(
                    DurableTasks(client, Path(temporary) / 'jobs', 'attempt'), 'retained',
                    ['/A'], [0], {'size': 1024, 'spp': 32}, frozen=True))

    def test_prior_serial_job_keeps_original_batch_and_request_key(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            client = RetainedClient()
            client.disconnect = False
            jobs = DurableTasks(client, root / "jobs", "attempt")
            cameras = ["/World/View0", "/World/View1"]
            initial = list(capture_authored_views(jobs, "retained", cameras, [0, 1], {}, frozen=False))
            self.assertFalse(frozen_view_execution(root, [0, 1], True))
            self.assertFalse((root / "view-execution.json").exists())
            self.assertEqual(initial[0][1].job_id, "job-0")
            self.assertEqual(client.events[0][2], {"session_id": "retained", "cameras": cameras})
