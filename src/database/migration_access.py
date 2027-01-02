"""Version 5: additive identities, scoped reads and immutable asset metadata."""

from sqlalchemy import inspect, text
from sqlalchemy.dialects.postgresql import JSONB
from database.schema import metadata


ACCESS_CONSTRAINTS = (
    ("runs", "fk_run_session", "FOREIGN KEY (workspace_id,session_id) REFERENCES workspace_sessions(workspace_id,session_id)"),
    ("runs", "ck_run_scope_pair", "CHECK ((workspace_id IS NULL) = (session_id IS NULL))"),
    ("work_items", "fk_work_item_run", "FOREIGN KEY (run_id) REFERENCES runs(id)"),
    ("events", "fk_event_run", "FOREIGN KEY (run_id) REFERENCES runs(id)"),
    ("events", "fk_event_work_item", "FOREIGN KEY (work_item_id) REFERENCES work_items(id)"),
    ("benchforge_request_keys", "fk_request_run", "FOREIGN KEY (run_id) REFERENCES runs(id)"),
    ("legacy_review_ids", "fk_legacy_review", "FOREIGN KEY (review_id) REFERENCES reviews(id)"),
    ("legacy_events", "fk_legacy_event", "FOREIGN KEY (event_id) REFERENCES events(id)"),
)


# Add fixed constraints specified by migration code only when constraints are missing, ensuring compatibility with existing data.
def _constraint(connection, table, name, definition):
    present = connection.execute(text("SELECT 1 FROM pg_constraint WHERE conrelid=to_regclass(:table) AND conname=:name"),
                                 {"table": table, "name": name}).first()
    if not present:
        # Constants owned by this migration, never request strings.
        connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" {definition} NOT VALID')


# Upgrade workspace and session identity fields, JSONB types, and indexes/constraints required for isolation.
def upgrade(connection):
    for name, column in (("runs", "workspace_id VARCHAR"), ("runs", "session_id VARCHAR"),
                         ("reviews", "session_id VARCHAR GENERATED ALWAYS AS (session) STORED"),
                         ("active_plans", "session_id VARCHAR GENERATED ALWAYS AS (session) STORED")):
        connection.exec_driver_sql(f'ALTER TABLE "{name}" ADD COLUMN IF NOT EXISTS {column}')
    for table in metadata.sorted_tables:
        for column in table.c:
            if isinstance(column.type, JSONB):
                kind = next((c["type"] for c in inspect(connection).get_columns(table.name) if c["name"] == column.name), None)
                if not isinstance(kind, JSONB):
                    connection.exec_driver_sql(f'ALTER TABLE "{table.name}" ALTER COLUMN "{column.name}" TYPE JSONB USING "{column.name}"::jsonb')
        for index in table.indexes:
            index.create(connection, checkfirst=True)
    for table, name, definition in ACCESS_CONSTRAINTS:
        _constraint(connection, table, name, definition)
    from database.access_policies import install_policies
    install_policies(connection)
    connection.exec_driver_sql("""CREATE OR REPLACE FUNCTION benchforge_immutable_asset_version()
        RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        RAISE EXCEPTION 'Published asset versions are immutable'; END; $$""")
    connection.exec_driver_sql("DROP TRIGGER IF EXISTS benchforge_asset_version_immutable ON asset_versions")
    connection.exec_driver_sql("CREATE TRIGGER benchforge_asset_version_immutable BEFORE UPDATE ON asset_versions "
                               "FOR EACH ROW EXECUTE FUNCTION benchforge_immutable_asset_version()")


def reconcile_history(connection, *, apply=False):
    """Only resolve terminal, unowned rows with an exact persisted Host binding."""
    candidates = """
        SELECT r.id AS run_id, s.workspace_id, s.session_id
        FROM runs r
        JOIN workspace_sessions s
          ON s.session_id = r.plan->'context'->>'session_id'
        JOIN workspaces w
          ON w.workspace_id = s.workspace_id AND w.host_id = s.host_id
        WHERE r.workspace_id IS NULL AND r.session_id IS NULL
          AND r.state IN ('SUCCEEDED', 'FAILED_FINAL', 'CANCELED')
          AND w.state = 'active'
          AND ((r.plan->'context'->>'workspace_id') = w.workspace_id OR
               (r.plan->'context'->>'workspace_id') = w.legacy_namespace)
          AND NOT EXISTS (
            SELECT FROM work_items i WHERE i.run_id = r.id
            AND i.state IN ('PENDING', 'READY', 'RUNNING')
          )
    """
    unambiguous = """
        SELECT run_id, min(workspace_id) AS workspace_id, min(session_id) AS session_id
        FROM candidates GROUP BY run_id HAVING count(*) = 1
    """
    remaining = connection.exec_driver_sql(
        "SELECT count(*) FROM runs WHERE workspace_id IS NULL OR session_id IS NULL"
    ).scalar_one()
    provable = connection.exec_driver_sql(
        f"WITH candidates AS ({candidates}), matched AS ({unambiguous}) SELECT count(*) FROM matched"
    ).scalar_one()
    missing_operation_sessions = connection.exec_driver_sql(
        "SELECT count(*) FROM operations WHERE session_id IS NULL OR session_id = ''"
    ).scalar_one()
    found = {tuple(row) for row in connection.exec_driver_sql(
        """SELECT relname, conname FROM pg_constraint
           JOIN pg_class ON pg_class.oid = conrelid
           JOIN pg_namespace ON pg_namespace.oid = relnamespace
           WHERE nspname = current_schema() AND NOT convalidated"""
    )}
    pending = [(table, name) for table, name, _ in ACCESS_CONSTRAINTS if (table, name) in found]
    updated = 0
    if apply:
        updated = connection.exec_driver_sql(f"""
            WITH candidates AS ({candidates}), matched AS ({unambiguous})
            UPDATE runs SET workspace_id = matched.workspace_id, session_id = matched.session_id
            FROM matched WHERE runs.id = matched.run_id
              AND runs.workspace_id IS NULL AND runs.session_id IS NULL
              AND runs.state IN ('SUCCEEDED', 'FAILED_FINAL', 'CANCELED')
        """).rowcount
        for table, name in pending:
            connection.exec_driver_sql(f'ALTER TABLE "{table}" VALIDATE CONSTRAINT "{name}"')
    return {
        "mode": "apply" if apply else "audit",
        "unowned_runs": remaining - updated,
        "unambiguous_terminal_runs": provable,
        "updated_runs": updated,
        "operations_without_session": missing_operation_sessions,
        "validation_pending": [] if apply else [name for _, name in pending],
        "validated_constraints": [name for _, name in pending] if apply else [],
    }
