"""Dispatch workspace operations and record their artifacts."""
import logging
from pathlib import Path

from service_access.access_scope import current_access
from capabilities.data_acquisition.evidence import import_evidence
from capabilities.data_acquisition.run_collector import collect
from capabilities.task_catalog.benchmark import catalog, overview
from storage.artifacts import write_json as write
from service_access.model_inference import annotation
from storage.workspace_jobs import WorkspaceJobs


class Runtime(WorkspaceJobs):
    # Directly handle overview and template catalog queries, delegating other requests to the workspace operation runtime.
    def call(self, tool, args):
        if tool == "catalog":
            section = args.get('section', 'overview')
            if section == 'templates':
                result = catalog({'limit': 10, **args})
                return {'templates': result['items'], 'total': result['total'],
                        'next_offset': result['next_offset'], 'source': result['source']}
            if section != 'overview':
                raise ValueError('section must be overview or templates')
            return overview()
        return super().call(tool, args)

    def _call(self, tool, args):
        if tool == 'observe_retained_views':
            from capabilities.isaac_sim.capture_receipts import observe_retained_batch
            from capabilities.scene_library.acceptance import bind_scene_access
            from pipelines.scene_production.service import create_store

            def store():
                service = create_store(self.config['artifacts'], self.config.get('harness'), self.config.get('database_url'))
                return bind_scene_access(service, self.config)

            return observe_retained_batch(store, self.root, args['operation_id'], self.config)
        result = super()._call(tool, args)
        if tool == 'pipeline_plan':
            return self._start_approved_production(result)
        return result

    def _start_approved_production(self, result):
        """Start the managed runner at the first automatic approval of a workbench request."""
        access = current_access()
        context = self.dsh_context
        settings = context.get('production_request_settings', {})
        revision = result.get('review_revision') or {}
        review = result.get('stage_review') or {}
        plan = result.get('plan')
        if (access is None or access.parent_session_id or access.scope.session_id != context.get('session_id')
                or context.get('production_request_action') != 'new'
                or settings.get('execution_mode') != 'production'
                or result.get('state') != 'planned'
                or result.get('production_contract') != 'benchforge.production-stages/v1'
                or revision.get('kind') != 'new_task'
                or revision.get('user_request_seq') != context.get('production_request_seq')
                or not plan or Path(plan) != Path(result['artifact_dir']) / 'plan.json'
                or review.get('stage') != 'S1' or review.get('state') != 'elapsed'
                or review.get('continuation_mode') != 'automatic' or review.get('can_continue') is not True):
            return result
        request = {'plan': plan}
        try:
            # The normal runner rechecks the active plan and acquires its stable
            # run lock. Use the same operation ledger as a direct execution call.
            execution = super()._call('pipeline_run', request)
        except (ValueError, OSError, RuntimeError) as error:
            logging.getLogger(__name__).exception('Automatic S1 handoff failed for %s', plan)
            return {**result, 'runner_start': {'state': 'start_failed', 'error': str(error), 'resume': request},
                    'next': 'S1 passed. Read the runner startup failure and resume the same approved plan '
                            'using benchforge_pipeline_run with runner_start.resume.'}
        receipt = {key: execution[key] for key in ('operation_id', 'artifact_dir', 'run', 'state',
                   'stage', 'stage_review', 'next', 'executor_active') if key in execution}
        if 'stage' not in receipt:
            pending = next((row for row in execution.get('steps', {}).values()
                            if row.get('state') != 'completed'), {})
            stage = (pending.get('result') or {}).get('stage')
            if stage in ('S2', 'S3', 'S4', 'S5'):
                receipt['stage'] = stage
        receipt['resume'] = {**request, **({'run': execution['run']} if execution.get('run') else {})}
        return {**result, 'runner_start': receipt,
                'next': 'S1 passed and BenchForge invoked the formal runner. Read runner_start for the '
                        'current execution state and next step. Use runner_start.resume to continue '
                        'the same run with benchforge_pipeline_run when work or bindings are ready.'}

    # Dispatch collection, set building, evaluation, and model calls based on tool type, saving results in the current operation directory.
    def execute(self, tool, args, directory):
        from server.operations import OPERATIONS
        tool = {'build': 'import_dataset', 'evaluate': 'evaluate_imported'}.get(tool, tool)
        if tool in OPERATIONS:
            return OPERATIONS[tool](args, directory, self.config)
        if tool == "plan":
            write(directory / "brief.json", args)
            return {"brief": str(directory / "brief.json"), "next": "Choose sources and import evidence with import_dataset. Formal production uses pipeline_plan and pipeline_run."}
        if tool == "model_infer":
            return annotation(args, self.config)
        if tool in ("habitat", "libero", "carla"):
            return collect(tool, args, directory, self.config, self.root)
        if tool == "evidence":
            return import_evidence(args, directory)
        raise ValueError(f"Unknown capability: {tool}")
