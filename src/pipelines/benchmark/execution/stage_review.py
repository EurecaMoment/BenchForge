"""Expose the benchmark stages and review tool arguments."""
import time
from pathlib import Path

from pipelines.reviews.service import review
from capabilities.benchmark_design.stages import STAGES
from storage.operation_outputs import operation_workspace


# Handle tool-layer stage review requests; when enabled, compute identity from actual artifacts and invoke the unified review service.
def call(args, directory, config=None):
    workspace = str(operation_workspace(directory))
    session = args.get('_dsh_context',{}).get('session_id')
    action = args.get('action','status')
    options = {k:args[k] for k in ('stage','key','artifact','review_id','instruction') if k in args}
    if action == 'retry':
        current = review(workspace, session, review_id=args.get('review_id'))
        if current['state'] == 'check_failed' and current.get('stage') == 'S5':
            failures = (current.get('check_failure') or {}).get('failed_package_shards')
            artifact = (Path(workspace) / current['artifact']).resolve()
            run = artifact.parent.parent
            if (failures and run.is_relative_to(Path(workspace).resolve()) and current_review_matches(run, 'S5', artifact, current['key'])):
                from pipelines.benchmark.design.plan_versions import current as active_plan
                from pipelines.benchmark.execution.runner import run as resume_run

                active = active_plan(workspace, session)
                if active and not active['pending'] and read_plan_matches(run, active['plan']):
                    result = resume_run({'plan': active['plan'], 'run': str(run), '_workspace': workspace,
                                         '_dsh_context': args.get('_dsh_context', {})}, directory, config=config)
                    updated = result.get('stage_review')
                    if updated and updated['review_id'] == current['review_id']:
                        return updated
                    approved = review(workspace, session, review_id=current['review_id'])
                    return {**approved, 'recovery_state': result['state'],
                            'recovery_issue': result.get('issue') or result.get('error'),
                            'waiting_shards': result.get('waiting_shards'),
                            'next': result.get('next', approved['next'])}
        if current['state'] == 'check_failed' and current.get('stage') == 'S3':
            artifact = (Path(workspace) / current['artifact']).resolve()
            run = artifact.parent.parent
            if (run.is_relative_to(Path(workspace).resolve()) and current_review_matches(run, 'S3', artifact, current['key'])):
                from pipelines.benchmark.design.plan_versions import current as active_plan
                resume_run = __import__(
                    'pipelines.benchmark.execution.runner', fromlist=['run']
                ).run
                active = active_plan(workspace, session)
                if active and not active['pending'] and read_plan_matches(run, active['plan']):
                    bindings = {}
                    candidate = args.get('artifact')
                    if candidate and candidate != current['artifact']:
                        from service_access.access_scope import current_access, workspace_path
                        candidate = Path(workspace) / candidate
                        candidate = workspace_path(candidate) if current_access() else candidate.resolve(strict=True)
                        if not candidate.is_relative_to(Path(workspace).resolve()) or not candidate.is_file() or candidate.suffix.lower() != '.jsonl':
                            raise ValueError('S3 retry requires a candidate JSONL inside the current workspace')
                        bindings['evidence'] = str(candidate)
                    result = resume_run({'plan': active['plan'], 'run': str(run), '_workspace': workspace,
                                         'bindings': bindings, '_dsh_context': args.get('_dsh_context', {}), '_repair_s3_review': True},
                                        directory, config=config)
                    if result.get('stage_review', {}).get('review_id') == current['review_id']:
                        return result['stage_review']
                    failed = next((step.get('result', {}) for step in result.get('steps', {}).values()
                                   if step.get('result', {}).get('stage') == 'S3' and step.get('state') == 'needs_evidence'), {})
                    return {**review(workspace, session, review_id=current['review_id']),
                            'recovery_state': result['state'], 'recovery_issue': result.get('issue') or result.get('error'),
                            'issues': failed.get('issues', []), 'shortfall': failed.get('shortfall', {}),
                            'repair_progress': failed.get('repair_progress'),
                            'next': ('Repair the listed records in a new candidate JSONL. Retry this same S3 review '
                                     'with artifact set to that candidate.' if failed else result.get('next', current['next']))}
    if action == 'open' and options.get('stage') not in STAGES:
        raise ValueError('A completed stage, stable key and viewable artifact are required')
    if action == 'open':
        from pipelines.benchmark.design.plan_versions import current as active_plan
        from pipelines.benchmark.execution.review_artifacts import require_stage_artifact
        options['expected_plan'] = active_plan(workspace, session)
        options['key'] = require_stage_artifact(workspace, session, options['stage'], options.get('artifact', ''))
        current = review(workspace, session)
        if (current['state'] in ('waiting_user', 'paused', 'needs_input', 'check_failed')
                and (current.get('stage'), current.get('key')) != (options['stage'], options.get('key'))):
            raise ValueError('Resolve the current review before opening another stage')
    if action == 'continue':
        current = review(workspace, session, review_id=args.get('review_id'))
        if not current.get('can_continue'):
            if current.get('continuation_mode') == 'manual':
                raise ValueError('Only the user can continue a manual stage review. Use the workbench Continue control.')
            raise ValueError('Only the user can end a review early. Use the workbench user controls.')
        return current
    if action == 'instruction':
        raise ValueError('Review instructions come from the user through the workbench controls. Apply chat requests by saving a validated plan revision; do not invent a user instruction.')
    if action != 'wait':
        return review(workspace,session,action,**options)
    timeout = args.get('timeout_seconds',60)
    if type(timeout) not in (int,float) or not 0 <= timeout <= 300:
        raise ValueError('Wait timeout must be between 0 and 300 seconds')
    end = time.monotonic()+timeout
    while True:
        result = review(workspace,session,'status',review_id=args.get('review_id'))
        if (result['state'] != 'waiting_user' or result.get('continuation_mode') == 'manual'
                or time.monotonic() >= end):
            return result
        time.sleep(min(1,max(0,end-time.monotonic())))


def read_plan_matches(run, active_plan):
    from pipelines.benchmark.execution.documents import RunDocuments
    from storage.artifacts import read
    return RunDocuments(run).load('plan.json') == read(active_plan)


def current_review_matches(run, stage, artifact, key):
    from pipelines.benchmark.execution.documents import RunDocuments
    from pipelines.benchmark.execution.targeted_replay import stage_identity
    expected, filename = stage_identity(str(run), stage, RunDocuments(run).load('state.json', {}))
    return artifact == run / 'reviews' / filename and key == expected
