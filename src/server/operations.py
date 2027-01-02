"""Harness-facing production capabilities."""
from capabilities.data_acquisition import preparation as data
from capabilities.literature import research
from capabilities.evaluation.benchmark import reports as evaluation
from capabilities.data_acquisition.capture_adapter import adapt_capture
from pipelines.catalog import catalog as pipeline_catalog
from pipelines.benchmark.design.planner import plan as pipeline_plan
from pipelines.benchmark.execution.runner import pipeline_run
from pipelines.benchmark.execution.runner import status as pipeline_status
from pipelines.benchmark.execution.artifact_graph import inspect as pipeline_artifacts
from pipelines.benchmark.execution.repair import repair_plan as pipeline_repair_plan
from capabilities.evaluation.benchmark.protocol_scores import evaluate as pipeline_evaluate
from pipelines.benchmark.execution.stage_review import call as stage_review

# Import Isaac Sim tool execution entry points on demand, allowing installations without native capture to avoid gRPC dependencies.
def isaac_sim(args, directory, config):
    def capture_store():
        from capabilities.scene_library.acceptance import bind_scene_access
        from pipelines.scene_production.service import create_store
        store = create_store(config['artifacts'], config.get('harness'), config.get('database_url'))
        return bind_scene_access(store, config)

    # Catalog-only/base installations do not need the optional gRPC dependencies.
    if (args.get('action') == 'invoke' and args.get('feature_id') in ('benchforge.prepare_scene_batch', 'benchforge.retry_scene_review_batch')):
        from server.prepared_scene_batch import prepare_scene_batch, retry_scene_review_batch
        from pipelines.scene_production.service import create_store
        from service_access.configuration import isaac_config
        from service_access.runtime_config import apply_runtime_environment, environment_value, load_service_config

        service_path = config.get('service_config') or environment_value('BENCHFORGE_SERVICE_CONFIG')
        if not service_path:
            raise ValueError('Reviewed scene batches require the trusted production service configuration')
        service = load_service_config(service_path, required_tokens=())
        # The CLI and HTTP service use the same operator policy, native
        # capture settings and scenario resource directories.
        apply_runtime_environment(service)
        store = create_store(service['artifacts'], service.get('harness'), service.get('database_url'),
                             capture_settings=isaac_config(service))
        if args['feature_id'] == 'benchforge.retry_scene_review_batch':
            return retry_scene_review_batch(store, args)
        return prepare_scene_batch(store, service, args)
    if (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.prepare_trajectory_batch'):
        from capabilities.scene_library.prepared_trajectory_batch import prepare_trajectory_batch
        return prepare_trajectory_batch(capture_store(), config, directory, args)
    if args.get('action') == 'collect_trajectory_batch':
        from capabilities.scene_library.trajectory_collection import collect_trajectory_batch
        return collect_trajectory_batch(capture_store(), config, args.get('request'))
    if (args.get('action') == 'collect_trajectories' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.collect_trajectories')):
        from capabilities.scene_library.trajectory_collection import collect_trajectories
        store = capture_store()
        request = args.get('request')
        if isinstance(request, dict) and 'routes' in request and 'validate_only' in request:
            from capabilities.scene_library.prepared_trajectory_batch import prepare_trajectory_batch

            return prepare_trajectory_batch(store, config, directory, args)
        if isinstance(request, dict) and set(request) in ({'navigation_batch'}, {'navigation_batch_path'}):
            from capabilities.scene_library.navigation_batch import collect_batch

            return collect_batch(store, config, directory, request.get('navigation_batch', request))
        if (isinstance(request, dict) and set(request) == {'validate_only', 'navigation_preview'}
                and request['validate_only'] is True and isinstance(request['navigation_preview'], dict)
                and 'batch_size' in request['navigation_preview']):
            from capabilities.scene_library.navigation_batch import preview_batch

            return preview_batch(store, config, directory, request['navigation_preview'])
        request_id = args.get('request_id')
        if isinstance(request, dict) and 'request_id' in request:
            request = dict(request)
            nested = request.pop('request_id')
            if request_id is not None and nested != request_id:
                raise ValueError('Conflicting trajectory request_id values. Use the original request_id once.')
            request_id = nested
        result = collect_trajectories(store, config, request, request_id)
        if 'navigation_plan' in result or 'navigation_source' in result:
            from capabilities.scene_library.navigation_evidence import publish_navigation

            return publish_navigation(store, directory, result)
        return result
    if (args.get('action') == 'sync_jobs' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.sync_jobs')):
        from capabilities.scene_library.registered_trajectory import sync_native_jobs
        return sync_native_jobs(capture_store(), config, args.get('request'))
    if (args.get('action') == 'register_trajectories' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.register_trajectories')):
        from capabilities.scene_library.registered_trajectory import register_native_trajectories
        return register_native_trajectories(capture_store(), config, args.get('request'))
    if (args.get('action') == 'register_trajectory' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.register_trajectory')):
        from server.scene_requests import register_trajectory_request
        return register_trajectory_request(capture_store(), config, args.get('request'))
    if (args.get('action') == 'capture_views' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.capture_views')):
        from uuid import NAMESPACE_URL, uuid5
        from capabilities.isaac_sim.retained_views import RetainedViewService
        from service_access.access_scope import current_access
        if current_access() is None:
            raise PermissionError('Retained capture requires the original conversation scope')
        batch_id = args.get('request_id')
        if batch_id is None:
            context = args.get('_dsh_context') or {}
            if not context.get('session_id') or not context.get('call_id'):
                raise ValueError('Supply a stable request_id for calls outside DSH')
            batch_id = 'dsh-' + uuid5(NAMESPACE_URL, context['session_id'] + ':' + context['call_id']).hex
        result = RetainedViewService(capture_store(), config).publish_views(
            args.get('request'), batch_id, directory, defer=True)
        return {'action': 'capture_views', **result}
    from capabilities.isaac_sim.tool_api import execute
    return execute(args, directory, config, capture_store=capture_store)

def import_dataset(args, directory, config):
    from capabilities.dataset_authoring.evidence_dataset import build

    result = build(args, directory)
    receipt = {'schema': 'benchforge.import/v2', 'source': 'external_import',
               'lineage_status': 'declared', 'purpose': 'offline_scoring',
               'items': result['collection']['items'], 'source_count': result['collection']['source_count'],
               'formal_release': False}
    return {**result, 'acceptance': 'external_import', 'import_receipt': receipt,
            'next': 'Imported material is available for offline scoring. Formal publication requires its source and template acceptance.'}


def evaluate_imported(args, directory, config):
    from capabilities.evaluation.benchmark.evidence_scores import evaluate

    return {**evaluate(args, directory), 'acceptance': 'external_import', 'purpose': 'offline_scoring'}


OPERATIONS={
 'import_dataset':import_dataset, 'evaluate_imported':evaluate_imported,
 'isaac_sim':isaac_sim,
 'stage_review':stage_review,
 'pipeline_catalog':pipeline_catalog,'pipeline_plan':pipeline_plan,
 'pipeline_run':pipeline_run,'pipeline_status':pipeline_status,
 'pipeline_artifacts':pipeline_artifacts,'pipeline_repair_plan':pipeline_repair_plan,
 'pipeline_evaluate':pipeline_evaluate,
 'adapt_capture':adapt_capture,
 'acquire':data.acquire,'normalize':data.normalize,'clean':data.clean,
 'literature':research.literature,'research_review':research.review,'design':research.design,'usage':research.usage,
 'score':evaluation.evaluate,'model_eval':evaluation.model_eval,'baselines':evaluation.baselines,
 'package':evaluation.package,'report':evaluation.report,
}
