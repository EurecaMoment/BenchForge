"""Session ownership for remote Isaac Sim jobs in the shared database."""

import json
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import native_jobs, operations
from database.transactions import insert_missing, transaction
from storage.access_identity import workspace_namespace


class NativeJobs:
    # Bind the workspace, native task receipt location, and shared database namespace.
    def __init__(self, workspace):
        self.root = Path(workspace).resolve()
        self.file = self.root / ".benchforge" / "isaac_sim" / "receipts"
        self.engine = engine_for(resolve_workspace_url(self.root))
        initialize_schema(self.engine)
        self.workspace_id = workspace_namespace(self.engine, self.root)

    # Idempotently register bindings between remote tasks and sessions/requests, rejecting receipts inconsistent with existing ownership.
    def remember(self, endpoint, job, session):
        values = {"workspace_id": self.workspace_id, "endpoint": endpoint, "job_id": job.job_id,
                  "session_id": session, "request_id": job.request_id}
        with transaction(self.engine) as connection:
            insert_missing(connection, native_jobs, values, ["workspace_id", "endpoint", "job_id"])
            row = connection.execute(select(native_jobs.c.session_id, native_jobs.c.request_id).where(
                native_jobs.c.workspace_id == self.workspace_id, native_jobs.c.endpoint == endpoint,
                native_jobs.c.job_id == job.job_id)).first()
            if row != (session, job.request_id):
                raise PermissionError("Native job is already associated with another session or request")

    # Confirm remote tasks belong to the specified session, restoring ownership only from verifiable historical receipts when necessary.
    def require(self, endpoint, job_id, session):
        with self.engine.connect() as connection:
            row = connection.execute(select(native_jobs.c.session_id, native_jobs.c.request_id).where(
                native_jobs.c.workspace_id == self.workspace_id, native_jobs.c.endpoint == endpoint,
                native_jobs.c.job_id == job_id)).first()
        if not row:
            row = self._recover_receipt(endpoint, job_id, session)
        if not row or row[0] != session:
            raise PermissionError("Native job is not registered to this session and simulator endpoint")
        return row[1]

    # Restore legacy task ownership after verifying immutable request identities, avoiding resource takeover based solely on task IDs.
    def _recover_receipt(self, endpoint, job_id, session):
        """Recover an old ownership receipt only after checking its immutable request."""
        expected_session = "" if session == "local-cli" else session
        for row in self._receipt_operations(expected_session):
            try:
                operation = (self.root / row["artifact"]).resolve()
                if not operation.is_relative_to(self.root):
                    continue
                if any(not (operation / name).resolve().is_relative_to(self.root)
                       for name in ("request.json", "result.json")):
                    continue
                request = json.loads((operation / "request.json").read_text(encoding="utf-8"))
                if (request.get("context") or {}).get("session_id", "") != expected_session:
                    continue
                if request.get("arguments", {}).get("action") not in ("submit", "invoke"):
                    continue
                result = json.loads((operation / "result.json").read_text(encoding="utf-8"))
                if result.get("job", {}).get("job_id") != job_id:
                    continue
                receipt = Path(result["receipt_path"]).resolve()
                if not receipt.is_relative_to(self.file.parent):
                    continue
                frozen = json.loads(receipt.with_name("request.json").read_text(encoding="utf-8"))
                saved = json.loads(receipt.read_text(encoding="utf-8"))
                if (frozen.get("endpoint") != endpoint or saved.get("job_id") != job_id or
                        not saved.get("request_id") or frozen.get("request_id") != saved["request_id"]):
                    continue
                self.remember(endpoint, SimpleNamespace(job_id=job_id, request_id=saved["request_id"]), session)
                return session, saved["request_id"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return None

    def _receipt_operations(self, session):
        """Page the owning session's indexed history without a recency cutoff."""
        before = None
        while True:
            clauses = [operations.c.workspace_id == self.workspace_id,
                       operations.c.session_id == session, operations.c.tool == "isaac_sim"]
            if before is not None:
                clauses.append(operations.c.sequence < before)
            with self.engine.connect() as connection:
                rows = connection.execute(select(operations.c.sequence, operations.c.artifact)
                                          .where(*clauses).order_by(operations.c.sequence.desc())
                                          .limit(201)).mappings().all()
            if not rows:
                return
            yield from rows
            before = rows[-1]["sequence"]
