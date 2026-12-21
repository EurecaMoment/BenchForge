"""Deliver each complete camera independently while observing one durable native capture."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
import json
import logging
import os
from threading import Condition, Thread
import time

import grpc
from capabilities.isaac_sim.grpc import native_pb2
from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.unified_transport import TRANSIENT, document
from capabilities.isaac_sim.retained_view_output import frame_output
from storage.file_lock import file_lock
from storage.files import write_json


class RetainedViewFailure(RuntimeError):
    """The requested camera could not be published from its native job."""


def _publication_lock(path):
    # On Windows the new directory entry can be enumerated during an atomic
    # replace before CRT readers are permitted to open its handle.
    return file_lock(path.with_name('.' + path.name + '.lock')) if os.name == 'nt' else nullcontext()


def _read(path):
    with _publication_lock(path):
        return json.loads(path.read_bytes())


def _publish(path, data):
    with _publication_lock(path):
        write_json(path, data)


def _retryable(error):
    return isinstance(error, TimeoutError) or isinstance(error, grpc.RpcError) and error.code() in TRANSIENT


def _projection(job, frame):
    refs = [frame['image'], frame['annotations']['arrays'], frame['annotations']['labels']]
    if any(not isinstance(ref, str) or not ref.startswith('artifact://') for ref in refs):
        raise ValueError('Native frame is missing an artifact handle')
    selected = {ref.removeprefix('artifact://') for ref in refs}
    artifacts = [row for row in job.artifacts if row.artifact_id in selected]
    if len(selected) != 3 or len(artifacts) != 3 or {row.artifact_id for row in artifacts} != selected:
        raise ValueError('Camera output is absent from the native job manifest')
    result = native_pb2.Job(job_id=job.job_id, request_id=job.request_id, operation=job.operation,
                            state=job.state, revision=job.revision)
    result.artifacts.extend(artifacts)
    return result


class RetainedDelivery:
    def __init__(self, config, client_factory):
        self.config, self.client_factory = config, client_factory
        self.condition = Condition()
        self.active = {}

    def _signal(self):
        with self.condition:
            self.condition.notify_all()

    def receive(self, group, identity, members, request_id=None):
        index, failure = group / 'frames.json', group / 'failure.json'
        selected = None
        if request_id is not None:
            number = next(i for i, member in enumerate(members) if member['request_id'] == request_id)
            selected = group / 'delivered' / f'view_{number}.json'
            if selected.is_file() and not (group / 'ack-pending.json').exists():
                return _read(selected)['output']
        # The coordinator outlives the first HTTP request, even when that request's
        # camera finishes first. Separate service processes share the durable file lock.
        with self.condition:
            future = self.active.get(group)
            if future is None and not failure.exists() and (not index.exists() or (group / 'ack-pending.json').exists()):
                future = self.active[group] = Future()
                Thread(target=copy_context().run, args=(self._work, group, identity, members, future),
                       name='retained-capture', daemon=True).start()
            while True:
                if selected is not None and selected.exists():
                    return _read(selected)['output']
                if index.exists():
                    outputs = _read(index)
                    return outputs if request_id is None else outputs[request_id]
                if selected is not None and selected.with_suffix('.error.json').exists():
                    raise RetainedViewFailure(_read(selected.with_suffix('.error.json'))['message'])
                if failure.exists():
                    raise RetainedViewFailure(_read(failure)['message'])
                if future is not None and future.done():
                    future.result()
                    raise RetainedViewFailure('Native job ended without this camera receipt')
                self.condition.wait(.1)

    def _work(self, group, identity, members, future):
        try:
            with file_lock(group / '.render.lock'):
                if (group / 'failure.json').exists():
                    raise RetainedViewFailure(_read(group / 'failure.json')['message'])
                index = group / 'frames.json'
                pending = group / 'ack-pending.json'
                if not index.exists() or pending.exists():
                    client = self.client_factory(self.config)
                    try:
                        if not index.exists():
                            self._capture(client, group, identity, members)
                        if pending.exists():
                            try:
                                client.ack(_read(pending)['job_id'], timeout=3)
                                pending.unlink()
                            except grpc.RpcError:
                                logging.getLogger(__name__).warning('Remote cleanup deferred for %s', group.name)
                    except Exception as error:
                        if not _retryable(error) and not index.exists():
                            _publish(group / 'failure.json', {'message': f'Retained batch failed: {str(error)[:500]}'})
                        raise
                    finally:
                        client.close()
            future.set_result(None)
        except Exception as error:
            future.set_exception(RetainedViewFailure(str(error)))
        finally:
            with self.condition:
                self.active.pop(group, None)
                self.condition.notify_all()

    @staticmethod
    def _submit(tasks, identity, members):
        arguments = {'session_id': identity['session_id'],
                     'camera_views': [dict(member['camera'], id=f'view_{i}') for i, member in enumerate(members)],
                     'size': identity['size'], 'spp': identity['spp'], 'annotations': True}
        for key in ('gpu_strategy', 'render_mode'):
            if key in identity:
                arguments[key] = identity[key]
        return tasks.submit('capture', {'extension': {'operation': 'scene.capture', 'arguments': arguments}})

    def job_status(self, group, identity, members, *, existing_only=False):
        from capabilities.isaac_sim.grpc.receipts import job_summary, refresh_receipt, retained_observation_timeout

        receipt = group / 'jobs' / 'capture' / 'receipt.json'
        if (group / 'frames.json').exists():
            return job_summary(_read(receipt))
        client = self.client_factory(self.config)
        try:
            if receipt.is_file():
                saved = _read(receipt)
                job = document(client.get(saved['job_id']))
                if job['request_id'] != saved['request_id'] or job['operation'] != 'extension.scene.capture':
                    raise ValueError('Retained camera job differs from its frozen receipt')
                if job['state'] in {'FAILED', 'CANCELLED', 'INTERRUPTED'} and not retained_observation_timeout(job):
                    job = refresh_receipt(receipt, job)
            elif existing_only:
                raise ValueError('Existing retained job has no native receipt')
            else:
                tasks = DurableTasks(client, group / 'jobs', str(group))
                job = document(self._submit(tasks, identity, members))
            return job_summary(job)
        finally:
            client.close()

    def _capture(self, client, group, identity, members):
        tasks = DurableTasks(client, group / 'jobs', str(group))
        by_view = {f'view_{i}': member for i, member in enumerate(members)}
        job = self._submit(tasks, identity, members)
        pending, signatures = {}, {}
        with ThreadPoolExecutor(max_workers=len(members), thread_name_prefix='retained-view') as pool:
            def observe(snapshot):
                terminal = snapshot.state == native_pb2.SUCCEEDED
                result = document(snapshot).get('result', {})
                frames = result.get('frames', [])
                if not frames and not terminal:
                    return
                ids = [frame['view_id'] for frame in frames]
                if (result.get('session_id') != identity['session_id'] or result.get('physics_tick') != identity['physics_tick']
                        or len(ids) != len(set(ids)) or not set(ids).issubset(by_view)
                        or not set(signatures).issubset(ids) or terminal and ids != list(by_view)):
                    raise ValueError('Native capture returned a different session, physics tick, or view roster')
                for values in ([f['image'] for f in frames], [f['annotations']['arrays'] for f in frames]):
                    if len(set(values)) != len(values):
                        raise ValueError('Distinct cameras share an RGB or pixel annotation artifact')
                observed = time.time()
                for frame in frames:
                    view = frame['view_id']
                    projection = _projection(snapshot, frame)
                    digests = client.artifact_checksums(projection, required=not terminal)
                    signature = {'job_id': snapshot.job_id, 'frame': frame,
                                 'artifacts': {a.artifact_id: [a.name, a.size_bytes, digests.get(a.artifact_id)]
                                               for a in projection.artifacts}}
                    if view in signatures:
                        if signatures[view] != signature:
                            raise ValueError('An already published native frame changed')
                        continue
                    signatures[view] = signature
                    pending[view] = pool.submit(self._save, client, group, identity, by_view[view],
                                                projection, signature, digests, observed)
            tasks.on_status = observe
            tasks.wait('capture', job)
            if set(pending) != set(by_view):
                raise ValueError('Terminal native capture omitted a camera')
            outputs = {row['request_id']: pending[view].result() for view, row in by_view.items()}
        _publish(group / 'ack-pending.json', {'job_id': job.job_id})
        _publish(group / 'frames.json', outputs)
        self._signal()

    def _save(self, client, group, identity, member, projection, signature, digests, observed):
        frame = signature['frame']
        view = frame['view_id']
        receipt = group / 'delivered' / (view + '.json')
        try:
            if receipt.exists():
                saved = _read(receipt)
                if saved['native'] != signature:
                    raise ValueError('Saved frame disagrees with the current native capture')
                return saved['output']
            started = time.time()
            files = client.download(projection, group / 'jobs' / 'capture' / 'views' / view / 'artifacts')
            if any(item['sha256'] != digests[item['artifact_id']] for item in files if item['artifact_id'] in digests):
                raise ValueError('Downloaded camera artifact failed its transport checksum')
            verified = time.time()
            public = {key: value for key, value in identity.items() if key not in ('owner', 'endpoint', 'capture_endpoint')}
            output = frame_output(group, files, frame, member, dict(public, job_id=projection.job_id))
            output['frame']['delivery_timing'] = {'native_ready_observed_unix_s': observed,
                'download_started_unix_s': started, 'download_verified_unix_s': verified,
                'frame_validated_unix_s': time.time()}
            _publish(receipt, {'native': signature, 'output': output})
            return output
        except Exception as error:
            if not _retryable(error):
                _publish(receipt.with_suffix('.error.json'), {'message': f'Retained frame failed: {str(error)[:500]}'})
            raise
        finally:
            self._signal()
