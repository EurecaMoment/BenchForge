"""Resolve the original plan owner for a trusted scene-worker assignment."""
from pathlib import Path

from sqlalchemy import select

from database.schema import reviews, workspaces
from service_access.access_scope import TrustedAccess
from storage.access_identity import resolve_access_scope


def assignment_owner(engine, access):
    assignment = access.scene_assignment
    if not assignment:
        return access
    scope = access.scope
    owner = resolve_access_scope(engine, host_id=scope.host_id,
                                 session_id=assignment['parent_session_id'], owner_id=scope.owner_id)
    with engine.connect() as connection:
        root = connection.execute(select(workspaces.c.root_path).where(
            workspaces.c.workspace_id == owner.workspace_id)).scalar_one()
    root = Path(root)
    if assignment.get('workspace_id', owner.workspace_id) != owner.workspace_id:
        raise PermissionError('The scene assignment belongs to another workspace')
    for reference in (assignment['plan_path'], assignment.get('plan_family', assignment['plan_path']),
                      *assignment.get('prior_plan_paths', [])):
        plan = Path(reference)
        if (plan.name != 'plan.json' or plan.parent.parent != root / 'operations'
                or plan.resolve() != plan):
            raise PermissionError('Scene assignment must identify its parent-owned plan operation')
    return TrustedAccess(owner, str(root))


def check_assignment(access, plan, design):
    grant = access.scene_assignment if access else None
    if grant and (plan not in (grant['plan_path'], *grant.get('prior_plan_paths', []))
                  or design != grant['design_id']):
        raise PermissionError('This worker can only produce the scene design assigned by the host')


def released_scene_plan(engine, access, family):
    """Read the original S1 release without reopening it or advancing checks."""
    from storage.review_progress import RELEASED

    with engine.connect() as connection:
        row = connection.execute(select(reviews.c.state, reviews.c.progress).where(
            reviews.c.workspace_id.in_(access.scope.ledger_namespaces),
            reviews.c.session == access.scope.session_id, reviews.c.stage == 'S1',
            reviews.c.key == family).order_by(reviews.c.id.desc()).limit(1)).mappings().first()
    return bool(row and row['state'] in RELEASED and not row['progress'].get('pending_check'))
