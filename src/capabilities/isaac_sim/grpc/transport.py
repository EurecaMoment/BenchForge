"""Retained tasks and their historical receipt format on SimulationService."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

import grpc
from google.protobuf.json_format import ParseDict

from capabilities.isaac_sim.grpc import native_pb2 as pb, simulation_pb2 as rpc
from capabilities.isaac_sim.grpc.unified_transport import (
    ObservationWindowExpired, SimulationClient, TRANSIENT, document, download_manifest_files,
)
from service_access.request_context import RunCancelled
from storage.files import write_json
from storage.file_lock import file_lock, LockBusyError


TERMINAL = {pb.SUCCEEDED, pb.FAILED, pb.CANCELLED, pb.INTERRUPTED}


@contextmanager
def upload_slot(endpoint, deadline, stop):
    """Limit data streams across BenchForge processes using this user's endpoint."""
    key = hashlib.sha256(endpoint.encode()).hexdigest()
    uid = os.getuid() if os.name == 'posix' else None
    runtime = Path('/dev/shm') if uid is not None and Path('/dev/shm').is_dir() else Path(tempfile.gettempdir())
    root = runtime / ('benchforge-isaac-upload-' + str(uid))
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or uid is not None and (info.st_uid != uid or info.st_mode & 0o077):
        raise PermissionError('Isaac Sim upload slot directory must be private to this service account')
    directory = root / key
    with ExitStack() as locks:
        while True:
            if stop is not None and stop.is_set():
                raise RunCancelled('Isaac Sim upload cancelled while waiting for a slot')
            for slot in ('0', '1'):
                try:
                    locks.enter_context(file_lock(directory / slot, blocking=False))
                except LockBusyError:
                    continue
                yield
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Isaac Sim endpoint upload slots did not become available')
            time.sleep(min(remaining, .2))


def native_job(envelope, job_id):
    """An RTX snapshot cannot be mistaken for a retained, session-owned job."""
    if (not envelope.HasField('native_job') or envelope.id != job_id
            or envelope.native_job.job_id != job_id):
        raise ValueError('Isaac Sim returned an inconsistent native job identity')
    return envelope.native_job


class RemoteJobFailed(RuntimeError):
    # Preserve complete receipts for remote tasks, writing failure status, error codes, and reasons into exceptions.
    def __init__(self, job):
        self.job = document(job)
        super().__init__(f"Isaac Sim job {job.job_id} {pb.JobState.Name(job.state)}: "
                         f"{job.failure.code}: {job.failure.message}")


