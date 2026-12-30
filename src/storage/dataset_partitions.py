"""Atomic source-group partition claims shared by benchmark and spatial learning."""

from contextlib import contextmanager
from pathlib import Path
import re

from sqlalchemy import and_, or_, select

from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import dataset_groups, workspaces
from database.transactions import insert_statement, lock_entities, transaction
from service_access.access_scope import current_access
from storage.access_identity import workspace_namespace


LAYOUT_ID = re.compile(r"layout-v[12]:[0-9a-f]{32}")
WORLD_ID = re.compile(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+/world_-?[0-9]+")
PROGRAM_ID = re.compile(r"program-v1:[a-zA-Z0-9_.-]+:-?[0-9]+")
SCENE_ID = re.compile(r"scene-v1:sf_[A-Za-z0-9_-]+[.]scene[0-9]+")
OBSERVATION_PREFIX = "capture-observation-v1:"
EVALUATION_PARTITIONS = frozenset({"dev", "test"})
PARTITIONS = frozenset({"train", "dev", "test", "sealed", "curriculum_dev", "selection_dev"})
# Store a second record for a contaminated lineage. Its original partition
# stays intact for replay and for older readers of the partition ledger.
_CONFLICT_PREFIX = "partition-conflict-v1:"
HISTORY_CHECKPOINT_PREFIX = "spatial-partition-history-v1:"


def canonical_partition(split):
    if split == "sealed_test":
        return "sealed"
    if not isinstance(split, str) or split not in PARTITIONS:
        raise ValueError(f"Unknown dataset partition: {split!r}")
    return split


def claim_partition(workspace, group, split):
    return claim_partitions(workspace, {group: split})[group]


def claim_partitions(workspace, groups):
    """Claim the requested partition; formal production never reassigns an item."""
    _assign(workspace, groups, strict=True)
    return groups


def assign_partitions(workspace, groups):
    """Use an existing claim or atomically assign a new one.

    A lineage exposed in conflicting historical partitions returns None and
    cannot participate in new releases.
    """
    return _assign(workspace, groups, strict=False)


def read_partitions(workspace, groups):
    """Read existing claims without assigning a split to unclaimed groups."""
    groups = set(groups)
    for group in groups:
        _validate_group(group)
    if not groups:
        return {}
    with _scope(workspace) as (connection, namespace, owner):
        history, _ = _history(connection, namespace, owner, groups)
    return {group: next(iter(seen)) if len(seen) == 1 else None
            for group, seen in history.items()}


def reconcile_partitions(workspace, exposures, *, checked_operations=()):
    """Reconcile partition history from server-verified publication manifests."""
    observed = {}
    for group, splits in exposures.items():
        _validate_group(group)
        if isinstance(splits, str):
            splits = (splits,)
        observed[group] = {canonical_partition(split) for split in splits}
        if not observed[group]:
            raise ValueError("Historical data group must declare its published partition")
    checkpoints = {}
    for sequence in checked_operations:
        if type(sequence) is not int or sequence < 1:
            raise ValueError("Invalid partition history operation sequence")
        checkpoints[HISTORY_CHECKPOINT_PREFIX + str(sequence)] = "reconciled"
    if not observed and not checkpoints:
        return {}
    with _scope(workspace) as (connection, namespace, owner):
        history, _ = _locked_history(connection, namespace, owner, observed) if observed else ({}, set())
        members = {}
        claims = {}
        for group, splits in observed.items():
            seen = splits | history.get(group, set())
            if len(seen) > 1 or None in seen:
                claims[_conflict_key(group)] = "quarantined"
                members[group] = None
            else:
                members[group] = next(iter(seen))
                claims[group] = members[group]
        stored = _insert_claims(connection, namespace, claims)
        conflicts = {}
        for group, split in members.items():
            if split is not None and canonical_partition(stored[group]) != split:
                conflicts[_conflict_key(group)] = "quarantined"
                members[group] = None
        _insert_claims(connection, namespace, {**conflicts, **checkpoints})
    return members


def _assign(workspace, groups, *, strict):
    proposed = {}
    for group, split in groups.items():
        _validate_group(group)
        proposed[group] = canonical_partition(split)
    if not proposed:
        return {}
    with _scope(workspace) as (connection, namespace, owner):
        history, local = _locked_history(connection, namespace, owner, proposed)
        claims = {}
        result = {}
        for group, split in proposed.items():
            seen = history.get(group, set())
            if len(seen) > 1 or None in seen:
                if strict:
                    raise ValueError(f"Scene group {group} has conflicting historical partitions")
                result[group] = None
                continue
            actual = next(iter(seen), split)
            if strict and actual != split:
                raise ValueError(f"Scene group {group} already belongs to {actual}; derivatives cannot cross splits")
            if group not in local:
                claims[group] = actual
            result[group] = actual
        stored = _insert_claims(connection, namespace, claims)
        conflicts = {}
        for group, split in stored.items():
            actual = canonical_partition(split)
            if actual == result[group]:
                continue
            if strict:
                raise ValueError(f"Scene group {group} already belongs to {actual}; derivatives cannot cross splits")
            if history.get(group):
                conflicts[_conflict_key(group)] = "quarantined"
                result[group] = None
            else:
                result[group] = actual
        _insert_claims(connection, namespace, conflicts)
    return result


def _validate_group(group):
    if (not isinstance(group, str) or not group
            or group.startswith((_CONFLICT_PREFIX, HISTORY_CHECKPOINT_PREFIX))):
        raise ValueError("Invalid source group identity")


def _conflict_key(group):
    return _CONFLICT_PREFIX + group


@contextmanager
def _scope(workspace):
    root = Path(workspace).resolve()
    access = current_access()
    if access is not None and root != Path(access.root_path).resolve():
        raise PermissionError("Dataset partitions belong to the active workspace")
    engine = engine_for(resolve_workspace_url(root))
    initialize_schema(engine)
    namespace = access.scope.workspace_id if access else workspace_namespace(engine, root)
    with transaction(engine) as connection:
        owner = connection.execute(select(workspaces.c.host_id, workspaces.c.owner_id).where(
            workspaces.c.workspace_id == namespace)).one_or_none()
        yield connection, namespace, owner


def _shared_group(group):
    return group.startswith(OBSERVATION_PREFIX) or any(
        pattern.fullmatch(group) for pattern in (LAYOUT_ID, WORLD_ID, PROGRAM_ID, SCENE_ID))


def _locked_history(connection, namespace, owner, groups):
    locks = []
    for group in sorted(groups):
        shared = owner is not None and _shared_group(group)
        if shared and LAYOUT_ID.fullmatch(group):
            # Keep the lock identity used by existing benchmark processes.
            locks.append(("owner-layout-partition", *owner, group))
        elif shared:
            locks.append(("owner-source-partition", *owner, group))
        else:
            locks.append(("workspace-source-partition", namespace, group))
    lock_entities(connection, locks)
    return _history(connection, namespace, owner, groups, proposed=groups)


def _history(connection, namespace, owner, groups, *, proposed=None):
    private_keys, shared_keys = set(), set()
    markers = {}
    for group in groups:
        shared = owner is not None and _shared_group(group)
        key = _conflict_key(group)
        markers[key] = group
        bucket = shared_keys if shared else private_keys
        bucket.update((group, key))

    scope = and_(dataset_groups.c.workspace_id == namespace, dataset_groups.c.id.in_(private_keys | shared_keys))
    if shared_keys:
        owned = workspaces.c.host_id == owner.host_id, workspaces.c.owner_id == owner.owner_id
        peer_ids = select(workspaces.c.workspace_id).where(*owned)
        legacy_ids = select(workspaces.c.legacy_namespace).where(*owned, workspaces.c.legacy_namespace.is_not(None))
        scope = or_(scope, and_(dataset_groups.c.id.in_(shared_keys),
                    or_(dataset_groups.c.workspace_id.in_(peer_ids), dataset_groups.c.workspace_id.in_(legacy_ids))))
    rows = connection.execute(select(dataset_groups.c.workspace_id, dataset_groups.c.id, dataset_groups.c.split)
                              .where(scope)).all()
    history = {}
    local = set()
    peer_evaluations = {}
    for workspace_id, group, split in rows:
        if group in markers:
            history.setdefault(markers[group], set()).add(None)
        else:
            partition = canonical_partition(split)
            # Physical layouts stay disjoint within a dataset. Across workspaces
            # the actual observation carries the exact evaluation partition.
            if (workspace_id != namespace and partition in EVALUATION_PARTITIONS
                    and (LAYOUT_ID.fullmatch(group) or SCENE_ID.fullmatch(group))):
                peer_evaluations.setdefault(group, set()).add(partition)
                continue
            history.setdefault(group, set()).add(partition)
            if workspace_id == namespace:
                local.add(group)
    for group, partitions in peer_evaluations.items():
        claimed = history.get(group, set())
        if claimed and claimed <= EVALUATION_PARTITIONS:
            continue
        # Never override a local assignment or an exposure to training, sealed,
        # quarantined or non-benchmark data. Reconciliation passes sets here.
        requested = proposed.get(group) if proposed else None
        if not claimed and isinstance(requested, str) and requested in EVALUATION_PARTITIONS:
            continue
        history.setdefault(group, set()).update(partitions)
    return history, local


def _insert_claims(connection, namespace, groups):
    if not groups:
        return {}
    values = [{"workspace_id": namespace, "id": group, "split": split} for group, split in groups.items()]
    rows = connection.execute(insert_statement(connection, dataset_groups).on_conflict_do_nothing(
        index_elements=["workspace_id", "id"]).returning(dataset_groups.c.id, dataset_groups.c.split), values)
    result = {group: split for group, split in rows}
    missing = groups.keys() - result.keys()
    if missing:
        # Older live workers may have claimed one of these rows while the
        # new source lock was held. Return the actual immutable row.
        existing = connection.execute(select(dataset_groups.c.id, dataset_groups.c.split).where(
            dataset_groups.c.workspace_id == namespace, dataset_groups.c.id.in_(missing)).with_for_update())
        result.update({group: split for group, split in existing})
    return result
