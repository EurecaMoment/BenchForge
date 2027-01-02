"""Verified Host identities shared by trusted services, never model parameters."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import base64
import hashlib
import hmac
import json
from pathlib import Path
import time

from database.access import AccessScope


@dataclass(frozen=True)
class TrustedAccess:
    scope: AccessScope
    root_path: str
    template_key: str = field(default="", repr=False, compare=False)
    scene_assignment: dict | None = field(default=None, repr=False, compare=False)
    template_review: dict | None = field(default=None, repr=False, compare=False)
    parent_session_id: str | None = field(default=None, repr=False, compare=False)
    template_store: object | None = field(default=None, repr=False, compare=False)


_current = ContextVar("benchforge_access", default=None)


# Retrieve the verified host access identity for the current request, returning null if unbound.
def current_access():
    return _current.get()


# Accept only trusted access objects, binding them within the call scope and restoring the original identity upon exit.
@contextmanager
def access_context(access):
    if access is not None and not isinstance(access, TrustedAccess):
        raise TypeError("Verified Host access required")
    token = _current.set(access)
    try:
        yield access
    finally:
        _current.reset(token)


# Validate signatures, audience, validity period, and identity fields of bounded HMAC tickets; keys are held by the host and service.
def decode_ticket(ticket, secret, *, now=None):
    """Bounded HMAC ticket. The key belongs to the Host/service, not task code."""
    if not isinstance(ticket, str) or len(ticket) > 8192 or not secret:
        raise PermissionError("Invalid workspace access ticket")
    try:
        encoded, signature = ticket.split(".")
        expected = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        value = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        clock = time.time() if now is None else now
        if (value["aud"] != "benchforge-service" or type(value["exp"]) is not int
                or not clock < value["exp"] <= clock + 330):
            raise ValueError("expiry")
        scope = AccessScope(**{key: value[key] for key in AccessScope.__dataclass_fields__})
        root = Path(value["root_path"])
        if not root.is_absolute():
            raise ValueError("root")
        parent = value.get('parent_session_id')
        if parent is not None:
            from database.access import identifier
            identifier(parent, 'parent session')
            if parent == scope.session_id:
                raise ValueError('A session cannot be its own parent')
        assignment = value.get('scene_assignment')
        if assignment is not None:
            from database.access import identifier
            required = {'parent_session_id', 'plan_path', 'design_id'}
            revisioned = {'workspace_id', 'plan_family', 'revision', 'prior_plan_paths'}
            if not isinstance(assignment, dict) or set(assignment) not in (required, required | revisioned):
                raise ValueError('invalid scene assignment')
            if 'revision' in assignment:
                identifier(assignment['workspace_id'])
                if (type(assignment['revision']) is not int or assignment['revision'] < 1
                        or not Path(assignment['plan_family']).is_absolute()
                        or not isinstance(assignment['prior_plan_paths'], list)
                        or not all(Path(plan).is_absolute() for plan in assignment['prior_plan_paths'])):
                    raise ValueError('invalid scene assignment revision')
            identifier(assignment['parent_session_id'])
            if (assignment['parent_session_id'] == scope.session_id
                    or not isinstance(assignment['design_id'], str) or not assignment['design_id']
                    or not Path(assignment['plan_path']).is_absolute()):
                raise ValueError('invalid scene assignment')
        review = value.get('template_review')
        if review is not None:
            if (not isinstance(review, dict) or set(review) !=
                    {'candidate_key', 'reviewers'}
                    or not isinstance(review['candidate_key'], str) or not review['candidate_key']):
                raise ValueError('invalid template review')
            reviewers = review['reviewers']
            if (not isinstance(reviewers, list) or len(reviewers) != 3
                    or any(not isinstance(reviewer, str) or not reviewer for reviewer in reviewers)
                    or len(set(reviewers)) != 3 or scope.session_id in reviewers):
                raise ValueError('invalid independent reviewers')
        return TrustedAccess(scope, str(root), scene_assignment=assignment, template_review=review,
                             parent_session_id=parent)
    except (ValueError, KeyError, TypeError) as exc:
        raise PermissionError("Invalid or expired workspace access ticket") from exc


# Verify tickets and check the current generation registered in the database, returning valid workspace access identities.
def resolve_ticket(engine, ticket, secret):
    from storage.access_identity import register_session_workspace, resolve_access_scope
    from database.schema import workspaces
    from sqlalchemy import select
    access = decode_ticket(ticket, secret)
    scope = access.scope
    registered = register_session_workspace(engine, host_id=scope.host_id,
        session_id=scope.session_id, owner_id=scope.owner_id, root_path=access.root_path,
        workspace_id=scope.workspace_id, parent_session_id=access.parent_session_id)
    current = resolve_access_scope(engine, host_id=scope.host_id,
        session_id=scope.session_id, owner_id=scope.owner_id,
        policy_epoch=scope.policy_epoch, root_generation=scope.root_generation)
    if current != scope or registered != scope:
        raise PermissionError("Workspace access has changed")
    with engine.connect() as connection:
        root = connection.execute(select(workspaces.c.root_path).where(
            workspaces.c.workspace_id == scope.workspace_id)).scalar_one()
    return TrustedAccess(scope, root, secret, access.scene_assignment, access.template_review,
                         access.parent_session_id, template_store=engine)


# Resolve task files relative to the trusted session root, rejecting out-of-bounds paths and mutable links within paths.
def workspace_path(value, *, must_exist=True):
    """Resolve a task file relative to the trusted conversation root."""
    access = current_access()
    if access is None:
        raise PermissionError("A verified conversation workspace is required")
    root = Path(access.root_path).resolve(strict=True)
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=must_exist)
    if not resolved.is_relative_to(root):
        raise PermissionError("File is outside this conversation workspace")
    # Reject links even when they currently point inside the root. Descriptor
    # based copying is used when a service consumes mutable input bytes.
    for part in [candidate, *candidate.parents]:
        if part == root:
            break
        if part.is_symlink():
            raise PermissionError("Symbolic links are not task inputs")
    return resolved


# Consume host environment tickets only at trusted command-line entry points; temporarily bind access identity after workspace verification.
@contextmanager
def cli_access(engine, workspace):
    """Consume the Host environment only at a trusted CLI entry point."""
    import os
    ticket = os.environ.pop("BENCHFORGE_ACCESS_TICKET", None)
    secret = os.environ.pop("BENCHFORGE_ACCESS_KEY", None)
    if ticket is None:
        yield None
        return
    access = resolve_ticket(engine, ticket, secret)
    if Path(workspace).resolve() != Path(access.root_path).resolve():
        raise PermissionError("CLI workspace differs from its Host identity")
    with access_context(access):
        yield access


# Sign trusted access identities into short-lived HMAC tickets for cross-process requests.
def sign_ticket(access, secret):
    from dataclasses import asdict
    value = {**asdict(access.scope), "root_path": access.root_path,
             "aud": "benchforge-service", "exp": int(time.time()) + 300,
             **({"parent_session_id": access.parent_session_id} if access.parent_session_id else {}),
             **({"scene_assignment": access.scene_assignment} if access.scene_assignment else {}),
             **({"template_review": access.template_review} if access.template_review else {})}
    encoded = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return encoded + "." + hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
