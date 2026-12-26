"""Host-scoped, rebuildable DSH search documents in PostgreSQL."""

import math
import re
from sqlalchemy import String, column, select, true, values as sql_values, func
from database.schema import session_documents as documents
from database.transactions import lock_entity
from database.migrations import initialize_schema


# Handle session search index replacement, deletion, or retrieval per host namespace, validating input boundaries.
def session_search(engine, action, value):
    host = value.get('host_id')
    if not isinstance(host, str) or not re.fullmatch(r'[a-f0-9]{64}', host):
        raise ValueError('Invalid host namespace')
    initialize_schema(engine)
    if action == 'replace':
        session = value.get('session_id')
        rows = value.get('documents')
        if (not isinstance(session, str) or not re.fullmatch(
                r'(?:session-[A-Za-z0-9-]+|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})', session)
                or not isinstance(rows, list)):
            raise ValueError('Invalid session search records')
        removed = value.get('removed_seqs', [])
        incremental = value.get('incremental', False)
        if (type(incremental) is not bool or not isinstance(removed, list)
                or any(type(seq) is not int or seq < 0 for seq in removed)):
            raise ValueError('Invalid incremental search update')
        values = []
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or type(row.get('seq')) is not int or row['seq'] < 0
                    or not isinstance(row.get('time'), (int, float))
                    or not math.isfinite(row['time'])
                    or not all(isinstance(row.get(key), str) for key in ('type', 'surface', 'text'))):
                raise ValueError('Invalid session search document')
            if row['seq'] in seen:
                raise ValueError('Duplicate session search sequence')
            seen.add(row['seq'])
            values.append(dict(host_id=host, session_id=session,
                               **{key: row[key] for key in ('seq', 'time', 'type', 'surface', 'text')}))
        with engine.begin() as connection:
            lock_entity(connection, 'session-search', host, session)
            scope = [documents.c.host_id == host, documents.c.session_id == session]
            if incremental:
                sequence_ids = sorted(seen | set(removed))
                for start in range(0, len(sequence_ids), 1000):
                    connection.execute(documents.delete().where(*scope, documents.c.seq.in_(sequence_ids[start:start+1000])))
            else:
                connection.execute(documents.delete().where(*scope))
            for start in range(0, len(values), 200):
                connection.execute(documents.insert(), values[start:start+200])
        return {'indexed': len(values)}
    if action != 'query':
        raise ValueError('Unknown session search action')
    query, sessions = value.get('query'), value.get('sessions')
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise ValueError('Search query must contain 1..500 characters')
    if not isinstance(sessions, list) or len(sessions) > 5000 or not all(isinstance(s, str) for s in sessions):
        raise ValueError('Invalid session scope')
    limit, offset = value.get('limit', 30), value.get('offset', 0)
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 1000000:
        raise ValueError('Invalid search page')
    if not sessions:
        return {'items': [], 'hasMore': False}
    clauses = [documents.c.host_id == host]
    for word in query.lower().split():
        clauses.append(func.strpos(func.lower(documents.c.text), word) > 0)
    for item in value.get('filters', []):
        kind = item.get('kind')
        if kind in ('type', 'surface'):
            clauses.append(documents.c[kind].in_(item['values']))
        elif kind in ('seq', 'time'):
            for field, compare in [('from', 'ge'), ('to', 'le')]:
                if field in item:
                    if not isinstance(item[field], (int, float)) or not math.isfinite(item[field]):
                        raise ValueError('Invalid search range')
                    clauses.append(documents.c[kind] >= item[field] if compare == 'ge' else documents.c[kind] <= item[field])
        else:
            raise ValueError('Invalid search filter')
    # Rank recent matching messages deterministically; literal text never becomes SQL syntax.
    if value.get('grouped'):
        # Only the most recent match in each authorized session participates in
        # grouped pagination. Avoid ranking every matching full-text document.
        authorized = sql_values(column('session_id', String), name='authorized_sessions').data(
            [(session,) for session in dict.fromkeys(sessions)])
        latest = select(documents).where(*clauses, documents.c.session_id == authorized.c.session_id).order_by(
            documents.c.time.desc(), documents.c.seq.desc()).limit(1).lateral('latest_match')
        query_rows = select(latest).select_from(authorized.join(latest, true())).order_by(
            latest.c.time.desc(), latest.c.session_id)
    else:
        query_rows = select(documents).where(*clauses, documents.c.session_id.in_(sessions)).order_by(
            documents.c.time.desc(), documents.c.session_id, documents.c.seq.desc())
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as connection:
        connection.exec_driver_sql('SET TRANSACTION READ ONLY')
        rows = connection.execute(query_rows.offset(offset).limit(limit+1)).mappings().all()
    hits = []
    for row in rows[:limit]:
        start = max(0, row['text'].lower().find(query.lower().split()[0]) - 80)
        hits.append({'sessionId': row['session_id'], 'seq':row['seq'], 'type':row['type'],
                     'surface':row['surface'], 'time':row['time'], 'snippet':row['text'][start:start+320]})
    return {'items': hits, 'hasMore':len(rows)>limit}
