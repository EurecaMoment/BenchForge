"""File-based plan transport for native sessions retaining an older tool schema."""
import argparse
import json
import re
import sys


from storage.artifacts import read_json as read
from server.operations_runtime import Runtime
from pipelines.benchmark.design.plan_input import resolve_request
from pipelines.benchmark.design.plan_versions import current
from pipelines.reviews.service import review
from server.database_scope import command_database

# Validate session and request plan ownership, idempotently apply user edits, and generate a new production plan receipt.
def submit(workspace, session, request_path):
    if not re.fullmatch(r'[\w-]{1,160}', session):
        raise ValueError('A valid native session is required')
    source, _ = resolve_request({'request_path': request_path}, workspace)
    active = current(workspace, session)
    if source.get('applies_edit') and not active:
        raise ValueError('The edited plan does not belong to this native session')
    if active and not active['pending'] and source.get('applies_edit'):
        applied = read(active['plan'])
        if applied.get('applies_edit') == source['applies_edit']:
            fields = ('objective', 'pipeline_id', 'assessment', 'selections', 'inputs', 'steps', 'user_markdown')
            if any(source.get(key) != applied.get(key) for key in fields):
                raise ValueError('This edit has already been applied; save a new revision before changing its request')
            return {'state': 'already_applied', 'plan': active['plan'],
                    'stage_review': review(workspace, session)}
        raise ValueError('This edit is no longer the current production plan')
    runtime = Runtime(workspace)
    runtime.dsh_context = {'session_id': session, 'call_id': 'native-file-plan-request'}
    try:
        return runtime.call('pipeline_plan', {'request_path': request_path})
    finally:
        runtime.close()


# Read the command-line plan request in UTF-8, commit in the correct database context, and output structured results or errors.
def main():
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--config')
    parser.add_argument('--session', required=True)
    parser.add_argument('--request', required=True)
    args = parser.parse_args()
    try:
        with command_database(args.config):
            print(json.dumps(submit(args.workspace, args.session, args.request), ensure_ascii=False))
    except (ValueError, KeyError, TypeError) as error:
        print(json.dumps({'error': str(error), 'status_code': 400}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
