"""Durable stage-review ledger owned by the shared PostgreSQL service."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
import time

from sqlalchemy import select, text, update

from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import active_plans, reviews, legacy_review_ids, stage_review_continuations
from database.transactions import insert_missing, lock_entity, transaction
from service_access.tool_names import qualify
from storage.review_progress import (
    CONTINUATION_MODES, DEFAULT_CONTINUATION, LEGACY_CONTINUATION, POLICY_VERSION, RELEASED, WAIT_SECONDS, checked, public_progress,
)
from storage.access_identity import workspace_namespace
from storage.file_versions import file_version


# Reuse the database engine corresponding to the workspace.
def _engine(workspace):
    return engine_for(resolve_workspace_url(workspace))


# Initialize review storage and lock review entities for workspace sessions, serializing state modifications.
@contextmanager
def _database(workspace, session, *, lock_plan=False):
    root = Path(workspace).resolve()
    engine = _engine(root)
    initialize_schema(engine)
    namespace = workspace_namespace(engine, root, session_id=session)
    with transaction(engine) as connection:
        if lock_plan:
            lock_entity(connection, "active-plan", namespace, session)
        lock_entity(connection, "stage-review", namespace, session)
        yield connection, namespace


# Read the specified or latest review, supporting legacy review ID mapping and optional row locking.
def _row(connection, namespace, session, review_id=None, *, lock=False):
    query = select(reviews).where(reviews.c.workspace_id == namespace, reviews.c.session == session)
    query = query.where(reviews.c.id == review_id) if review_id is not None else query.order_by(reviews.c.id.desc()).limit(1)
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().first()
    if review_id is not None and row is None:
        alias = connection.execute(select(legacy_review_ids.c.review_id).where(
            legacy_review_ids.c.workspace_id == namespace,
            legacy_review_ids.c.session == session,
            legacy_review_ids.c.legacy_id == review_id)).scalar()
        if alias is not None:
            query = select(reviews).where(reviews.c.workspace_id == namespace,
                                         reviews.c.session == session, reviews.c.id == alias)
            row = connection.execute(query.with_for_update() if lock else query).mappings().first()
    if review_id is not None and row is None:
        raise ValueError("Review does not belong to this conversation")
    if row is None:
        return None
    value = dict(row)
    progress = value.get("progress")
    value["progress"] = json.loads(progress or "{}") if isinstance(progress, str) else (progress or {})
    return value


def _continuation_settings(connection, namespace, session):
    table = stage_review_continuations
    row = connection.execute(select(table.c.mode, table.c.workspace_mode).where(
        table.c.workspace_id == namespace, table.c.session == session)).first()
    return {"mode": row.workspace_mode, "effective_mode": row.mode} if row else {
        "mode": DEFAULT_CONTINUATION, "effective_mode": DEFAULT_CONTINUATION}


def _validate_session(session):
    if not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,160}", session):
        raise ValueError("A valid DSH session is required")


def continuation_settings(workspace, session):
    _validate_session(session)
    with _database(workspace, session) as (connection, namespace):
        return _continuation_settings(connection, namespace, session)


def continuation_mode(workspace, session):
    return continuation_settings(workspace, session)["effective_mode"]


def set_continuation(workspace, session, mode, *, workspace_mode=None, now=None):
    """Persist the workspace choice and apply the trusted host's effective policy."""
    if any(value is not None and value not in CONTINUATION_MODES for value in (mode, workspace_mode)):
        raise ValueError("Continuation mode must be manual or automatic")
    _validate_session(session)
    clock = time.time() if now is None else now
    table = stage_review_continuations
    with _database(workspace, session) as (connection, namespace):
        settings = _continuation_settings(connection, namespace, session)
        workspace_mode = workspace_mode or settings["mode"]
        mode = mode or workspace_mode
        if settings != {"mode": workspace_mode, "effective_mode": mode}:
            insert_missing(connection, table,
                           dict(workspace_id=namespace, session=session, mode=mode, workspace_mode=workspace_mode),
                           ["workspace_id", "session"])
            connection.execute(update(table).where(table.c.workspace_id == namespace,
                table.c.session == session).values(mode=mode, workspace_mode=workspace_mode))
        row = _row(connection, namespace, session, lock=True)
        if row and row["state"] not in RELEASED:
            progress = row["progress"]
            if progress.get("continuation_mode") != mode:
                progress["continuation_mode"] = mode
                if mode == "automatic" and row["state"] == "waiting_user":
                    prior = progress.get("last_check") or {}
                    if (not progress.get("pending_check") and prior.get("passed") is True
                            and prior.get("artifact_version") == artifact_version(row["artifact"])):
                        row.update(state="elapsed", deadline=clock)
                    else:
                        progress["pending_check"] = True
                _save(connection, row)
                row = _row(connection, namespace, session, row["id"])
        return {**_public(row, clock, mode=mode), "mode": workspace_mode, "effective_mode": mode}


