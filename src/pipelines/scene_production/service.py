"""Compose scene business decisions with the transactional store."""

import os

from storage.scene_jobs.store import Store
from pipelines.scene_production.lifecycle import SceneLifecycle


# Assemble shared task storage and scenario lifecycle rules for reuse by service and migration entry points.
def create_store(root, harness=None, database_url=None, *, default_view_render_mode=None, capture_settings=None,
                 artifact_free_reserve=0, stage_timeout_seconds=None):
    if stage_timeout_seconds is None:
        stage_timeout_seconds = float(os.environ.get('BENCHFORGE_SCENE_STAGE_TIMEOUT_SECONDS', '3600'))
    return Store(root, harness, database_url, lifecycle=SceneLifecycle(root, capture_settings=capture_settings),
                 default_view_render_mode=default_view_render_mode,
                 artifact_free_reserve=artifact_free_reserve, stage_timeout_seconds=stage_timeout_seconds)
