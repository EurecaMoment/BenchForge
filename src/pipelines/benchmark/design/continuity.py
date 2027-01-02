"""Plan revision boundary after production start; execution fixes cannot implicitly replace ongoing tasks."""
from pathlib import Path

from capabilities.benchmark_design.stages import stage_of
from storage.pipeline_queries import latest_production_execution


def execution_repair_receipt(workspace, session, active, previous, revision, *, user_edit=False, user_request=False):
    """Return the original production repair entry before activating the plan; actual user edits and unstarted plans remain unaffected."""
    if not session or not active or user_edit or revision['kind'] == 'execution_repair':
        return None
    key = previous.get('stage_review_key') or active['plan']
    execution = latest_production_execution(workspace, session, plan_key=key)
    if not execution or execution['state'].get('state') == 'completed':
        return None
    state = execution['state']
    # A genuine new production message can leave a settled incomplete
    # earlier run for later recovery. Implicit plan changes and active
    # executions still require the existing repair path.
    settled = {'needs_evidence', 'needs_input', 'check_failed', 'failed', 'paused'}
    if user_request and state.get('state') in settled and not state.get('executor_active'):
        revision.update(previous_run_id=execution['run_id'], previous_run=execution.get('run', ''),
                        previous_run_state=state['state'])
        return None
    steps = state.get('steps', {})
    if not steps:
        return None  # Only S1 waiting records that have not yet started production allow for normal plan revision.
    step = next((row for row in execution['steps'] if steps.get(row['id'], {}).get('state') != 'completed'), None)
    stage = stage_of(step) if step else state.get('stage_review', {}).get('stage', 'S5')
    same_lineage = key == execution.get('plan_key')
    if not same_lineage:
        stage = 'S2'  # Historical executions belong to the old contract; their downstream completion status cannot be applied to the current plan.
    run = execution.get('run', '') if same_lineage else str(Path(key).parent / 'pipeline_run')
    next_step = ('Fix the scene program, assets, or evidence for the current stage; do not use new_task or rewrite S1 to eliminate execution errors.'
                 'After the scene passes real acceptance, use benchforge_pipeline_run(plan=plan, run=run,'
                 'bindings={scene_sources:[{task_id,revision}]}) to resume; submit S3 evidence via bindings.evidence.'
                 'Edit and apply the plan via the workbench only when the user actually changes requirements; independent production requires the user to select ’New Production’ in the workbench and submit.')
    if stage == 'S2' and any('.relations.' in field for field in revision['changed_fields']):
        next_step = ('First use benchforge_scene_preflight(scene_program_path=...) to check existing scene drafts. If the scene is executable and current review allows it,'
                     'Use benchforge_capture(scene_program_path=...) to view the actual image. Native relationships must still be accepted according to the current brief.'
                     'If relations in the brief must be changed, use the current plan’s workbench edit and apply flow, then continue based on review receipts.')
    return {'state': 'needs_execution_repair', 'stage': stage or 'S2', 'plan': active['plan'],
            'run': run, 'previous_run': execution.get('run', ''),
            'completed': sum(row.get('state') == 'completed' for row in steps.values()) if same_lineage else 0,
            'total_steps': len(previous.get('steps', [])),
            'production_contract': previous.get('production_contract'),
            'review_revision': {**revision, 'applied': False},
            'error': 'Existing production is incomplete; this plan replacement is not applied, leaving the original plan and review unchanged.',
            'next': next_step,
            'resume': {'tool': 'benchforge_pipeline_run',
                       'arguments': {'plan': active['plan'], **({'run': run} if run else {})}}}
