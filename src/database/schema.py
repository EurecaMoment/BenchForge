"""Canonical BenchForge PostgreSQL tables."""

from sqlalchemy import (Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey,
                        ForeignKeyConstraint, Identity, Index, Integer, func, literal_column)
from sqlalchemy import Computed, MetaData, String, Table, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB as JSON


metadata = MetaData()

workspaces = Table(
    "workspaces", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("host_id", String, nullable=False),
    Column("owner_id", String, nullable=False),
    Column("root_path", Text, nullable=False),
    Column("legacy_namespace", String),
    Column("root_generation", Integer, nullable=False, server_default="1"),
    Column("policy_epoch", Integer, nullable=False, server_default="1"),
    Column("state", String, nullable=False, server_default="active"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("host_id", "root_path", name="uq_workspace_host_root"),
    UniqueConstraint("workspace_id", "host_id", name="uq_workspace_host_identity"),
    CheckConstraint("root_generation > 0 AND policy_epoch > 0", name="ck_workspace_epochs"),
    CheckConstraint("state IN ('active','revoked')", name="ck_workspace_state"),
)
workspace_sessions = Table(
    "workspace_sessions", metadata,
    Column("host_id", String, primary_key=True),
    Column("session_id", String, primary_key=True),
    Column("workspace_id", String, nullable=False),
    Column("parent_session_id", String),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "host_id"], ["workspaces.workspace_id", "workspaces.host_id"],
                         name="fk_session_workspace_host"),
    ForeignKeyConstraint(["host_id", "parent_session_id"], ["workspace_sessions.host_id", "workspace_sessions.session_id"],
                         name="fk_session_parent"),
    UniqueConstraint("workspace_id", "session_id", name="uq_workspace_session_identity"),
)

