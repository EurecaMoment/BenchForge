"""Reconcile legacy synthetic partition assignments from verified operation roots."""

from collections import defaultdict
import hashlib
import json
from pathlib import Path

from sqlalchemy import select

from database.access import identifier, validate_scope
from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import dataset_groups, operations, pipeline_documents, workspaces
from database.transactions import insert_statement
from service_access.access_scope import current_access
from storage.access_identity import workspace_namespace
from storage.access_documents import run_document_key
from storage.confined_files import read_bytes
from storage.dataset_partitions import (
    HISTORY_CHECKPOINT_PREFIX, WORLD_ID, canonical_partition, reconcile_partitions,
)


_MANIFEST_LIMIT = 64 * 1024 * 1024


def reconcile_spatial_history(workspace, *, for_groups=None):
    """Import legacy group history without exposing samples or scoring data.

    Source files must be manifests at the exact paths recorded by completed
    spatial generation operations. New releases claim their partitions
    transactionally, so their manifests need no replay.
    """
    root = Path(workspace).resolve()
    access = current_access()
    if access is not None and root != Path(access.root_path).resolve():
        raise PermissionError("Dataset history belongs to the active workspace")
    engine = engine_for(resolve_workspace_url(root))
    initialize_schema(engine)
    namespace = access.scope.workspace_id if access else workspace_namespace(engine, root)
    with engine.connect() as connection:
        roots = _authorized_roots(connection, namespace, root, access)
        rows = connection.execute(select(operations.c.sequence, operations.c.id, operations.c.artifact,
                                         operations.c.workspace_id, operations.c.session_id)
                                  .where(operations.c.workspace_id.in_(roots), operations.c.tool == "spatial_generate",
                                         operations.c.state == "completed")).all()
        checkpoints = {}
        for key, saved in connection.execute(select(dataset_groups.c.id, dataset_groups.c.split).where(
                dataset_groups.c.workspace_id.in_(roots),
                dataset_groups.c.id.startswith(HISTORY_CHECKPOINT_PREFIX))):
            try:
                record = json.loads(saved)
            except ValueError:
                continue  # Old operation-only checkpoints must be verified again.
            if isinstance(record, dict):
                checkpoints.setdefault(key, []).append(record)
        settled_banks = set(connection.execute(select(
            pipeline_documents.c.workspace_id, pipeline_documents.c.session_id, pipeline_documents.c.run_id,
            pipeline_documents.c.document["dataset"].as_string(),
        ).where(pipeline_documents.c.workspace_id.in_(roots), pipeline_documents.c.name == "question-bank.json",
                pipeline_documents.c.document["source"].as_string() == "synthetic")).all())

    exposures = defaultdict(set)
    unavailable = 0
    migrated = 0
    pending = {}
    unverified = set()
    requested = set(for_groups or ())
    for sequence, operation, artifact, scope, session in rows:
        key = HISTORY_CHECKPOINT_PREFIX + str(sequence)
        prior = checkpoints.get(key, [])
        try:
            dataset = _operation_dataset(roots[scope], operation, artifact)
            if (scope, session, run_document_key(dataset / "question-bank.json"), str(dataset)) in settled_banks:
                continue
            digest, historical = _legacy_assignments(dataset)
        except (OSError, UnicodeError, ValueError):
            unavailable += 1
            known = {group for record in prior for group in record["groups"]}
            unverified.update(requested & known if known else requested)
            continue
        if any(record["digest"] == digest for record in prior):
            continue
        observed = historical or {}
        all_groups = set(observed) | {group for record in prior for group in record["groups"]}
        pending[key] = dict(digest=digest, groups=sorted(all_groups))
        if historical is not None:
            migrated += 1
            for group, split in observed.items():
                exposures[group].add(split)
    result = reconcile_partitions(root, exposures)
    if pending:
        # Exposure writes precede checkpoint writes; an interrupted replay is safe to repeat.
        with engine.begin() as connection:
            statement = insert_statement(connection, dataset_groups)
            connection.execute(statement.on_conflict_do_update(
                index_elements=["workspace_id", "id"], set_={"split": statement.excluded.split}),
                [{"workspace_id": namespace, "id": key, "split": json.dumps(record)}
                 for key, record in pending.items()])
    report = {"operations": migrated, "imported_groups": len(result),
              "conflicts": sorted(group for group, split in result.items() if split is None),
              "unavailable": unavailable}
    if for_groups is not None:
        report["unverified"] = sorted(unverified)
    return report


def _authorized_roots(connection, namespace, root, access):
    roots = defaultdict(set)
    roots[namespace].add(root)
    if access is None:
        return roots
    registered = validate_scope(connection, access.scope)
    if root != Path(registered["root_path"]):
        raise PermissionError("Dataset history belongs to the registered workspace root")
    peers = connection.execute(select(workspaces.c.workspace_id, workspaces.c.legacy_namespace, workspaces.c.root_path)
                               .where(workspaces.c.host_id == access.scope.host_id,
                                      workspaces.c.owner_id == access.scope.owner_id,
                                      workspaces.c.state == "active"))
    for peer, legacy, path in peers:
        roots[peer].add(Path(path))
        if legacy:
            roots[legacy].add(Path(path))
    return roots


def _operation_dataset(roots, operation, artifact):
    identifier(operation, "operation")
    relative = Path("operations") / operation
    if not isinstance(artifact, str):
        raise ValueError("Missing operation artifact path")
    candidates = [root for root in roots if Path(artifact) in (relative, root / relative)]
    if len(candidates) != 1:
        raise ValueError("Operation artifact is outside its registered output directory")
    root, = candidates
    return root / relative / "dataset"


def _legacy_assignments(dataset):
    # Pin each directory component from the filesystem root. Even an
    # ancestor replaced with a symlink cannot redirect this read.
    raw = read_bytes(dataset.anchor, dataset / "manifest.json", limit=_MANIFEST_LIMIT)
    digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or manifest.get("source") != "program":
        raise ValueError("Invalid spatial generation manifest")
    if manifest.get("partition_ledger_version") == 2:
        return digest, None
    groups = manifest.get("group_partitions")
    if not isinstance(groups, dict):
        raise ValueError("Legacy spatial generation manifest lacks partition assignments")
    result = {}
    for group, split in groups.items():
        if not WORLD_ID.fullmatch(group):
            raise ValueError("Legacy manifest contains an invalid synthetic world identity")
        result[group] = canonical_partition(split)
    return digest, result

