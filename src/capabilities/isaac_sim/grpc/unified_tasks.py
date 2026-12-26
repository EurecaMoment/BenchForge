"""Durable request identity and restart recovery above the public SimulationService."""
from __future__ import annotations

import json
from pathlib import Path
import re

from capabilities.isaac_sim.grpc.receipts import receipt_lock, request_id, submit_frozen_request
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL, TRANSIENT, document, job_state
from storage.files import write_json


class DurableJobs:
    # Bind remote client, receipt directory, cancellation signal, and status callbacks.
    def __init__(self, client, directory, namespace, *, stop=None, on_status=lambda job: None):
        self.client, self.directory, self.namespace = client, Path(directory), namespace
        self.stop, self.on_status = stop, on_status

    # Freeze request identity and content, reusing or submitting remote tasks within a receipt lock.
    def submit(self, key, simulation):
        if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,159}', key):
            raise ValueError('Invalid Isaac Sim receipt key')
        directory = self.directory / key
        identity = request_id(self.namespace, key)
        frozen = {'protocol': PROTOCOL, 'endpoint': self.client.endpoint,
                  'request_id': identity, 'simulation': simulation}
        with receipt_lock(directory):
            file = directory / 'request.json'
            if file.exists() and json.loads(file.read_text()) != frozen:
                raise ValueError('Isaac Sim request changed; preserve its receipt and submit a new identity')
            if not file.exists():
                write_json(file, frozen)
            receipt = directory / 'receipt.json'
            if receipt.exists():
                previous = json.loads(receipt.read_text())
                job = self.client.get(previous['id'])
            else:
                handle = submit_frozen_request(lambda: self.client.submit(simulation, identity),
                    stop=self.stop, timeout=self.client.timeout, transient=TRANSIENT)
                write_json(receipt, document(handle))
                job = self.client.get(handle.id)
            write_json(receipt, document(job))
        return job

    # Wait for remote task terminal states, persisting receipts upon status or progress changes.
    def wait(self, key, job, *, timeout=None):
        previous = None
        # Update receipts and notify upper layers only when task ID, status, phase, or frame progress changes.
        def changed(current):
            nonlocal previous
            stamp = (current.id, job_state(current), current.phase,
                     current.frames_done, current.frames_total)
            if stamp != previous:
                write_json(self.directory / key / 'receipt.json', document(current))
                self.on_status(current)
                previous = stamp
        return self.client.wait(job, stop=self.stop, on_status=changed, timeout=timeout)

    # Submit and wait for a persistent task, returning the native task and JSON result.
    def run(self, key, simulation):
        job = self.wait(key, self.submit(key, simulation))
        return job, document(job)

    # Download artifacts of completed tasks to the independent directory of the corresponding receipt.
    def download(self, key, job):
        return self.client.download(job, self.directory / key / 'artifacts', stop=self.stop)
