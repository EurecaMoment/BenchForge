"""The isaacsim_rpc.v1 SimulationService protocol.

No simulator runtime or shared filesystem is required. Jobs run on the remote
service reached through the configured endpoint (an SSH tunnel in production);
artifacts are streamed back, verified and published locally.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from functools import partial
import hashlib
import os
from pathlib import Path
import time

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import MessageToDict, ParseDict

from capabilities.isaac_sim.grpc import simulation_pb2 as pb
from capabilities.isaac_sim.grpc.receipts import receipt_lock
from capabilities.isaac_sim.grpc.simulation_pb2_grpc import SimulationServiceStub
from service_access.configuration import isaac_config, isaac_endpoint, isaac_unified_settings
from service_access.request_context import RunCancelled
from storage.files import safe_path, write_json


PROTOCOL = 'isaacsim_rpc.v1.SimulationService'
TERMINAL = {'succeeded', 'failed', 'cancelled', 'interrupted'}
TRANSIENT = {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED,
             grpc.StatusCode.RESOURCE_EXHAUSTED}
_DOWNLOAD_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix='isaac-artifact')


def download_manifest_files(directory, entries, fetch):
    """Validate all destinations before overlapping independent manifest transfers."""
    items, identities = [], set()
    targets = {(directory / name).resolve() for name in ('job.json', 'files.json', '.lock')}
    parents = set()
    for item, name in entries:
        if not item.artifact_id or item.artifact_id in identities:
            raise ValueError('Duplicate or empty Isaac Sim artifact identity')
        identities.add(item.artifact_id)
        target = safe_path(safe_path(directory, item.artifact_id), name)
        partial_path = safe_path(target.parent, '.' + target.name + '.partial')
        paths = {target, partial_path}
        if paths & targets or paths & parents or targets.intersection(target.parents):
            raise ValueError('Isaac Sim manifest paths overlap')
        targets.update(paths)
        parents.update(target.parents)
        items.append((item, name, target, partial_path))
    files = []
    for offset in range(0, len(items), 4):
        futures = [_DOWNLOAD_POOL.submit(fetch, *args) for args in items[offset:offset + 4]]
        # Drain this group before the caller releases the cross-process receipt lock.
        wait(futures)
        files.extend(future.result() for future in futures)
    return files


# Preserve protocol field names and default values when converting to JSON, normalizing negative zero for host compatibility.
def document(message):
    """Preserve protocol names and defaults; DSH JSON also requires positive zero."""
    # Recursively clean dictionaries and arrays, normalizing floating-point zeros to positive zero.
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return 0 if isinstance(value, float) and value == 0 else value
    return clean(MessageToDict(message, preserving_proto_field_name=True,
                              always_print_fields_with_no_presence=True))


# Status strings are case-insensitive, compatible with upstream enum outputs.
def job_state(job):
    return (job.state or '').strip().lower()


class ObservationWindowExpired(TimeoutError):
    """The local polling window expired while the server still owned the job."""


class RemoteJobFailed(RuntimeError):
    # Preserve the complete receipt for remote tasks, and write status and errors into exceptions.
    def __init__(self, job):
        self.job = document(job)
        super().__init__(f"Isaac Sim job {job.id} {job_state(job)}: {job.error}")


# Adaptive polling interval: start dense then sparse to avoid high-frequency queries for long tasks.
def poll_interval(elapsed):
    if elapsed < 10:
        return .5
    if elapsed < 60:
        return 2.
    return 5.


class SimulationClient:
    """A shared thread-safe channel; each independent scene owns its own request IDs."""

    # Establish a gRPC connection with authentication and optional TLS from service configuration, setting request and task timeouts.
    def __init__(self, config):
        settings = isaac_unified_settings(isaac_config(config))
        connection = settings.get('grpc', {})
        self.endpoint = isaac_endpoint(connection)
        self.timeout = connection.get('timeout_seconds', 60)
        self.job_timeout = settings.get('capture_timeout_seconds', 1800)
        artifacts = settings.get('artifacts', {})
        self.shared_download_roots = tuple(Path(x) for x in artifacts.get('shared_download_roots', ()))
        self.shared_upload_root = Path(artifacts['shared_upload_root']) if artifacts.get('shared_upload_root') else None
        self.chunk_bytes = int(artifacts.get('chunk_bytes', 2 * 1024 * 1024))
        token_name = connection.get('token_env')
        token = os.environ.get(token_name, '') if token_name else ''
        if token_name and not token:
            raise ValueError(f'Isaac Sim token environment variable is unset: {token_name}')
        self.metadata = (('authorization', 'Bearer ' + token),) if token else ()
        certificate = connection.get('tls_ca_file')
        options = [('grpc.max_receive_message_length', 64 * 1024 * 1024),
                   ('grpc.enable_http_proxy', 0)]
        if certificate:
            credentials = grpc.ssl_channel_credentials(Path(certificate).read_bytes())
            self.channel = grpc.secure_channel(self.endpoint, credentials, options=options)
        else:
            self.channel = grpc.insecure_channel(self.endpoint, options=options)
        self.stub = SimulationServiceStub(self.channel)

    # Close gRPC connection to remote simulation service.
    def close(self):
        self.channel.close()

    # Call the specified gRPC method with unified authentication metadata and timeout.
    def call(self, method, request=None, *, timeout=None):
        if request is None:
            request = Empty()
        return getattr(self.stub, method)(request, timeout=timeout or self.timeout,
                                         metadata=self.metadata)

    # Read service health status and contract version.
    def health(self):
        return self.call('Health', pb.HealthRequest())

    # Idempotently submits simulation requests, returning task handles.
    def submit(self, simulation, request_id):
        message = pb.SubmitJobRequest(request_id=request_id)
        if isinstance(simulation, pb.SimulateRequest):
            message.simulation.CopyFrom(simulation)
        else:
            ParseDict(simulation, message.simulation)
        return self.call('SubmitJob', message)

    # Read the latest status and artifact manifest of remote tasks by task identifier.
    def get(self, job_id):
        return self.call('GetJob', pb.GetJobRequest(job_id=job_id))

    # Request task cancellation from the service, which determines whether queued or running tasks can be canceled.
    def cancel(self, job_id):
        return self.call('CancelJob', pb.GetJobRequest(job_id=job_id))

    # Confirm artifacts have been locally validated and persisted, allowing server-side disk reclamation.
    def ack(self, job_id, *, timeout=None):
        return self.call('AckJob', pb.AckJobRequest(job_id=job_id), timeout=timeout)

    # Optional server-side push; polling remains the primary mechanism.
    def watch(self, job_id, *, timeout=None):
        return self.stub.WatchJob(pb.GetJobRequest(job_id=job_id),
                                  timeout=timeout or self.timeout, metadata=self.metadata)

    # Poll tasks until terminal state, timeout, or stop, distinguishing explicit cancellation from local observation stop.
    def wait(self, job, *, stop=None, on_status=lambda job: None, timeout=None):
        deadline = time.monotonic() + (self.job_timeout if timeout is None else timeout)
        started = time.monotonic()
        while True:
            on_status(job)
            if job_state(job) in TERMINAL:
                if job_state(job) != 'succeeded':
                    raise RemoteJobFailed(job)
                return job
            if stop is not None and stop.is_set():
                # Host shutdown/lease loss only disconnects observation. Explicit
                # run cancellation asks the service, without claiming a GPU abort.
                if getattr(stop, 'canceled', False):
                    try:
                        cancelled = self.cancel(job.id)
                        on_status(cancelled)
                    except grpc.RpcError as error:
                        if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
                            raise
                raise RunCancelled(f'Isaac Sim observation detached from {job.id}; receipt retained')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ObservationWindowExpired(f'Isaac Sim job {job.id} still exists; resume the retained receipt')
            time.sleep(min(poll_interval(time.monotonic() - started), remaining))
            try:
                job = self.get(job.id)
            except grpc.RpcError as error:
                if error.code() not in TRANSIENT:
                    raise

    # Download artifacts specified in the task manifest within the receipt lock, supporting checksum offsets and resumable transfers.
    def download(self, job, directory, *, stop=None):
        """Download manifest identities with checked offsets, resumable files and receipts."""
        with receipt_lock(directory):
            return self._download(job, directory, stop=stop)

    # Validate immutable artifact manifests, verifying identity, stream offsets, lengths, and digests item by item, and save download receipts.
    def _download(self, job, directory, *, stop=None):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        manifest = document(job)
        manifest_path = directory / 'job.json'
        if manifest_path.exists():
            import json
            previous = json.loads(manifest_path.read_text())
            if previous.get('id') != manifest.get('id') or previous.get('artifacts') != manifest.get('artifacts'):
                raise ValueError('Immutable Isaac Sim artifact manifest changed')
        write_json(manifest_path, manifest)
        if not job.artifacts:
            raise ValueError('Isaac Sim succeeded job has no artifact manifest')
        if any(not item.sha256 for item in job.artifacts):
            raise ValueError('Isaac Sim artifact manifest omitted sha256')
        entries = ((item, item.name or Path(item.relative_path).name) for item in job.artifacts)
        files = download_manifest_files(directory, entries, partial(self._download_one, job.id, stop=stop))
        write_json(directory / 'files.json', {'job_id': job.id, 'files': files})
        return files

    def _download_one(self, job_id, item, name, target, partial, stop):
        target.parent.mkdir(parents=True, exist_ok=True)
        size = int(item.size_bytes)
        if not target.exists():
            offset = partial.stat().st_size if partial.exists() else 0
            if offset > size:
                raise ValueError('Partial artifact exceeds its immutable manifest size')
            if offset < size:
                self._stream(job_id, item, partial, offset, stop=stop)
            elif size == 0:
                partial.touch()
            if partial.stat().st_size != size:
                raise ValueError('Isaac Sim artifact stream ended before its manifest size')
            with partial.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != item.sha256.lower():
                partial.unlink()
                raise ValueError('Isaac Sim artifact sha256 does not match its manifest')
            partial.replace(target)
        else:
            if target.stat().st_size != size:
                raise ValueError('Downloaded Isaac Sim artifact size changed')
            with target.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != item.sha256.lower():
                raise ValueError('Downloaded Isaac Sim artifact sha256 does not match its manifest')
        return {'artifact_id': item.artifact_id, 'name': name, 'relative_path': item.relative_path,
                'source_path': str(target), 'size_bytes': size, 'sha256': digest, 'media_type': item.media_type}

    # Stream individual artifacts to partial files, strictly validating block offsets against manifest lengths.
    def _stream(self, job_id, item, partial, offset, *, stop=None):
        size = int(item.size_bytes)
        stream = self.stub.DownloadArtifact(pb.DownloadArtifactRequest(
            job_id=job_id, artifact_id=item.artifact_id, offset=offset,
            chunk_bytes=self.chunk_bytes),
            timeout=max(self.timeout, 300), metadata=self.metadata)
        try:
            with partial.open('ab') as output:
                for block in stream:
                    if stop is not None and stop.is_set():
                        raise RunCancelled('Isaac Sim download paused; partial bytes retained')
                    if block.offset != offset or offset + len(block.data) > size:
                        raise ValueError('Isaac Sim artifact stream has an invalid offset/size')
                    offset += output.write(block.data)
                output.flush()
                os.fsync(output.fileno())
        finally:
            stream.cancel()
