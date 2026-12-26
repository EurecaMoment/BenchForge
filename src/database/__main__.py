"""Explicit database administration; no credentials on the command line."""

import argparse
import json

from database.config import configured_database_url, resolve_database_url
from database.engine import dispose_engines, engine_for
from database.migrations import initialize_schema


# Parse database management commands, inspect or initialize structure, and configure independent read-only roles as needed.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "initialize", "grant-reader", "provision-reader", "reconcile-access", "index-session-search"])
    parser.add_argument("--config")
    parser.add_argument("--role", help="Existing dedicated read-only database role")
    parser.add_argument("--apply", action="store_true", help="Apply proven historical access repairs")
    args = parser.parse_args()
    if args.apply and args.action != "reconcile-access":
        parser.error("--apply requires reconcile-access")
    from service_access.runtime_config import optional_service_config
    config = optional_service_config(args.config)
    url = resolve_database_url(database_url=configured_database_url(config))
    try:
        engine = engine_for(url)
        if args.action in ("initialize", "provision-reader"):
            initialize_schema(engine)
        if args.action == "provision-reader":
            from database.reader import provision_reader, reader_url
            provision_reader(url, reader_url(config), create=config.get('reader_provision', False))
        if args.action == "grant-reader":
            if not args.role:
                parser.error("grant-reader requires --role")
            from database.access_policies import grant_reader
            with engine.begin() as connection:
                grant_reader(connection, args.role)
        if args.action == "index-session-search":
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql("SET statement_timeout = '120s'")
                connection.exec_driver_sql(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_dsh_session_recent "
                    "ON dsh_session_documents (host_id, session_id, time DESC, seq DESC)")
            print(json.dumps({"status": "ok", "action": args.action, "index": "ix_dsh_session_recent"}))
            return
        if args.action == "reconcile-access":
            from database.migration_access import reconcile_history
            with engine.begin() as connection:
                connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
                connection.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
                if not args.apply:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                result = reconcile_history(connection, apply=args.apply)
            print(json.dumps(result, ensure_ascii=False))
            return
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        result = {"database": engine.dialect.name, "status": "ok", "action": args.action}
        print(json.dumps(result, ensure_ascii=False))
    finally:
        dispose_engines()


if __name__ == "__main__":
    main()