# Read committed review snapshots in a consistent read-only transaction, avoiding contention with review modification locks.
def read_current(workspace, session, review_id=None, *, now=None):
    """Read one committed snapshot without taking the review mutation lock."""
    if not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,160}", session):
        raise ValueError("A valid DSH session is required")
    if review_id is not None and (type(review_id) is not int or review_id < 1):
        raise ValueError("review_id must be a positive integer")
    engine = _engine(workspace)
    initialize_schema(engine)
    namespace = workspace_namespace(engine, workspace, session_id=session)
    options = {"isolation_level": "REPEATABLE READ"}
    with engine.connect().execution_options(**options) as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        latest = _row(connection, namespace, session)
        row = latest if review_id is None else _row(connection, namespace, session, review_id)
        if row and latest["id"] != row["id"]:
            row = {**row, "state": "superseded"}
        return _public(row, time.time() if now is None else now,
                       mode=_continuation_settings(connection, namespace, session)["effective_mode"] if row is None else None)


def artifact_version(artifact):
    """Read lightweight identity metadata for the exact reviewed artifact."""
    try:
        return file_version(artifact)
    except (OSError, ValueError):
        return None


# Save mutable review state and progress, incrementing the version for concurrent check comparison.
def _save(connection, row):
    connection.execute(update(reviews).where(reviews.c.id == row["id"]).values(
        artifact=row["artifact"], deadline=row["deadline"], state=row["state"],
        instruction=row["instruction"], policy_version=row["policy_version"],
        revision=reviews.c.revision + 1, progress=row["progress"]))


# Generate caller-facing review status, progress, and next-step hints, hiding internal storage fields.
def _public(row, clock, *, mode=None):
    if row is None:
        mode = mode or DEFAULT_CONTINUATION
        return {"state": "none", "continuation_mode": mode,
                "wait_seconds": WAIT_SECONDS if mode == LEGACY_CONTINUATION else 0, "can_continue": False}
    result = {key: value for key, value in row.items() if key not in ("id", "progress", "workspace_id")}
    result.update(public_progress(row, clock), review_id=row["id"], server_time=clock,
                   can_continue=row["state"] in RELEASED and not row["progress"].get("pending_check"))
    if row["progress"].get("review_plan"):
        result["review_plan"] = row["progress"]["review_plan"]
    if row["state"] in RELEASED and row["progress"].get("pending_check"):
        result["state"] = "waiting_user"
    messages = {
        "needs_input": "Apply the saved user instruction before acknowledging it. The existing rounds are retained.",
        "paused": "The user paused this review. Keep production stopped until the user continues it.",
        "check_failed": "A real artifact check failed. Repair the reported issue, then use stage_review(action=retry). Do not wait for a failed check to approve itself.",
        "waiting_user": f"Present this artifact. Self-check round {result['round_number']}/3; {result['waits_completed']}/3 waits completed. Use stage_review(action=wait) or let the host timer advance it. Repairs retain this review.",
        "elapsed": "All three self-checks and waits passed. Continue this production; do not reopen or wait again.",
        "continued": "The user continued this review and its artifact check passed. Continue this production.",
        "superseded": "A newer review owns this conversation. Read stage_review(action=status) without the obsolete review_id.",
    }
    continuation = result["continuation_mode"]
    if continuation == "manual":
        messages["waiting_user"] = "Present this artifact and wait for the user to choose Continue in the workbench."
    if continuation == "automatic":
        messages["waiting_user"] = "The artifact check is pending. The stage continues after the check passes."
        messages["elapsed"] = "The artifact check passed. Continue this production."
    result["next"] = qualify(messages[result["state"]])
    if row["policy_version"] == 0 and row["state"] in RELEASED:
        result["next"] = "This historical review was already released. Continue without reopening it."
    return result