class A100Client(SimulationClient):
    """Retained-session operations share the snapshot client's endpoint and credentials."""

    def submit(self, payload, request_id, *, feature=False, placement=None):
        message = rpc.SubmitJobRequest(request_id=request_id)
        ParseDict(payload, message.native_feature if feature else message.native_task)
        if placement is None:
            handle = self.call('SubmitJob', message)
        else:
            handle = self.stub.SubmitJob(message, timeout=self.timeout,
                                        metadata=(*self.metadata, ('x-benchforge-scene-placement', placement)))
        if not handle.id:
            raise ValueError('Isaac Sim returned an empty job handle')
        job = self.get(handle.id)
        if job.request_id != request_id:
            raise ValueError('Isaac Sim returned another request identity')
        return job

    def get(self, job_id):
        return self._unpack(super().get(job_id), job_id)

    def _unpack(self, envelope, job_id):
        job = native_job(envelope, job_id)
        self._snapshot_manifest = (job_id, {a.artifact_id: (a.size_bytes, a.sha256.lower())
                                            for a in envelope.artifacts})
        return job

    def artifact_checksums(self, job, *, required):
        identity, available = self._snapshot_manifest
        result = {}
        for row in job.artifacts:
            size, digest = available.get(row.artifact_id, (None, ''))
            if identity != job.job_id or (digest and (size != row.size_bytes or not re.fullmatch('[a-f0-9]{64}', digest))):
                raise ValueError('Native artifact disagrees with its transport manifest')
            if required and not digest:
                raise ValueError('A ready native frame has no transport checksum')
            if digest:
                result[row.artifact_id] = digest
        return result

    def cancel(self, job_id):
        return native_job(super().cancel(job_id), job_id)

    # Poll tasks until terminal state, timeout, or stop, distinguishing explicit cancellation from local observation stop.
    def wait(self, job, *, stop=None, on_status=lambda job: None, timeout=None):
        deadline = time.monotonic() + (self.job_timeout if timeout is None else timeout)
        while True:
            on_status(job)
            if job.state in TERMINAL:
                if job.state != pb.SUCCEEDED:
                    raise RemoteJobFailed(job)
                return job
            if stop is not None and stop.is_set():
                # Host shutdown/lease loss only disconnect observation. Explicit
                # run cancellation asks the service, without claiming a GPU abort.
                if getattr(stop, 'canceled', False):
                    try:
                        cancelled = self.cancel(job.job_id)
                        on_status(cancelled)
                    except grpc.RpcError as error:
                        if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
                            raise
                raise RunCancelled(f'Isaac Sim observation detached from {job.job_id}; receipt retained')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ObservationWindowExpired(f'Isaac Sim job {job.job_id} still exists; resume the retained receipt')
            stream = self.stub.WatchJob(rpc.GetJobRequest(job_id=job.job_id,
                                        after_revision=job.revision),
                                        timeout=min(3, remaining), metadata=self.metadata)
            try:
                for envelope in stream:
                    current = self._unpack(envelope, job.job_id)
                    if current.request_id != job.request_id or current.revision < job.revision:
                        raise ValueError('Isaac Sim returned an inconsistent job stream')
                    job = current
                    on_status(job)
                    if job.state in TERMINAL or stop is not None and stop.is_set():
                        break
            except grpc.RpcError as error:
                if error.code() not in TRANSIENT:
                    raise
                if error.code() != grpc.StatusCode.DEADLINE_EXCEEDED:
                    time.sleep(min(.25, max(0, deadline - time.monotonic())))
            finally:
                stream.cancel()

    # Compute file digests and upload in chunks, returning an immutable asset handle registered by the service.
    def upload(self, path, *, asset_id='', relative_path=None, stop=None, deadline=None, sha256=None):
        path = Path(path)
        digest = sha256
        if digest is None:
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        chunk_bytes = max(1, min(self.chunk_bytes, 1024 * 1024))
        def chunks():
            with path.open('rb') as stream:
                yield pb.UploadChunk(asset_id=asset_id, relative_path=relative_path or path.name,
                        sha256=digest, data=stream.read(chunk_bytes))
                while data := stream.read(chunk_bytes):
                    if stop is not None and stop.is_set():
                        raise RunCancelled('Isaac Sim asset upload cancelled')
                    yield pb.UploadChunk(data=data)
        # Large transfers share the same SSH link; the unary RPC timeout is too short.
        end = time.monotonic() + min(self.job_timeout, 1800)
        if deadline is not None:
            end = min(end, deadline)
        size = path.stat().st_size
        budget = min(600., max(self.timeout, 30. + size / (256 * 1024)))
        with upload_slot(self.endpoint, end, stop):
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Isaac Sim asset upload exhausted its deadline')
            result = self.call('UploadAsset', chunks(), timeout=min(budget, remaining))
        if result.sha256 != digest or result.size_bytes != path.stat().st_size:
            raise ValueError('Isaac Sim asset upload receipt does not match source bytes')
        return document(result)

    def _shared_download(self, job, item, target, partial, expected, stop):
        if (target.exists() or not expected or item.size_bytes < 16 * 1024 * 1024
                or not re.fullmatch('[a-f0-9]{32}', job.job_id)
                or Path(item.name).name != item.name):
            return False
        for root in self.shared_download_roots:
            source = root / job.job_id / item.name
            if source.resolve() != source or not source.is_file():
                continue
            try:
                stream = source.open('rb')
            except FileNotFoundError:
                continue
            with stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != item.size_bytes:
                    continue
                digest = hashlib.sha256()
                with partial.open('wb') as out:
                    while block := stream.read(4 * 1024 * 1024):
                        if stop is not None and stop.is_set():
                            raise RunCancelled('Isaac Sim shared download paused')
                        digest.update(block)
                        out.write(block)
                    out.flush()
                    os.fsync(out.fileno())
                if digest.hexdigest() != expected:
                    partial.unlink()
                    continue
                partial.replace(target)
                return True
        return False

    def _download_file(self, job, item, target, partial, stop):
        """Reconnect read-only streams at their committed local offset."""
        deadline = time.monotonic() + self.job_timeout
        delay = .25
        while not target.exists():
            if stop is not None and stop.is_set():
                raise RunCancelled('Isaac Sim download paused; partial bytes retained')
            offset = partial.stat().st_size if partial.exists() else 0
            if offset > item.size_bytes:
                raise ValueError('Partial artifact exceeds its immutable manifest size')
            request = rpc.DownloadArtifactRequest(
                job_id=job.job_id, artifact_id=item.artifact_id, offset=offset,
                chunk_bytes=min(self.chunk_bytes, 1024 * 1024))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Isaac Sim artifact download deadline expired; partial bytes retained')
            stream_budget = max(self.timeout, 30. + (item.size_bytes - offset) / (256 * 1024))
            stream = self.call('DownloadArtifact', request, timeout=min(remaining, stream_budget))
            try:
                with partial.open('ab') as output:
                    for block in stream:
                        if stop is not None and stop.is_set():
                            raise RunCancelled('Isaac Sim download paused; partial bytes retained')
                        if block.offset != offset or offset + len(block.data) > item.size_bytes:
                            raise ValueError('Isaac Sim artifact stream has an invalid offset/size')
                        offset += output.write(block.data)
                    output.flush()
                    os.fsync(output.fileno())
                if offset != item.size_bytes:
                    raise ValueError('Isaac Sim artifact stream ended before its manifest size')
                partial.replace(target)
            except grpc.RpcError as error:
                if error.code() not in TRANSIENT:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 2)
            finally:
                stream.cancel()

    # Validate immutable artifact manifests, verifying identity, stream offsets, and digests item-by-item, and save download receipts.
    def _download(self, job, directory, *, stop=None):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        manifest = document(job)
        manifest_path = directory / 'job.json'
        if manifest_path.exists():
            previous = json.loads(manifest_path.read_text())
            if (previous.get('job_id'), previous.get('artifacts')) != (job.job_id, manifest['artifacts']):
                raise ValueError('Immutable Isaac Sim artifact manifest changed')
        write_json(manifest_path, manifest)
        expected = self.artifact_checksums(job, required=False) if self.shared_download_roots else {}
        receipt_path = directory / 'files.json'
        prior_files = {}
        if receipt_path.is_file():
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            if receipt.get('job_id') == job.job_id:
                prior_files = {row['artifact_id']: row for row in receipt['files']}
        def fetch(item, name, target, partial_path):
            target.parent.mkdir(parents=True, exist_ok=True)
            cached = target.is_file()
            started = time.monotonic()
            shared = self._shared_download(job, item, target, partial_path, expected.get(item.artifact_id), stop)
            if not shared:
                self._download_file(job, item, target, partial_path, stop)
            if target.stat().st_size != item.size_bytes:
                raise ValueError('Downloaded Isaac Sim artifact size changed')
            if shared:
                digest = expected[item.artifact_id]
            else:
                with target.open('rb') as stream:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                if expected.get(item.artifact_id, digest) != digest:
                    target.unlink()
                    raise ValueError('Downloaded Isaac artifact disagrees with its transport manifest')
            record = {'artifact_id': item.artifact_id, 'name': name, 'source_path': str(target),
                    'size_bytes': item.size_bytes, 'sha256': digest, 'media_type': item.media_type}
            previous_file = prior_files.get(item.artifact_id, {})
            if cached and all(previous_file.get(key) == value for key, value in record.items()):
                return previous_file
            return {**record, 'transport': 'shared' if shared else 'grpc_or_cached',
                    'seconds': time.monotonic() - started}
        files = download_manifest_files(directory, ((item, item.name) for item in job.artifacts), fetch)
        write_json(directory / 'files.json', {'job_id': job.job_id, 'files': files})
        return files
