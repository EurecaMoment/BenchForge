"""Authoritative workspace and conversation ownership for production runs."""

from sqlalchemy import select

from database.schema import runs
from service_access.access_scope import current_access


# Verify the stored workspace and session ownership of business runs before reading; trusted operator requests use independent authentication.
def require_run(engine, run_id):
    access = current_access()
    if access is None:
        return  # Trusted operator/maintenance call, separately authenticated.
    with engine.connect() as connection:
        row = connection.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
    if not row:
        raise PermissionError("Run is unavailable in this conversation")
    context = row["plan"].get("context") or {}
    workspace = row.get("workspace_id") or context.get("workspace_id")
    session = row.get("session_id") or context.get("session_id")
    if workspace not in access.scope.ledger_namespaces or session != access.scope.session_id:
        raise PermissionError("Run is unavailable in this conversation")
