"""Durable request identity and restart recovery for retained tasks on SimulationService."""
from __future__ import annotations

import json
from pathlib import Path
import re

from capabilities.isaac_sim.grpc.receipts import receipt_lock, request_id, submit_frozen_request, retained_observation_timeout
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL, document, TRANSIENT, ObservationWindowExpired
from storage.files import write_json
from service_access.request_context import check_cancelled


class DurableTasks:
    # Bind remote client, receipt directory, cancellation signal, and status callbacks.
    def __init__(self, client, directory, namespace, *, stop=None, on_status=lambda job: None):
        self.client, self.directory, self.namespace = client, Path(directory), namespace
        self.stop, self.on_status = stop, on_status

    # Freeze request identity and content, reusing or submitting remote tasks within a receipt lock.
    def submit(self, key, payload, *, feature=False, placement=None):
        if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}', key):
            raise ValueError('Invalid Isaac Sim receipt key')
        directory = self.directory / key
        identity = request_id(self.namespace, key)
        frozen = {'protocol': PROTOCOL, 'endpoint': self.client.endpoint,
                  'request_id': identity, 'feature': feature, 'payload': payload}
        submit_options = {'feature': feature}
        if placement is not None:
            frozen['placement'] = placement
            submit_options['placement'] = placement
        with receipt_lock(directory):
            file = directory / 'request.json'
            if file.exists():
                saved = json.loads(file.read_text())
                # Historical requests used the same native payload and stable request ID.
                if saved.get('protocol') == 'a100sim.v1.Simulator':
                    saved['protocol'] = PROTOCOL
                if saved != frozen:
                    raise ValueError('Isaac Sim request changed; preserve its receipt and submit a new identity')
            else:
                write_json(file, frozen)
            receipt = directory / 'receipt.json'
            if receipt.exists():
                previous = json.loads(receipt.read_text())
                job = self.client.get(previous['job_id'])
                if job.job_id != previous['job_id'] or job.request_id != identity:
                    raise ValueError('Isaac Sim returned another job or request identity')
                if retained_observation_timeout(document(job)):
                    # The gateway resumes observation of its existing worker
                    # receipt using this exact frozen request identity.
                    check_cancelled(self.stop, 'retained Isaac Sim observation')
                    job = self.client.submit(payload, identity, **submit_options)
                    if job.job_id != previous['job_id']:
                        raise ValueError('Isaac Sim replaced rather than resumed the retained job')
            else:
                job = submit_frozen_request(lambda: self.client.submit(payload, identity, **submit_options),
                    stop=self.stop, timeout=self.client.timeout, transient=TRANSIENT)
            if job.request_id != identity:
                raise ValueError('Isaac Sim returned another request identity')
            write_json(receipt, document(job))
        return job

    # Wait for remote task terminal states, persisting receipts upon version or status changes.
    def wait(self, key, job, *, timeout=None):
        previous = None
        # Update receipts and notify upper layers only when task ID, revision, or status changes.
        def changed(current):
            nonlocal previous
            stamp = (current.job_id, current.revision, current.state)
            if stamp != previous:
                write_json(self.directory / key / 'receipt.json', document(current))
                self.on_status(current)
                previous = stamp
        while True:
            try:
                return self.client.wait(job, stop=self.stop, on_status=changed, timeout=timeout)
            except ObservationWindowExpired:
                if timeout is not None:
                    raise
                # A retained render can outlive an observation window. Continue
                # observing its original job, preserving the request and budget.
                current = self.client.get(job.job_id)
                if current.request_id != job.request_id:
                    raise ValueError('Isaac Sim returned another request identity while resuming')
                job = current

    # Submit and wait for a persistent task, returning the native task and JSON result.
    def run(self, key, payload, *, feature=False, placement=None):
        job = self.wait(key, self.submit(key, payload, feature=feature, placement=placement))
        return job, document(job)['result']

    # Encapsulate extended operations and parameters into persistent task execution.
    def extension(self, key, operation, arguments, *, placement=None):
        return self.run(key, {'extension': {'operation': operation, 'arguments': arguments}},
                        placement=placement)

    # Download artifacts of completed tasks to the independent directory of the corresponding receipt.
    def download(self, key, job):
        return self.client.download(job, self.directory / key / 'artifacts', stop=self.stop)
