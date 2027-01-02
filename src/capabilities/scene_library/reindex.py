"""Backfill canonical scene capabilities from already certified service receipts."""

import json
from pathlib import Path

from sqlalchemy import select

from capabilities.scene_library.acceptance import accepted_scene_source
from capabilities.scene_library.capability_catalog import register_accepted_scene
from capabilities.scene_library.inventory import PROFILE_SCHEMA
from capabilities.scene_library.inventory_probes import capture_inventory
from database.schema import production_scene_versions, work_items
from service_access.access_scope import access_context
from service_access.task_access import task_access


def reindex_accepted_scenes(store, *, apply=False, limit=None):
    """Recover each original owner and verify the saved native artifacts before indexing."""
    receipt = work_items.c.result['scene_review']['production_acceptance']
    query = select(work_items.c.id, work_items.c.unit).where(
        work_items.c.state == 'SUCCEEDED',
        work_items.c.result['scene_review']['passed'].as_boolean().is_(True),
        receipt['passed'].as_boolean().is_(True),
        receipt['enforced'].as_boolean().is_(True),
    ).order_by(work_items.c.id)
    if limit is not None:
        query = query.limit(limit)
    with store.repo.engine.connect() as connection:
        candidates = connection.execute(query).all()
    rows = []
    for task_id, unit in candidates:
        revision = (unit or {}).get('revision')
        try:
            with access_context(None):
                producer = task_access(store.repo.engine, task_id)
            if producer is None:
                rows.append({'task_id': task_id, 'revision': revision, 'status': 'retained',
                             'reason': 'original_conversation_owner_unavailable'})
                continue
            with access_context(producer):
                scene, task, owner = accepted_scene_source(store, task_id, revision)
            owner = owner or producer
            row = {'task_id': task_id, 'revision': revision, 'workspace_id': owner.scope.workspace_id,
                   'session_id': owner.scope.session_id, 'status': 'verified'}
            program = json.loads((Path(scene['source_directory']) / 'program.json').read_bytes())
            with store.repo.engine.connect() as connection:
                existing = connection.execute(select(production_scene_versions).where(
                    production_scene_versions.c.workspace_id == owner.scope.workspace_id,
                    production_scene_versions.c.task_id == task_id,
                    production_scene_versions.c.revision == revision,
                )).mappings().first()
            if existing:
                if existing['snapshot'] != program or existing['acceptance'] != task['result']['scene_review']['production_acceptance']:
                    rows.append({**row, 'status': 'retained', 'reason': 'existing_scene_index_differs_from_service_receipt'})
                    continue
                inventory = (existing['capabilities'] or {}).get('inventory') or {}
                if inventory.get('schema') == PROFILE_SCHEMA and inventory.get('probed') is True:
                    rows.append({**row, 'status': 'indexed', 'scene_version_id': existing['scene_version_id'],
                                 'already_indexed': True})
                    continue
                row['refresh_inventory'] = True
            if apply:
                directory = Path(scene['source_directory'])
                evidence = json.loads((directory / 'capture/evidence.json').read_bytes())
                receipt = task['result']['scene_review']['production_acceptance']
                inventory = capture_inventory(directory, program, evidence, receipt)
                registered = register_accepted_scene(
                    scene, task, owner,
                    inventory=inventory, existing=existing,
                    database_url=store.repo.engine.url.render_as_string(hide_password=False))
                row.update(status='indexed', scene_version_id=registered['scene_version_id'])
            rows.append(row)
        except (OSError, ValueError, PermissionError, TypeError, KeyError) as error:
            rows.append({'task_id': task_id, 'revision': revision, 'status': 'retained',
                         'reason': str(error)})
    return rows
