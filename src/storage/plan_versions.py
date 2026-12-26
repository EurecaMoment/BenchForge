"""Atomic active-plan versions, scoped to one workspace and conversation."""

from contextlib import contextmanager

from sqlalchemy import select

from database.config import resolve_workspace_url
from database.engine import engine_for
from database.migrations import initialize_schema
from database.schema import active_plans
from database.transactions import insert_statement, lock_entity, transaction
from storage.access_identity import workspace_namespace


class ActivePlanChanged(RuntimeError):
    """The active plan changed before the run could be signed."""

    def __init__(self, active):
        super().__init__('The active plan changed before delivery')
        self.active = dict(active) if active else None


# Acquire the workspace database engine and ensure the schema version table is initialized.
def _engine(workspace):
    engine = engine_for(resolve_workspace_url(workspace))
    initialize_schema(engine)
    return engine


# Locate the current active plan record by workspace namespace and session.
def _query(namespace, session):
    return select(active_plans).where(active_plans.c.workspace_id == namespace,
                                      active_plans.c.session == session)


# Read current active plan for session; return null if no plan exists.
def current(workspace, session):
    engine = _engine(workspace)
    namespace = workspace_namespace(engine, workspace, session_id=session)
    with engine.connect() as connection:
        row = connection.execute(_query(namespace, session)).mappings().first()
        return dict(row) if row else None


@contextmanager
def guard_release(workspace, session, expected):
    """Serialize the final state commit with plan activation for this session."""
    engine = _engine(workspace)
    namespace = workspace_namespace(engine, workspace, session_id=session)
    with transaction(engine) as connection:
        lock_entity(connection, "active-plan", namespace, session)
        active = connection.execute(_query(namespace, session)).mappings().first()
        if (not active or active['pending'] or active['version'] != expected['version']
                or active['plan'] != expected['plan']):
            raise ActivePlanChanged(active)
        yield


# Activate new plans under entity locks, checking expected old versions and unprocessed user edits to avoid overwrites.
def activate(workspace, session, plan, *, expected=None, pending=False, changes=()):
    engine = _engine(workspace)
    namespace = workspace_namespace(engine, workspace, session_id=session)
    with transaction(engine) as connection:
        lock_entity(connection, "active-plan", namespace, session)
        old = connection.execute(_query(namespace, session).with_for_update()).mappings().first()
        if expected and old and old["plan"] != expected:
            raise ValueError("The plan changed in another operation. Refresh before saving.")
        if old and old["pending"] and expected != old["plan"]:
            raise ValueError("Read and apply the user-edited plan before replacing it.")
        values = dict(workspace_id=namespace, session=session, plan=str(plan),
                      previous=old["plan"] if old else expected,
                      version=old["version"] + 1 if old else 1,
                      pending=bool(pending), changes=list(changes))
        connection.execute(insert_statement(connection, active_plans).values(**values)
                           .on_conflict_do_update(index_elements=["workspace_id", "session"],
                                                  set_=values))
        # Return this transaction's version, not a subsequent writer's value.
        return values
