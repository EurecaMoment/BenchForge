"""Reconcile historical DSH parent bindings from the operator-owned Host ledger.

Run locally as the Host operator. The ledger path is deployment input, never
a conversation input. Only already registered, matching identities can change.
"""
import argparse
import json
from pathlib import Path

from sqlalchemy import and_, select

from database.engine import engine_for
from database.schema import workspace_sessions, workspaces
from server.deploy.corex_backend_reload import successor_configuration
from storage.access_identity import register_session_workspace


def reconcile(engine, ledger, *, apply=False):
    bindings = json.loads(Path(ledger).read_bytes())['tables']['workspaces']
    sessions = workspace_sessions
    with engine.connect() as connection:
        rows = connection.execute(select(
            sessions.c.session_id, sessions.c.parent_session_id, workspaces,
        ).join(workspaces, and_(workspaces.c.host_id == sessions.c.host_id,
                               workspaces.c.workspace_id == sessions.c.workspace_id)).where(
            workspaces.c.state == 'active',
        )).mappings()
        registered = {(row['host_id'], row['session_id']): dict(row) for row in rows}

    def matches(binding, row):
        return (binding and row and binding['state'] == 'active'
                and (binding['hostId'], binding['sessionId'], binding['ownerId'],
                     binding['workspaceId'], binding['rootPath'], binding['rootGeneration'],
                     binding['policyEpoch']) == (
                         row['host_id'], row['session_id'], row['owner_id'],
                         row['workspace_id'], row['root_path'], row['root_generation'], row['policy_epoch']))

    pending = []
    for session_id, child in bindings.items():
        if not (parent_id := child.get('parentSessionId')):
            continue
        host_id = child['hostId']
        row = registered.get((host_id, session_id))
        parent = registered.get((host_id, parent_id))
        if not matches(child, row) or not matches(bindings.get(parent_id), parent):
            continue
        if row['parent_session_id'] not in (None, parent_id):
            raise PermissionError('DSH Host parent differs from the registered parent: ' + session_id)
        if row['parent_session_id'] is None and row['owner_id'] == parent['owner_id']:
            pending.append(row | {'parent_session_id': parent_id})
    if apply:
        for row in pending:
            register_session_workspace(engine, **{key: row[key] for key in (
                'host_id', 'session_id', 'owner_id', 'root_path', 'workspace_id', 'parent_session_id')})
    return len(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ledger', type=Path)
    parser.add_argument('pidfile', type=Path)
    parser.add_argument('config', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    pid = args.pidfile.read_text().strip()
    inherited = dict(item.split(b'=', 1) for item in Path('/proc', pid, 'environ').read_bytes().split(b'\0')
                     if b'=' in item)
    _, environment = successor_configuration(args.config.resolve(), inherited)
    engine = engine_for(environment['BENCHFORGE_DATABASE_URL'])
    print(f'Parent bindings {"reconciled" if args.apply else "pending"}: '
          f'{reconcile(engine, args.ledger.resolve(), apply=args.apply)}')


if __name__ == '__main__':
    main()
