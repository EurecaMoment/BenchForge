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

# 按需导入 Isaac Sim 工具执行入口，使不使用原生采集的安装无需 gRPC 依赖。
def isaac_sim(args, directory, config):
    def capture_store():
        from pipelines.scene_production.service import create_store
        return create_store(config['artifacts'], config.get('harness'), config.get('database_url'))

    # Catalog-only/base installations do not need the optional gRPC dependencies.
    if (args.get('action') == 'collect_trajectories' or
            (args.get('action') == 'invoke' and args.get('feature_id') == 'benchforge.collect_trajectories')):
        from capabilities.scene_library.trajectory_collection import collect_trajectories
        return collect_trajectories(capture_store(), config, args.get('request'), args.get('request_id'))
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

OPERATIONS={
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
