"""Atomically assign each source group to one immutable dataset partition."""

from pathlib import Path
import re

from sqlalchemy import select

from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import dataset_groups, workspaces
from database.transactions import insert_missing, lock_entity, transaction
from storage.access_identity import workspace_namespace
from service_access.access_scope import current_access


LAYOUT_ID = re.compile(r"layout-v1:[0-9a-f]{32}")


# 幂等登记数据组的固定分区，并拒绝将已有数据组改派到其他分区。
def claim_partition(workspace, group, split):
    return claim_partitions(workspace, {group: split})[group]


def claim_partitions(workspace, groups):
    root = Path(workspace).resolve()
    engine = engine_for(resolve_workspace_url(root))
    initialize_schema(engine)
    access = current_access()
    if access is not None and root != Path(access.root_path).resolve():
        raise PermissionError('Dataset partitions belong to the active workspace')
    namespace = access.scope.workspace_id if access else workspace_namespace(engine, root)
    with transaction(engine) as connection:
        for group, split in sorted(groups.items()):
            if LAYOUT_ID.fullmatch(group):
                claim_owner_layout(connection, namespace, group, split)
            values = {"workspace_id": namespace, "id": group, "split": split}
            insert_missing(connection, dataset_groups, values, ["workspace_id", "id"])
            actual = connection.execute(select(dataset_groups.c.split).where(
                dataset_groups.c.workspace_id == namespace, dataset_groups.c.id == group).with_for_update()).scalar_one()
            if actual != split:
                raise ValueError(f"Scene group {group} already belongs to {actual}; derivatives cannot cross splits")
    return groups



def claim_owner_layout(connection, namespace, layout, split):
    """Reconcile exact layouts previously published in the same owner's workspaces."""
    owner = connection.execute(select(workspaces.c.host_id, workspaces.c.owner_id)
                               .where(workspaces.c.workspace_id == namespace)).one_or_none()
    if owner is None:
        return
    lock_entity(connection, 'owner-layout-partition', owner.host_id, owner.owner_id, layout)
    incompatible = connection.execute(select(dataset_groups.c.id).join(
        workspaces, workspaces.c.workspace_id == dataset_groups.c.workspace_id).where(
            workspaces.c.host_id == owner.host_id, workspaces.c.owner_id == owner.owner_id,
            dataset_groups.c.id == layout, dataset_groups.c.split != split).limit(1)).first()
    if incompatible:
        raise ValueError(f'Layout {layout} already has a different published partition in this workspace family')
