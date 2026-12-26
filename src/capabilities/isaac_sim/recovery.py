"""Explicit attempt recovery from native job receipts, never device liveness guesses."""
import json

from storage.files import safe_path, write_json
from capabilities.isaac_sim.grpc.receipts import retained_observation_timeout


RECOVERED_EXPORT_KEY = 'export-recovery'


def require_recovered_export(directory, job_directory):
    original = job_directory / 'export'
    recovery = job_directory / RECOVERED_EXPORT_KEY
    verified = json.loads((directory / 'isaac_sim/service_recovery/verified_receipt.json').read_text())
    failed = json.loads((original / 'receipt.json').read_text())
    recovered = json.loads((recovery / 'receipt.json').read_text())
    first = json.loads((original / 'request.json').read_text())
    second = json.loads((recovery / 'request.json').read_text())
    if (verified.get('schema') != 'benchforge.isaac-service-recovery/v1'
            or failed.get('state') != 'FAILED'
            or verified.get('failed_job_id') != failed.get('job_id')
            or recovered.get('state') != 'SUCCEEDED'
            or recovered != verified.get('verified_job')
            or first.get('payload') != second.get('payload')
            or first.get('endpoint') != second.get('endpoint')
            or recovered.get('request_id') != second.get('request_id')):
        raise ValueError('Retained capture recovery needs a verified replacement export of the original scene')


# Prepare collection revisions according to recovery mode, preserving old attempt history and handling retirement protocol migrations.
def published_export_directory(attempt):
    """Select the successful export that was used to publish this capture."""
    export = safe_path(attempt, 'jobs/export')
    recovered = safe_path(attempt, 'jobs/' + RECOVERED_EXPORT_KEY)
    if not (recovered / 'receipt.json').is_file():
        return export
    directory = attempt.parent.parent
    require_recovered_export(directory, attempt / 'jobs')
    report = json.loads(safe_path(directory, 'capture/report.json', must_exist=True).read_text())
    evidence = json.loads(safe_path(directory, 'capture/evidence.json', must_exist=True).read_text())
    receipt = json.loads(safe_path(recovered, 'receipt.json', must_exist=True).read_text())
    if (not report.get('token') or report['token'] != evidence.get('token')
            or receipt['job_id'] not in evidence.get('job_ids', [])):
        raise ValueError('Recovered export was not used in the published capture')
    return recovered


def prepare_retry(directory, unit, mode, *, retired_protocol=False, recover_export=False):
    if retired_protocol:
        if mode == 'resume':
            raise ValueError('The retired protocol cannot resume; retry with auto or restart')
        revision = unit['revision'] + 1
        program = json.loads((directory / 'program.json').read_text())
        target = directory.with_name(f'revision_{revision}') / 'program.json'
        if target.exists() and json.loads(target.read_text()) != program:
            raise ValueError('The next revision already contains another scene program')
        write_json(target, program)
        result = {**unit, 'revision': revision, 'capture_generation': 0,
                  'capture_recovery_mode': 'restart',
                  'capture_attempt_history': [*unit.get('capture_attempt_history', []),
                      {'revision': unit['revision'], 'recovery_mode': 'protocol_migration'}]}
        result.pop('capture_token', None)
        result.pop('capture_export_key', None)
        return result
    generation = unit.get('capture_generation', 0)
    job_directory = directory / 'isaac_sim' / f'attempt_{generation}' / 'jobs'
    receipts = list(job_directory.glob('*/receipt.json'))
    values = [json.loads(file.read_text()) for file in receipts]
    jobs = [(value.get('job_id') or value['id'], value.get('state', '').upper()) for value in values]
    reuse_export = mode in ('auto', 'resume') and (
        recover_export or unit.get('capture_export_key') == RECOVERED_EXPORT_KEY)
    if reuse_export:
        require_recovered_export(directory, job_directory)
    failed = any(state in ('FAILED', 'INTERRUPTED', 'CANCELLED')
                 for receipt, (_, state) in zip(receipts, jobs)
                 if not (reuse_export and receipt.parent.name == 'export')
                 and not retained_observation_timeout(json.loads(receipt.read_text())))
    chosen = ('restart' if failed else 'resume') if mode == 'auto' else mode
    if chosen == 'resume' and failed:
        raise ValueError('The native job is terminal; an explicit new attempt is required')
    if chosen == 'restart':
        active = [identity for identity, state in jobs if state in ('QUEUED', 'RUNNING', '')]
        if active:
            raise ValueError('Resume observation of retained native jobs before restarting: ' + ', '.join(active))
        generation += 1
    result = {**unit, 'capture_generation': generation, 'capture_recovery_mode': chosen,
              'capture_attempt_history': [*unit.get('capture_attempt_history', []),
                  {'generation': unit.get('capture_generation', 0), 'recovery_mode': chosen,
                   'jobs': [identity for identity, _ in jobs]}]}
    if chosen == 'resume' and reuse_export:
        result['capture_export_key'] = RECOVERED_EXPORT_KEY
    elif chosen == 'restart':
        result.pop('capture_export_key', None)
    return result
