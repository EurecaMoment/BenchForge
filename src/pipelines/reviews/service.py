"""Shared backend policy for runner, tools, workbench and host timers."""

from pathlib import Path
import time

from storage import stage_reviews as ledger
from storage.execution_lock import exclusive_run, RunBusyError
from storage.review_progress import check_reason
from pipelines.reviews.checks import check_artifact


# Drive the review state machine, performing locked self-checks on actual artifacts as needed and submitting receipts by version.
def review(workspace, session, action="status", *, now=None, **options):
    clock = time.time() if now is None else now
    result = ledger.review(workspace, session, action, now=clock, **options)
    if not result.get("review_id"):
        return result
    row = ledger.snapshot(workspace, session, result["review_id"])
    retry = action in ("retry", "continue")
    if not check_reason(row, clock, retry=retry):
        return result
    try:
        # Scope the OS lock to one review. Pauses/instructions do not acquire it;
        # the revision comparison rejects a check completed after user input.
        with exclusive_run(Path(workspace) / "review-locks" / str(row["id"])):
            row = ledger.snapshot(workspace, session, row["id"])
            reason = check_reason(row, clock, retry=retry)
            if not reason:
                return ledger.review(workspace, session, review_id=row["id"], now=clock)
            try:
                version = ledger.artifact_version(row["artifact"])
                receipt = {"passed": True, **check_artifact(workspace, session, row)}
                if version != ledger.artifact_version(row["artifact"]):
                    raise ValueError("Review artifact changed during the check")
                receipt["artifact_version"] = version
            except (ValueError, OSError, KeyError, TypeError) as error:
                receipt = {"passed": False, "artifact": row["artifact"], "error": str(error),
                           "artifact_version": ledger.artifact_version(row["artifact"])}
                from pipelines.benchmark.execution.delivery_contract import InvalidPackageShards

                if isinstance(error, InvalidPackageShards):
                    receipt["failed_package_shards"] = error.failures
            finished = time.time() if now is None else now
            receipt["checked_at"] = finished
            return ledger.complete_check(workspace, row, reason, receipt, now=finished)
    except RunBusyError:
        # Another caller owns the same check. Polling must not count a round.
        return ledger.review(workspace, session, review_id=row["id"], now=clock)


def set_continuation(workspace, session, mode, *, workspace_mode=None, now=None):
    """Set the trusted session preference and complete a ready automatic gate."""
    result = ledger.set_continuation(workspace, session, mode, workspace_mode=workspace_mode, now=now)
    settings = {key: result[key] for key in ("mode", "effective_mode")}
    if result.get("check_pending") and result["state"] == "waiting_user":
        result = review(workspace, session, review_id=result["review_id"], now=now)
    return {**result, **settings, "session_continuation_mode": settings["effective_mode"]}


# Enable or resume the unified review gate for the specified production stage and real artifact.
def gate(workspace, session, stage, key, artifact, *, expected_plan=None):
    return review(workspace, session, "open", stage=stage, key=key, artifact=artifact, expected_plan=expected_plan)
