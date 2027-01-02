"""Coordinate queued scene authoring, asset generation, review and delivery."""
import os
from contextlib import ExitStack
from functools import partial

from pipelines.scene_production.planning import plan_scene
from pipelines.scene_production.review import review_scene
from pipelines.scene_production.scheduler import capture_handoff as _scheduler_capture_handoff
from pipelines.scene_production.scheduler import coordinate as _coordinate
from capabilities.asset_generation.generation import GenerationTools
from capabilities.asset_generation.generation import ResourceWait
from capabilities.asset_generation.asset_review import review_generated_asset
from capabilities.scene_authoring.validation.policy import policy_for

# Reuse the scheduler's fast-handoff logic for collection tasks that require no resource generation.
def _capture_handoff(unit):
    return _scheduler_capture_handoff(unit)

# Assemble planning, collection, review, and resource tools according to service configuration, starting the unified scenario scheduling loop.
def coordinate(store,stop,config=None, *, report_capacity=None, dispatch_paused=None):
    from capabilities.isaac_sim.capture_stage import execute_capture
    from service_access.configuration import isaac_config
    from capabilities.isaac_sim.capacity import capture_worker_health
    from pipelines.scene_production.capture_admission import CaptureAdmission

    settings = config or {}
    review = partial(review_scene, model_config=settings)
    isaac = isaac_config(settings)
    maximum = isaac.get('max_concurrent_captures', 4)
    with ExitStack() as stack:
        admission = None
        if isaac.get('capture_workers'):
            probe = stack.enter_context(capture_worker_health(isaac, isaac['capture_workers']))
            admission = CaptureAdmission(probe, maximum, artifact_root=store.root,
                                         artifact_free_reserve=store.artifact_free_reserve)
        if report_capacity is not None:
            report_capacity(admission, maximum)
        return _coordinate(
            store,
            stop,
            plan_scene=plan_scene,
            review_scene=review,
            policy_for=policy_for,
            capture_only_review=review,
            capture_handoff=_capture_handoff,
            generation_tools=GenerationTools,
            generated_asset_reviewer=review_generated_asset,
            resource_wait=ResourceWait,
            capture_scene=partial(execute_capture, config=settings),
            production_concurrency=int(os.environ.get('BENCHFORGE_PRODUCTION_CONCURRENCY', '3')),
            review_concurrency=int(os.environ.get('BENCHFORGE_SCENE_REVIEW_CONCURRENCY',
                                                  os.environ.get('BENCHFORGE_PRODUCTION_CONCURRENCY', '3'))),
            capture_concurrency=maximum,
            capture_admission=admission,
            dispatch_paused=dispatch_paused,
        )
