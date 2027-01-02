"""Migrate historical asset duplication and accepted-scene indexes in existing storage."""

import argparse
from collections import Counter
import json
from pathlib import Path

from sqlalchemy import Text, cast, or_, select

from capabilities.asset_generation.storage_migration import bound_asset_paths, deduplicate_mesh
from database.schema import asset_versions, events, pipeline_documents, production_scene_versions, runs, work_items, workspaces
from storage.files import write_json


def frozen_mesh_paths(engine, artifact_root):
    library = Path(artifact_root).resolve() / '.shared-assets'
    protected = set()
    queries = (
        select(work_items.c.unit, work_items.c.result, work_items.c.artifact),
        select(runs.c.plan),
        select(production_scene_versions.c.snapshot, production_scene_versions.c.acceptance),
        select(pipeline_documents.c.document),
        select(events.c.payload),
    )
    with engine.connect() as connection:
        for query in queries:
            query = query.where(or_(*(or_(cast(column, Text).contains('.shared-assets'),
                                          cast(column, Text).contains('bundles/'))
                                      for column in query.selected_columns)))
            for row in connection.execution_options(stream_results=True).execute(query):
                protected.update(bound_asset_paths(row, library))
    for path in Path(artifact_root).glob('*/revision_*/scene_snapshot.json'):
        try:
            protected.update(bound_asset_paths([json.loads(path.read_bytes())], library))
        except (OSError, ValueError):
            raise ValueError('Cannot verify frozen asset references: ' + str(path))
    return protected


def writable_workspace_overlaps(engine, artifact_root):
    """A shared immutable payload cannot be installed under a model-writable workspace."""
    private = Path(artifact_root).resolve() / '.shared-assets'
    with engine.connect() as connection:
        roots = connection.execute(select(workspaces.c.workspace_id, workspaces.c.root_path).where(
            workspaces.c.state == 'active')).all()
    return [workspace for workspace, path in roots if private.is_relative_to(Path(path).resolve())]


def migrate_asset_files(engine, artifact_root, *, apply=False, limit=None, on_progress=None):
    """Migrate published versions only, with receipts and frozen file references intact."""
    protected = frozen_mesh_paths(engine, artifact_root)
    overlaps = writable_workspace_overlaps(engine, artifact_root)
    query = select(asset_versions).order_by(asset_versions.c.asset_version_id)
    if limit is not None:
        query = query.limit(limit)
    with engine.connect() as connection:
        versions = [dict(row) for row in connection.execute(query).mappings()]
    rows = []
    for position, version in enumerate(versions, 1):
        try:
            if apply and overlaps:
                rows.append({'asset_id': version['asset_id'], 'asset_version_id': version['asset_version_id'],
                             'status': 'retained', 'reason': 'service_storage_is_inside_registered_workspace'})
                continue
            rows.append(deduplicate_mesh(artifact_root, version, protected_paths=protected, apply=apply))
        except (OSError, ValueError, KeyError, StopIteration) as error:
            rows.append({'asset_id': version['asset_id'], 'asset_version_id': version['asset_version_id'],
                         'status': 'retained', 'reason': str(error)})
        if on_progress and (position % 64 == 0 or position == len(versions)):
            on_progress({'processed': position, 'total': len(versions), 'assets': rows,
                         'counts': dict(Counter(row['status'] for row in rows)),
                         'bytes_reclaimed': sum(row.get('bytes_reclaimed', 0) for row in rows)})
    return {'counts': dict(Counter(row['status'] for row in rows)),
            'writable_workspace_overlaps': overlaps, 'protected_paths': len(protected), 'bytes_reclaimed': sum(row.get('bytes_reclaimed', 0) for row in rows),
            'assets': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--assets-only', action='store_true')
    parser.add_argument('--scenes-only', action='store_true')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--receipt', type=Path)
    args = parser.parse_args()
    if args.assets_only and args.scenes_only:
        parser.error('Choose assets-only or scenes-only')
    if args.limit is not None and args.limit < 1:
        parser.error('limit must be positive')
    from service_access.runtime_config import load_service_config, apply_runtime_environment
    from pipelines.scene_production.service import create_store
    from capabilities.scene_library.reindex import reindex_accepted_scenes

    config = load_service_config(args.config)
    apply_runtime_environment(config)
    store = create_store(config['artifacts'], config.get('harness'), config.get('database_url'))
    result = {'schema': 'benchforge.storage-migration/v1', 'applied': args.apply}
    try:
        if not args.scenes_only:
            result['assets'] = migrate_asset_files(store.repo.engine, store.root, apply=args.apply, limit=args.limit)
        if not args.assets_only:
            rows = reindex_accepted_scenes(store, apply=args.apply, limit=args.limit)
            result['scenes'] = {'counts': dict(Counter(row['status'] for row in rows)), 'items': rows}
        if args.receipt:
            target = args.receipt.resolve()
            if not target.is_relative_to(store.root.resolve()):
                parser.error('Migration receipt must remain within existing service artifact storage')
            write_json(target, result)
        summary = {key: {field: value for field, value in item.items() if field not in ('assets', 'items')}
                   for key, item in result.items() if isinstance(item, dict)}
        print(json.dumps({'schema': result['schema'], 'applied': args.apply, **summary}, ensure_ascii=False))
    finally:
        store.repo.engine.dispose()


if __name__ == '__main__':
    main()
