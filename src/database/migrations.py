"""Versioned PostgreSQL schema initialization."""

from threading import RLock
from weakref import WeakSet
from sqlalchemy import BigInteger, Column, Integer, MetaData, Table, inspect, select, text

from database.engine import engine_for
from database.schema import ix_work_items_queue_phase_id, metadata


versions = Table(
    "benchforge_schema_versions",
    MetaData(),
    Column("version", Integer, primary_key=True),
    Column("applied_at", BigInteger, nullable=False),
)
_initialized = WeakSet()
_initialization_lock = RLock()
SCHEMA_VERSION = 11


# Initialize or upgrade database schema under lock protection, preventing older programs from connecting to updated schema versions.
def initialize_schema(engine=None):
    engine = engine or engine_for()
    with _initialization_lock:
        if engine in _initialized:
            return
        with engine.connect() as connection:
            tables = set(inspect(connection).get_table_names())
            if "benchforge_schema_versions" in tables:
                current = connection.execute(select(versions.c.version)
                                             .order_by(versions.c.version.desc())).scalar()
                if current and current > SCHEMA_VERSION:
                    raise RuntimeError("Database schema is newer than this BenchForge version")
                if current == SCHEMA_VERSION and 'production_transitions' in tables:
                    _initialized.add(engine)
                    return
        with engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(8247193006)"))
            versions.metadata.create_all(connection)
            current = connection.execute(select(versions.c.version)
                                         .order_by(versions.c.version.desc())).scalar() or 0
            if current > SCHEMA_VERSION:
                raise RuntimeError("Database schema is newer than this BenchForge version")
            for table in metadata.sorted_tables:
                table.create(connection, checkfirst=True)
            if current < 2:
                for index in metadata.tables["operations"].indexes:
                    index.create(connection, checkfirst=True)
            if current < 5:
                from database.migration_access import upgrade
                upgrade(connection)
            if current < 6:
                from database.migration_documents import upgrade
                upgrade(connection)
            if current < 7:
                # A project directory may have multiple sessions; retain the composite foreign key of workspace and session.
                connection.exec_driver_sql("ALTER TABLE workspace_sessions "
                                           "DROP CONSTRAINT IF EXISTS workspace_sessions_workspace_id_key")
            if current < 9:
                from database.access_policies import install_policies
                install_policies(connection)
            if current < 10:
                connection.exec_driver_sql(
                    "ALTER TABLE stage_review_continuations ADD COLUMN IF NOT EXISTS "
                    "workspace_mode VARCHAR NOT NULL DEFAULT 'manual' "
                    "CONSTRAINT ck_stage_review_workspace_mode CHECK (workspace_mode IN ('manual','automatic'))"
                )
            if current < 11:
                ix_work_items_queue_phase_id.create(connection, checkfirst=True)
            from time import time
            for version in range(current + 1, SCHEMA_VERSION + 1):
                connection.execute(versions.insert().values(version=version, applied_at=int(time())))
        _initialized.add(engine)