class ActivePlanChanged(ValueError):
    pass


def review_plan(row):
    if row["key"].startswith("scene-repair:"):
        return None
    if row.get("review_plan"):
        return row["review_plan"]
    if row["stage"] == "S1":
        return row["artifact"]
    try:
        from storage.artifacts import read

        return read(row["artifact"]).get("plan")
    except (OSError, ValueError, TypeError, AttributeError):
        return None


# Handle review start, pause, user instructions, retries, and continue operations, validating state transitions and session identity.
def review(workspace, session, action="status", *, stage=None, key=None, artifact=None,
           review_id=None, instruction="", now=None, expected_plan=None):
    if not session or not re.fullmatch(r"[\w-]{1,160}", session):
        raise ValueError("A valid DSH session is required")
    if action not in ("status", "open", "continue", "pause", "instruction", "acknowledge", "retry"):
        raise ValueError("Unknown stage review action")
    if action == "open" and (not isinstance(stage, str) or not stage or not key or not artifact):
        raise ValueError("A completed stage, stable key and viewable artifact are required")
    clock = time.time() if now is None else now
    with _database(workspace, session, lock_plan=expected_plan is not None) as (connection, namespace):
        active = None
        if expected_plan is not None:
            active = connection.execute(select(active_plans).where(
                active_plans.c.workspace_id == namespace, active_plans.c.session == session)).mappings().first()
            if (active is None or active["pending"] or active["version"] != expected_plan["version"]
                    or Path(active["plan"]).resolve() != Path(expected_plan["plan"]).resolve()):
                raise ActivePlanChanged("The active plan changed before the stage review could be claimed")
        latest = _row(connection, namespace, session)
        mode = _continuation_settings(connection, namespace, session)["effective_mode"]
        if action == "open":
            previous_plan = review_plan({**latest, **latest["progress"]}) if latest and active else None
            active_owns_latest = (not previous_plan or Path(previous_plan).resolve() == Path(active["plan"]).resolve())
            if (latest and active_owns_latest and latest["state"] in ("paused", "needs_input")
                    and (latest["key"], latest["stage"]) != (key, stage)):
                raise ValueError("Resolve the paused review or saved user instruction before opening another review")
            values = dict(workspace_id=namespace, session=session, key=key, stage=stage,
                artifact=str(artifact), started=clock, deadline=clock, state="waiting_user", instruction="",
                policy_version=POLICY_VERSION, revision=0,
                progress={"pending_check": True, "rounds": [], "continuation_mode": mode,
                          **({"review_plan": active["plan"]} if active else {})})
            insert_missing(connection, reviews, values, ["workspace_id", "session", "key", "stage"])
            row = connection.execute(select(reviews.c.id).where(reviews.c.workspace_id == namespace,
                reviews.c.session == session, reviews.c.key == key, reviews.c.stage == stage)).scalar_one()
            review_id = row
        row = _row(connection, namespace, session, review_id, lock=action != "status")
        if row is None:
            return _public(None, clock, mode=mode)
        historical = latest and latest["id"] > row["id"]
        if historical and action not in ("status", "open"):
            raise ValueError("This review is superseded; use the current stage review")
        if historical and (action == "status" or row["state"] not in RELEASED):
            return _public({**row, "state": "superseded"}, clock)
        if not historical and row["state"] not in RELEASED:
            progress = row["progress"]
            legacy_policy = row["policy_version"] == 0
            if legacy_policy or progress.get("continuation_mode") not in CONTINUATION_MODES:
                settings = connection.execute(select(stage_review_continuations.c.mode).where(
                    stage_review_continuations.c.workspace_id == namespace,
                    stage_review_continuations.c.session == session)).scalar_one_or_none()
                progress.setdefault("rounds", [])
                progress["continuation_mode"] = settings or "manual"
                progress["migrated_from"] = "deadline-only" if legacy_policy else LEGACY_CONTINUATION
                if row["state"] != "check_failed":
                    progress["pending_check"] = True
                if legacy_policy:
                    progress.setdefault("historical_deadline", row["deadline"])
                    row.update(policy_version=POLICY_VERSION, deadline=clock)
                    progress.setdefault("paused_by_user", row["state"] == "paused")
                _save(connection, row)
                row = _row(connection, namespace, session, row["id"], lock=True)
        if action in ("open", "status") and not historical and row["policy_version"] == POLICY_VERSION:
            target = str(artifact) if action == "open" else row["artifact"]
            previous_check = row["progress"].get("last_check")
            changed = previous_check is not None and previous_check.get("artifact_version") != artifact_version(target)
            different_owner = active and row["progress"].get("review_plan") != active["plan"]
            if row["artifact"] != target or different_owner or (changed and not row["progress"].get("pending_check")):
                row["artifact"] = target
                if different_owner:
                    row["progress"]["review_plan"] = active["plan"]
                row["progress"]["pending_check"] = True
                if row["stage"] == "S5" and row["state"] in RELEASED:
                    row["state"] = "waiting_user"
                    row["progress"].pop("user_continued", None)
                    row["progress"].pop("continue_requested", None)
                _save(connection, row)
        if action in ("continue", "pause", "instruction", "acknowledge", "retry"):
            if action == "instruction" and not instruction.strip():
                raise ValueError("User instruction must not be empty")
            if (action in ("pause", "instruction") and row["state"] in RELEASED
                    and not row["progress"].get("pending_check")):
                raise ValueError("This stage review has already ended")
            if action == "acknowledge" and row["state"] != "needs_input":
                raise ValueError("No pending instruction to acknowledge")
            if action == "continue" and row["state"] == "needs_input":
                raise ValueError("Apply and acknowledge the saved user instruction before continuing")
            if action in ("pause", "instruction"):
                row["state"] = "paused" if action == "pause" else "needs_input"
                row["progress"].pop("continue_requested", None)
                if action == "pause":
                    row["progress"]["paused_by_user"] = True
                if action == "instruction":
                    row["instruction"] = instruction.strip()
            elif action == "acknowledge":
                row["state"] = "paused" if row["progress"].get("paused_by_user") else "waiting_user"
                row["progress"]["pending_check"] = True
                row["progress"]["acknowledged_instruction"] = {"text": row["instruction"], "at": clock}
                row["instruction"] = ""
            elif action == "continue":
                if row["policy_version"] == 0:
                    row["state"] = "continued"
                else:
                    row["progress"]["continue_requested"] = True
                    row["progress"]["paused_by_user"] = False
                    if row["state"] == "paused":
                        row["state"] = "waiting_user"
            _save(connection, row)
        return _public(_row(connection, namespace, session, row["id"]), clock)


# Lock and read the specified review, marking the snapshot as superseded if a newer review exists.
def snapshot(workspace, session, review_id):
    with _database(workspace, session) as (connection, namespace):
        row = _row(connection, namespace, session, review_id, lock=True)
        latest = _row(connection, namespace, session)
        if latest["id"] != row["id"]:
            row["state"] = "superseded"
        return row


# Apply check receipts only to the latest review if the version still matches, preventing slow checks from overwriting user actions.
def complete_check(workspace, expected, reason, receipt, *, now=None):
    clock = time.time() if now is None else now
    with _database(workspace, expected["session"]) as (connection, namespace):
        current = _row(connection, namespace, expected["session"], expected["id"], lock=True)
        latest = _row(connection, namespace, expected["session"])
        if latest["id"] != current["id"]:
            return _public({**current, "state": "superseded"}, clock)
        if current["revision"] == expected["revision"]:
            state, deadline, progress = checked(current, reason, receipt, clock)
            current.update(state=state, deadline=deadline, progress=progress)
            _save(connection, current)
        return _public(_row(connection, namespace, expected["session"], expected["id"]), clock)
