"""Exercise a failed, service-owned read-only native operation before recovery."""

import json
from pathlib import Path

from capabilities.isaac_sim.grpc.tasks import DurableTasks
from capabilities.isaac_sim.grpc.unified_transport import document
from storage.file_lock import file_lock
from storage.files import write_json


class RecoveryInputMissing(ValueError):
    """The service cannot safely replay an operation without its frozen inputs."""


def probe_failed_capture(client, directory, receipt_file, failed_job, *, backoff_seconds=90):
    """Run the same capture or export once per backoff and return its live receipt.

    The caller verifies the successful artifact contract before unlocking a job.
    """
    import time

    directory = Path(directory)
    receipt_file = Path(receipt_file)
    request_file = receipt_file.parent / 'request.json'
    missing = [str(path) for path in (receipt_file, request_file) if not path.is_file()]
    if missing:
        raise RecoveryInputMissing(
            'Native recovery is waiting for the service to restore the original frozen job inputs: '
            + ', '.join(missing))
    try:
        original = json.loads(receipt_file.read_bytes())
        request = json.loads(request_file.read_bytes())
    except (OSError, ValueError) as error:
        raise RecoveryInputMissing(
            'Native recovery cannot read the frozen receipt and request in '
            + str(receipt_file.parent) + '. Restore these service-owned job records.') from error
    payload = request.get('payload') if isinstance(request, dict) else None
    extension = payload.get('extension') if isinstance(payload, dict) else None
    arguments = extension.get('arguments') if isinstance(extension, dict) else None
    if (not isinstance(original, dict) or not isinstance(extension, dict)
            or extension.get('operation') not in {'scene.capture', 'scene.export'}
            or request.get('feature') is True or request.get('endpoint') != client.endpoint
            or original.get('job_id') != failed_job
            or not isinstance(original.get('request_id'), str) or not original['request_id']
            or original['request_id'] != request.get('request_id')
            or not isinstance(arguments, dict) or not arguments.get('session_id')):
        raise ValueError('Recovery probe requires the original service-owned capture or export request')
    probes = directory / 'isaac_sim' / 'service_recovery'
    checkpoint = probes / (failed_job + '.json')
    with file_lock(checkpoint.with_suffix('.lock')):
        saved = json.loads(checkpoint.read_bytes()) if checkpoint.is_file() else {}
        attempt = saved.get('attempt', 0)
        if saved.get('job_id'):
            job = document(client.get(saved['job_id']))
            if job.get('request_id') != saved['request_id']:
                raise ValueError('Recovery probe receipt has a different request ID')
            if job['state'] == 'SUCCEEDED':
                return job
            if job['state'] not in {'FAILED', 'CANCELLED', 'INTERRUPTED'}:
                raise ValueError('Waiting for the native recovery probe to finish')
            if time.time() < saved['submitted_at'] + backoff_seconds:
                raise ValueError('The native recovery probe is in backoff')
            attempt += 1
        tasks = DurableTasks(client, probes / failed_job, original['request_id'])
        job = document(tasks.submit('attempt-' + str(attempt), request['payload'],
                                    placement=request.get('placement')))
        write_json(checkpoint, {'attempt': attempt, 'request_id': job['request_id'],
                                'job_id': job['job_id'], 'submitted_at': time.time()})
        if job['state'] == 'SUCCEEDED':
            return job
        raise ValueError('Waiting for a successful native recovery probe')