assets = Table(
    "assets", metadata,
    Column("asset_id", String, primary_key=True),
    Column("workspace_id", String, nullable=False),
    Column("session_id", String, nullable=False),
    Column("name", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "session_id"], ["workspace_sessions.workspace_id", "workspace_sessions.session_id"], name="fk_asset_session"),
    UniqueConstraint("asset_id", "workspace_id", name="uq_asset_owner"),
)
asset_versions = Table(
    "asset_versions", metadata,
    Column("asset_version_id", String, primary_key=True),
    Column("asset_id", String, nullable=False),
    Column("workspace_id", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("storage_ref", Text, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("manifest", JSON, nullable=False),
    Column("dependencies", JSON, nullable=False),
    Column("metadata", JSON, nullable=False),
    Column("provenance", JSON, nullable=False, server_default="{}"),
    Column("derived_from_version_id", String, ForeignKey("asset_versions.asset_version_id", name="fk_asset_derived_version")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["asset_id", "workspace_id"], ["assets.asset_id", "assets.workspace_id"], name="fk_asset_version_owner"),
    UniqueConstraint("asset_id", "version", name="uq_asset_version"),
    UniqueConstraint("asset_version_id", "workspace_id", name="uq_asset_version_owner"),
    CheckConstraint("version > 0", name="ck_asset_version_positive"),
)
asset_grants = Table(
    "asset_grants", metadata,
    Column("grant_id", String, primary_key=True),
    Column("asset_version_id", String, nullable=False),
    Column("workspace_id", String, nullable=False),
    Column("audience", String, nullable=False),
    Column("grantee_workspace_id", String, ForeignKey("workspaces.workspace_id", name="fk_asset_grantee")),
    Column("grantee_owner_id", String),
    Column("allow_derive", Boolean, nullable=False, server_default="false"),
    Column("expires_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["asset_version_id", "workspace_id"], ["asset_versions.asset_version_id", "asset_versions.workspace_id"], name="fk_asset_grant_owner"),
    UniqueConstraint("asset_version_id", "audience", name="uq_asset_grant_audience"),
    CheckConstraint("(audience = 'public' AND grantee_workspace_id IS NULL AND grantee_owner_id IS NULL) OR "
                    "(grantee_workspace_id IS NOT NULL AND grantee_owner_id IS NULL AND audience = 'workspace:' || grantee_workspace_id) OR "
                    "(grantee_owner_id IS NOT NULL AND grantee_workspace_id IS NULL AND audience = 'owner:' || grantee_owner_id)", name="ck_asset_grant_audience"),
)
Index("ix_asset_grants_recipient", asset_grants.c.grantee_workspace_id, asset_grants.c.asset_version_id)
Index("ix_asset_grants_owner", asset_grants.c.grantee_owner_id, asset_grants.c.asset_version_id)

pipeline_documents = Table(
    "pipeline_documents", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("session_id", String, primary_key=True),
    Column("run_id", String, primary_key=True),
    Column("name", String, primary_key=True),
    Column("revision", Integer, nullable=False),
    Column("document", JSON, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "session_id"], ["workspace_sessions.workspace_id", "workspace_sessions.session_id"], name="fk_pipeline_document_session"),
    CheckConstraint("revision > 0", name="ck_pipeline_document_revision"),
)

production_transitions = Table(
    "production_transitions", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("session_id", String, primary_key=True),
    Column("run_id", String, primary_key=True),
    Column("state_rev", Integer, primary_key=True),
    Column("document_revision", Integer, nullable=False),
    Column("event", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "session_id"],
                         ["workspace_sessions.workspace_id", "workspace_sessions.session_id"]),
    UniqueConstraint("workspace_id", "session_id", "run_id", "document_revision"),
)

session_documents = Table(
    "dsh_session_documents", metadata,
    Column("host_id", String, primary_key=True),
    Column("session_id", String, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("time", Float, nullable=False),
    Column("type", String, nullable=False),
    Column("surface", String, nullable=False),
    Column("text", Text, nullable=False),
)

Index("ix_dsh_session_recent", session_documents.c.host_id, session_documents.c.session_id,
      session_documents.c.time.desc(), session_documents.c.seq.desc())

domain_migrations = Table(
    "benchforge_migrations", metadata,
    Column("id", String, primary_key=True),
    Column("backup_path", String),
    Column("applied_at", String),
)

runs = Table(
    "runs", metadata,
    Column("id", String, primary_key=True),
    Column("state", String, nullable=False),
    Column("plan", JSON, nullable=False),
    Column("created_at", String),
    Column("code_revision", String),
    Column("workspace_id", String),
    Column("session_id", String),
    ForeignKeyConstraint(["workspace_id", "session_id"], ["workspace_sessions.workspace_id", "workspace_sessions.session_id"], name="fk_run_session"),
    CheckConstraint("(workspace_id IS NULL) = (session_id IS NULL)", name="ck_run_scope_pair"),
)
Index("ix_runs_session", runs.c.workspace_id, runs.c.session_id, runs.c.created_at, runs.c.id)
work_items = Table(
    "work_items", metadata,
    Column("id", String, primary_key=True),
    Column("run_id", String, nullable=False, index=True),
    Column("task_id", String),
    Column("unit", JSON),
    Column("state", String),
    Column("attempt", Integer),
    Column("lease_owner", String),
    Column("lease_expires_at", Float),
    Column("ready_at", Float),
    Column("result", JSON),
    Column("artifact", JSON),
    Column("failure", JSON),
)


def work_item_phase(unit):
    # Match the PostgreSQL index expression even in a generic prepared plan.
    return unit.op("->>")(literal_column("'phase'"))


def work_item_queue_states(state):
    # Keep the partial-index predicate visible to the generic query planner.
    return state.in_((literal_column("'PENDING'"), literal_column("'READY'"), literal_column("'RUNNING'")))


ix_work_items_queue_phase_id = Index(
    "ix_work_items_queue_phase_id", work_item_phase(work_items.c.unit), work_items.c.id,
    postgresql_where=work_item_queue_states(work_items.c.state),
)

events = Table(
    "events", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("run_id", String, index=True),
    Column("work_item_id", String),
    Column("event", String),
    Column("at", String),
    Column("payload", JSON),
)
request_keys = Table(
    "benchforge_request_keys", metadata,
    Column("id", String, primary_key=True),
    Column("run_id", String, nullable=False),
)
operations = Table(
    "operations", metadata,
    Column("sequence", Integer, Identity(), primary_key=True),
    Column("workspace_id", String, nullable=False),
    Column("id", String, nullable=False),
    Column("tool", String),
    Column("state", String),
    Column("artifact", Text),
    Column("error", Text),
    Column("session_id", String),
    UniqueConstraint("workspace_id", "id", name="uq_operations_workspace_id"),
)
Index("ix_operations_workspace_sequence", operations.c.workspace_id, operations.c.sequence)
Index("ix_operations_workspace_session", operations.c.workspace_id, operations.c.session_id)
Index("ix_operations_workspace_tool", operations.c.workspace_id, operations.c.tool)
Index("ix_operations_workspace_session_sequence", operations.c.workspace_id,
      operations.c.session_id, operations.c.sequence)
Index("ix_operations_workspace_tool_sequence", operations.c.workspace_id,
      operations.c.tool, operations.c.sequence)
reviews = Table(
    "reviews", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("workspace_id", String, nullable=False),
    Column("session", String, nullable=False),
    Column("key", Text, nullable=False),
    Column("stage", String, nullable=False),
    Column("artifact", Text),
    Column("started", Float),
    Column("deadline", Float),
    Column("state", String),
    Column("instruction", Text),
    Column("policy_version", Integer, nullable=False, default=0),
    Column("revision", Integer, nullable=False, default=0),
    Column("progress", JSON, nullable=False, default=dict),
    Column("session_id", String, Computed("session", persisted=True)),
    UniqueConstraint("workspace_id", "session", "key", "stage", name="uq_stage_reviews_identity"),
)
Index("ix_stage_reviews_workspace_session", reviews.c.workspace_id, reviews.c.session, reviews.c.id)
stage_review_continuations = Table(
    "stage_review_continuations", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("session", String, primary_key=True),
    Column("mode", String, nullable=False),
    Column("workspace_mode", String, nullable=False, server_default="manual"),
    CheckConstraint("workspace_mode IN ('manual', 'automatic')", name="ck_stage_review_workspace_mode"),
    CheckConstraint("mode IN ('manual', 'automatic')", name="ck_stage_review_continuation_mode"),
)
legacy_review_ids = Table(
    "legacy_review_ids", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("session", String, primary_key=True),
    Column("legacy_id", Integer, primary_key=True),
    Column("review_id", Integer, nullable=False),
)
legacy_events = Table(
    "legacy_events", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("legacy_id", Integer, primary_key=True),
    Column("event_id", Integer, nullable=False),
)
active_plans = Table(
    "active_plans", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("session", String, primary_key=True),
    Column("plan", Text),
    Column("previous", Text),
    Column("version", Integer),
    Column("pending", Boolean),
    Column("changes", JSON),
    Column("session_id", String, Computed("session", persisted=True)),
)
# Scene, program and observation addresses are never learning cohort IDs.
PRODUCTION_SOURCE_PREFIXES = (
    "layout-v1:", "layout-v2:", "scene-v1:", "program-v1:",
    "capture-observation-v1:", "protocol-isolation-v1:",
)

dataset_groups = Table(
    "dataset_groups", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("id", Text, primary_key=True),
    Column("split", String, nullable=False),
)
native_jobs = Table(
    "native_jobs", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("endpoint", Text, primary_key=True),
    Column("job_id", Text, primary_key=True),
    Column("session_id", String, nullable=False),
    Column("request_id", String, nullable=False),
)

production_template_versions = Table(
    "production_template_versions", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("template_version_id", Text, primary_key=True),
    Column("template_id", Text, nullable=False),
    Column("version", String, nullable=False),
    Column("task_id", String),
    Column("contract", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("workspace_id", "template_id", "version", name="uq_production_template_version"),
)
production_scene_versions = Table(
    "production_scene_versions", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("scene_version_id", Text, primary_key=True),
    Column("task_id", String, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("baseline_scene_version_id", Text),
    Column("snapshot", JSON, nullable=False),
    Column("capabilities", JSON, nullable=False),
    Column("acceptance", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "baseline_scene_version_id"],
                         ["production_scene_versions.workspace_id", "production_scene_versions.scene_version_id"],
                         name="fk_production_scene_baseline"),
    UniqueConstraint("workspace_id", "task_id", "revision", name="uq_production_scene_version"),
    CheckConstraint("revision >= 0", name="ck_production_scene_revision"),
)
production_question_groups = Table(
    "production_question_groups", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("group_id", Text, primary_key=True),
    Column("run_id", Text),
    Column("session_id", String),
    Column("template_version_id", Text, nullable=False),
    Column("scene_version_id", Text, nullable=False),
    Column("recipe", JSON, nullable=False),
    Column("state", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("receipts", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "template_version_id"],
                         ["production_template_versions.workspace_id", "production_template_versions.template_version_id"],
                         name="fk_production_group_template"),
    ForeignKeyConstraint(["workspace_id", "scene_version_id"],
                         ["production_scene_versions.workspace_id", "production_scene_versions.scene_version_id"],
                         name="fk_production_group_scene"),
    CheckConstraint("version > 0", name="ck_production_group_version"),
)
Index("ix_production_groups_run", production_question_groups.c.workspace_id,
      production_question_groups.c.run_id, production_question_groups.c.state)
production_evidence_requests = Table(
    "production_evidence_requests", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("request_id", String, primary_key=True),
    Column("scene_version_id", Text),
    Column("spec", JSON, nullable=False),
    Column("state", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("job_id", Text),
    Column("result", JSON, nullable=False),
    Column("lease_owner", String),
    Column("lease_until", Float),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("version > 0", name="ck_production_request_version"),
)
Index("ix_production_requests_scene", production_evidence_requests.c.workspace_id,
      production_evidence_requests.c.scene_version_id, production_evidence_requests.c.state)
production_group_evidence = Table(
    "production_group_evidence", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("group_id", Text, primary_key=True),
    Column("request_id", String, primary_key=True),
    Column("active", Boolean, nullable=False, server_default="true"),
    ForeignKeyConstraint(["workspace_id", "group_id"],
                         ["production_question_groups.workspace_id", "production_question_groups.group_id"],
                         name="fk_production_subscription_group"),
    ForeignKeyConstraint(["workspace_id", "request_id"],
                         ["production_evidence_requests.workspace_id", "production_evidence_requests.request_id"],
                         name="fk_production_subscription_request"),
)
Index("ix_production_evidence_subscribers", production_group_evidence.c.workspace_id,
      production_group_evidence.c.request_id, production_group_evidence.c.active)
production_item_evidence = Table(
    "production_item_evidence", metadata,
    Column("workspace_id", String, primary_key=True),
    Column("item_id", Text, primary_key=True),
    Column("group_id", Text, nullable=False),
    Column("member_id", Text),
    Column("evidence_request_ids", JSON, nullable=False),
    Column("public_evidence", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(["workspace_id", "group_id"],
                         ["production_question_groups.workspace_id", "production_question_groups.group_id"],
                         name="fk_production_item_group"),
    UniqueConstraint("workspace_id", "group_id", "member_id", name="uq_production_group_member"),
)
Index("ix_production_items_group", production_item_evidence.c.workspace_id, production_item_evidence.c.group_id)

