"""Import legacy workspace ledgers into the shared PostgreSQL service."""

import argparse
import json

from database.config import resolve_database_url
from server.database_scope import command_database
from database.engine import dispose_engines
from database.import_records import migrate_workspace


# Invoke legacy workspace database migration and return import statistics.
def import_workspace(workspace, database_url):
    result = migrate_workspace(workspace, database_url)
    return result


# Load migration configuration and import the specified workspace, releasing the database connection pool upon completion.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--config')
    parser.add_argument('--production-history', action='store_true')
    parser.add_argument('--run')
    parser.add_argument('--output')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        with command_database(args.config):
            if args.production_history:
                from database.engine import engine_for
                from pipelines.benchmark.execution.history_migration import migrate_history

                if not args.run:
                    parser.error('--production-history requires --run')
                result = migrate_history(engine_for(), args.workspace, args.run, args.output, apply=args.apply)
            else:
                if args.run or args.output or args.apply:
                    parser.error('--run, --output and --apply require --production-history')
                result = import_workspace(args.workspace, resolve_database_url())
            print(json.dumps(result, ensure_ascii=False))
    finally:
        dispose_engines()


if __name__ == '__main__':
    main()
