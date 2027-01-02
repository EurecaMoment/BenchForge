"""Store successful development calibration under its verified operation identity."""
from sqlalchemy import and_, select

from database.access import read_transaction
from database.config import resolve_workspace_url
from database.engine import engine_for
from database.schema import operations, pipeline_documents
from service_access.access_scope import current_access
from storage.access_documents import hydrate_document, write_document


DOCUMENT = 'benchmark-feedback.json'


def save_feedback(operation, value):
    access = current_access()
    if access is None:
        return
    engine = engine_for(resolve_workspace_url(access.root_path))
    write_document(engine, access.scope, operation, DOCUMENT, value, expected_revision=0, split_large=True)


def load_feedback(operation=None):
    access = current_access()
    if access is None:
        return []
    engine = engine_for(resolve_workspace_url(access.root_path))
    scope = access.scope
    doc, op = pipeline_documents.c, operations.c
    join = and_(op.workspace_id == doc.workspace_id, op.id == doc.run_id)
    query = (select(doc.workspace_id, doc.session_id, doc.run_id, doc.name, doc.document)
             .select_from(pipeline_documents.join(operations, join))
             .where(doc.workspace_id == scope.workspace_id, doc.session_id == scope.session_id,
                    doc.name == DOCUMENT, op.tool == 'model_eval', op.state == 'completed'))
    if operation is not None:
        query = query.where(doc.run_id == operation)
    with read_transaction(engine, scope, enforce_role=False) as connection:
        rows = connection.execute(query.order_by(op.sequence.desc()).limit(24)).mappings()
        return [(row['run_id'], hydrate_document(connection, {key: row[key] for key in (
                    'workspace_id', 'session_id', 'run_id', 'name')}, row['document'])) for row in rows]
