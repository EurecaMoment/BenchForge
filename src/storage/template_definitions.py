"""Owner-scoped, signed measurement definitions stored alongside frozen template versions."""

from sqlalchemy import select

from database.access import validate_scope
from database.schema import production_template_versions as versions, workspaces
from database.transactions import lock_entity


# Frozen question groups use their definition fingerprint as version. A signed
# admission carries no group, scene, source files or review-session identifiers.
ADMISSION = 'benchforge.template-admission/v1'
REVIEW = 'benchforge.template-review/v1'


def _active_definitions(scope, template_id):
    query = select(versions.c.workspace_id, versions.c.template_id, versions.c.contract).join(
        workspaces, versions.c.workspace_id == workspaces.c.workspace_id
    ).where(
        workspaces.c.state == 'active',
        workspaces.c.host_id == scope.host_id,
        workspaces.c.owner_id == scope.owner_id,
        versions.c.version == ADMISSION,
    )
    if template_id is not None:
        query = query.where(versions.c.template_id == template_id)
    return query.order_by(versions.c.template_id)


def definitions(engine, scope, template_id=None):
    with engine.connect() as connection:
        validate_scope(connection, scope)
        return connection.execute(_active_definitions(scope, template_id)).mappings().all()


def revision(engine, scope):
    """Identify visible immutable definitions without exposing their proofs or private workspace IDs."""
    query = _active_definitions(scope, None).with_only_columns(versions.c.template_id, versions.c.created_at)
    with engine.connect() as connection:
        validate_scope(connection, scope)
        return [[identity, created.isoformat()] for identity, created in connection.execute(query)]


def publish(engine, scope, template_id, task_id, proof, *, audit):
    """Serialize duplicate checks and approval per task across the active owner's workspaces."""
    with engine.begin() as connection:
        validate_scope(connection, scope)
        lock_entity(connection, ADMISSION, scope.host_id, scope.owner_id, task_id)
        query = _active_definitions(scope, None).where(versions.c.task_id == task_id)
        for row in connection.execute(query).mappings():
            if row['template_id'] == template_id:
                if row['contract'] != proof:
                    raise ValueError('A published template version is immutable. Use a new revision key')
                return
            if proof.get('measurement') and row['contract'].get('measurement') == proof['measurement']:
                raise ValueError('This measurement already has an approved program: ' + row['template_id'])
        # Only the signed definition is visible to authorized sibling workspaces.
        # The original admission audit is owned by the reviewing workspace.
        connection.execute(versions.insert(), [
            dict(workspace_id=scope.workspace_id, template_id=template_id, task_id=task_id,
                 template_version_id=f'{version}/{template_id}', version=version, contract=contract)
            for version, contract in ((ADMISSION, proof), (REVIEW, audit))
        ])
