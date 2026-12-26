"""Cross-process ownership of one native request or artifact receipt."""
import hashlib
import json
import time

import grpc

from service_access.request_context import RunCancelled
from pathlib import Path
from storage.file_lock import file_lock
from storage.files import write_json


# Serialize receipt read/write operations for the same directory across processes without blocking independent scene execution.
def receipt_lock(directory):
    """Serialize one receipt across subprocesses, not independent scenes."""
    return file_lock(Path(directory) / '.lock')


def request_id(namespace, key):
    """Retain the stable identity of a request across transports and restarts."""
    return 'benchforge-' + hashlib.sha256((namespace + '\0' + key).encode()).hexdigest()


def retained_observation_timeout(receipt):
    """Recognize the gateway's explicit receipt that execution is still retained."""
    failure = receipt.get('failure') or {}
    return (receipt.get('state') == 'FAILED' and failure.get('code') == 'DEADLINE_EXCEEDED'
            and 'accepted work is still retained' in failure.get('message', ''))


def refresh_receipt(path, observed):
    """Advance a private receipt without regressing a terminal or newer revision."""
    with receipt_lock(path.parent):
        saved = json.loads(path.read_bytes())
        identity = ('job_id', 'request_id')
        if (any(saved[key] != observed[key] for key in identity)
                or saved.get('operation', observed['operation']) != observed['operation']):
            raise ValueError('Native receipt identity changed: ' + saved['job_id'])
        if int(saved.get('revision', 0)) <= int(observed.get('revision', 0)):
            if saved != observed:
                write_json(path, observed)
            return observed
        return saved


def job_summary(job):
    """Return model-visible status without native results or decoded sensor arrays."""
    result = job.get('result') or {}
    failure = job.get('failure') or {}
    return {
        'job_id': job['job_id'], 'state': job['state'], 'revision': job['revision'],
        'operation': job['operation'],
        **({'physics_tick': result['physics_tick']} if 'physics_tick' in result else {}),
        **({'failure': {'code': failure.get('code', ''), 'message': failure.get('message', '')[:500]}}
           if failure.get('code') or failure.get('message') else {}),
    }


def submit_frozen_request(submit, *, stop, timeout, transient):
    """Only replay transient submissions with the caller's frozen request ID."""
    deadline = time.monotonic() + timeout
    while True:
        if stop is not None and stop.is_set():
            raise RunCancelled('Isaac Sim request retained before submission')
        try:
            return submit()
        except grpc.RpcError as error:
            if error.code() not in transient or time.monotonic() >= deadline:
                raise
            time.sleep(.25)
