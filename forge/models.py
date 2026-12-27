"""Phase 2.1 persistence only; no deployment execution or state-transition service.

Relationships are read-only navigation. Write explicit foreign-key identifiers in
transactions; composite constraints enforce scope, including historical links.
"""
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKeyConstraint, Index, Integer,
    PrimaryKeyConstraint, SmallInteger, String, Text, UniqueConstraint, Uuid,
    func, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import mapped_column, relationship

from forge.database import Base


class Identity:
    id = mapped_column(Uuid, primary_key=True, default=uuid4)


def pk(table):
    return PrimaryKeyConstraint("id", name=f"pk_{table}")


def check(name, expression):
    return CheckConstraint(expression, name=name)


def reference(name, columns, targets, **options):
    return ForeignKeyConstraint(columns, targets, name=name, ondelete="RESTRICT", **options)


def object_check(table, column, limit):
    return check(
        f"ck_{table}_{column}",
        f"jsonb_typeof({column}) = 'object' AND octet_length({column}::text) <= {limit}",
    )


class Project(Identity, Base):
    __tablename__ = "projects"
    slug = mapped_column(String(63), nullable=False)
    name = mapped_column(String(128), nullable=False)
    repository_url = mapped_column(Text, nullable=False)
    default_ref = mapped_column(String(255), nullable=False, server_default="main")
    source_credential_ref = mapped_column(Text)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    archived_at = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        pk("projects"), UniqueConstraint("slug", name="uq_projects_slug"),
        check("ck_projects_slug", "slug ~ '^[a-z0-9][a-z0-9_-]{0,62}$'"),
        check("ck_projects_text", "btrim(name) <> '' AND btrim(repository_url) <> '' AND btrim(default_ref) <> ''"),
        check("ck_projects_archive", "archived_at IS NULL OR archived_at >= created_at"),
    )
    environments = relationship("Environment", primaryjoin="Project.id == foreign(Environment.project_id)", viewonly=True)
    releases = relationship("Release", primaryjoin="Project.id == foreign(Release.project_id)", viewonly=True)


class Environment(Identity, Base):
    __tablename__ = "environments"
    project_id = mapped_column(Uuid, nullable=False)
    name = mapped_column(String(63), nullable=False)
    target_provider = mapped_column(String(32), nullable=False, server_default="docker")
    target_ref = mapped_column(Text, nullable=False)
    target_config = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    target_credential_ref = mapped_column(Text)
    current_deployment_id = mapped_column(Uuid)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    archived_at = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        pk("environments"),
        reference("fk_environments_project", ["project_id"], ["forge.projects.id"]),
        UniqueConstraint("project_id", "name", name="uq_environments_project_name"),
        UniqueConstraint("id", "project_id", name="uq_environments_scope"),
        reference("fk_environments_current_deployment", ["current_deployment_id", "id", "project_id"],
                  ["forge.deployments.id", "forge.deployments.environment_id", "forge.deployments.project_id"], use_alter=True),
        check("ck_environments_name", "name ~ '^[a-z0-9][a-z0-9_-]{0,62}$'"),
        check("ck_environments_target", "btrim(target_provider) <> '' AND btrim(target_ref) <> ''"),
        check("ck_environments_archive", "archived_at IS NULL OR archived_at >= created_at"),
        object_check("environments", "target_config", 16384),
        Index("ix_environments_current_deployment", "current_deployment_id"),
    )
    project = relationship("Project", primaryjoin="foreign(Environment.project_id) == Project.id", viewonly=True)
    deployments = relationship("Deployment", primaryjoin="Environment.id == foreign(Deployment.environment_id)", viewonly=True)
    current_deployment = relationship("Deployment", primaryjoin="foreign(Environment.current_deployment_id) == Deployment.id", viewonly=True)


class Release(Identity, Base):
    __tablename__ = "releases"
    project_id = mapped_column(Uuid, nullable=False)
    source_repository = mapped_column(Text)
    source_commit = mapped_column(String(64))
    docker_image_id = mapped_column(String(71))
    origin_target_ref = mapped_column(Text)
    image_repository = mapped_column(Text)
    registry_digest = mapped_column(String(71))
    platform = mapped_column(String(64), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        pk("releases"), reference("fk_releases_project", ["project_id"], ["forge.projects.id"]),
        UniqueConstraint("id", "project_id", name="uq_releases_scope"),
        check("ck_releases_identity", "docker_image_id IS NOT NULL OR registry_digest IS NOT NULL"),
        check("ck_releases_local_identity", "(docker_image_id IS NULL) = (origin_target_ref IS NULL) AND (origin_target_ref IS NULL OR btrim(origin_target_ref) <> '')"),
        check("ck_releases_registry_identity", "(image_repository IS NULL) = (registry_digest IS NULL) AND (image_repository IS NULL OR btrim(image_repository) <> '')"),
        check("ck_releases_source", "(source_repository IS NULL) = (source_commit IS NULL) AND (source_repository IS NULL OR btrim(source_repository) <> '') AND (source_commit IS NULL OR source_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$')"),
        check("ck_releases_image_ids", "(docker_image_id IS NULL OR docker_image_id ~ '^sha256:[0-9a-f]{64}$') AND (registry_digest IS NULL OR registry_digest ~ '^sha256:[0-9a-f]{64}$')"),
        check("ck_releases_platform", "platform ~ '^[a-z0-9_]+/[a-z0-9_]+(/[a-zA-Z0-9_.-]+)?$'"),
        Index("ix_releases_project_created", "project_id", "created_at", "id"),
    )
    project = relationship("Project", primaryjoin="foreign(Release.project_id) == Project.id", viewonly=True)
    deployments = relationship("Deployment", primaryjoin="Release.id == foreign(Deployment.release_id)", viewonly=True)


class Deployment(Identity, Base):
    __tablename__ = "deployments"
    project_id = mapped_column(Uuid, nullable=False)
    environment_id = mapped_column(Uuid, nullable=False)
    release_id = mapped_column(Uuid)
    operation = mapped_column(String(16), nullable=False, server_default="deploy")
    source_commit = mapped_column(String(64))
    state = mapped_column(String(24), nullable=False, server_default="queued")
    state_version = mapped_column(Integer, nullable=False, server_default="0")
    slot = mapped_column(String(5))
    baseline_deployment_id = mapped_column(Uuid)
    rollback_of_deployment_id = mapped_column(Uuid)
    rollback_target_deployment_id = mapped_column(Uuid)
    idempotency_key = mapped_column(String(128))
    request_fingerprint = mapped_column(String(64))
    spec_snapshot = mapped_column(JSONB, nullable=False)
    runtime_resource_ref = mapped_column(Text)
    requested_by = mapped_column(Text)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at = mapped_column(DateTime(timezone=True))
    finished_at = mapped_column(DateTime(timezone=True))
    failure_code = mapped_column(String(64))
    failure_summary = mapped_column(String(512))
    __table_args__ = (
        pk("deployments"),
        UniqueConstraint("id", "environment_id", "project_id", name="uq_deployments_scope"),
        UniqueConstraint("environment_id", "idempotency_key", name="uq_deployments_environment_idempotency"),
        reference("fk_deployments_environment", ["environment_id", "project_id"], ["forge.environments.id", "forge.environments.project_id"]),
        reference("fk_deployments_release", ["release_id", "project_id"], ["forge.releases.id", "forge.releases.project_id"]),
        *(
            reference(f"fk_deployments_{label}", [column, "environment_id", "project_id"],
                      ["forge.deployments.id", "forge.deployments.environment_id", "forge.deployments.project_id"])
            for label, column in (("baseline", "baseline_deployment_id"), ("rollback_of", "rollback_of_deployment_id"), ("rollback_target", "rollback_target_deployment_id"))
        ),
        check("ck_deployments_operation", "operation IN ('deploy', 'rollback')"),
        check("ck_deployments_state", "state IN ('queued', 'building', 'starting', 'validating', 'switching', 'verifying', 'recovery_required', 'succeeded', 'rejected', 'failed', 'cancelled')"),
        check("ck_deployments_version", "state_version >= 0"),
        check("ck_deployments_slot", "slot IS NULL OR slot IN ('blue', 'green')"),
        check("ck_deployments_commit", "source_commit IS NULL OR source_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'"),
        check("ck_deployments_terminal", "(finished_at IS NOT NULL) = (state IN ('succeeded', 'rejected', 'failed', 'cancelled'))"),
        check("ck_deployments_times", "(started_at IS NULL OR started_at >= created_at) AND (finished_at IS NULL OR finished_at >= created_at) AND (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)"),
        check("ck_deployments_artifact", "state NOT IN ('starting', 'validating', 'switching', 'verifying', 'succeeded', 'rejected') OR (release_id IS NOT NULL AND slot IS NOT NULL AND started_at IS NOT NULL)"),
        check("ck_deployments_success_resource", "state <> 'succeeded' OR (runtime_resource_ref IS NOT NULL AND btrim(runtime_resource_ref) <> '')"),
        check("ck_deployments_rollback", "(operation = 'deploy' AND rollback_of_deployment_id IS NULL AND rollback_target_deployment_id IS NULL) OR (operation = 'rollback' AND release_id IS NOT NULL AND rollback_of_deployment_id IS NOT NULL AND rollback_target_deployment_id IS NOT NULL)"),
        check("ck_deployments_no_self_reference", "(baseline_deployment_id IS NULL OR baseline_deployment_id <> id) AND (rollback_of_deployment_id IS NULL OR rollback_of_deployment_id <> id) AND (rollback_target_deployment_id IS NULL OR rollback_target_deployment_id <> id)"),
        check("ck_deployments_idempotency", "(idempotency_key IS NULL) = (request_fingerprint IS NULL) AND (idempotency_key IS NULL OR btrim(idempotency_key) <> '') AND (request_fingerprint IS NULL OR request_fingerprint ~ '^[0-9a-f]{64}$')"),
        object_check("deployments", "spec_snapshot", 65536),
        check("ck_deployments_spec_version", "spec_snapshot ? 'schema_version' AND spec_snapshot->'schema_version' = '1'::jsonb"),
        Index("uq_deployments_one_open_per_environment", "environment_id", unique=True, postgresql_where=text("finished_at IS NULL")),
        Index("ix_deployments_environment_created", "environment_id", "created_at", "id"),
        Index("ix_deployments_release", "release_id"),
        Index("ix_deployments_baseline", "baseline_deployment_id"),
        Index("ix_deployments_rollback_of", "rollback_of_deployment_id"),
        Index("ix_deployments_rollback_target", "rollback_target_deployment_id"),
    )
    environment = relationship("Environment", primaryjoin="foreign(Deployment.environment_id) == Environment.id", viewonly=True)
    release = relationship("Release", primaryjoin="foreign(Deployment.release_id) == Release.id", viewonly=True)
    baseline = relationship("Deployment", foreign_keys=[baseline_deployment_id], remote_side="Deployment.id", primaryjoin="foreign(Deployment.baseline_deployment_id) == remote(Deployment.id)", viewonly=True)
    rollback_of = relationship("Deployment", foreign_keys=[rollback_of_deployment_id], remote_side="Deployment.id", primaryjoin="foreign(Deployment.rollback_of_deployment_id) == remote(Deployment.id)", viewonly=True)
    rollback_target = relationship("Deployment", foreign_keys=[rollback_target_deployment_id], remote_side="Deployment.id", primaryjoin="foreign(Deployment.rollback_target_deployment_id) == remote(Deployment.id)", viewonly=True)
    events = relationship("DeploymentEvent", primaryjoin="Deployment.id == foreign(DeploymentEvent.deployment_id)", viewonly=True)
    validation_results = relationship("ValidationResult", primaryjoin="Deployment.id == foreign(ValidationResult.deployment_id)", viewonly=True)


class DeploymentEvent(Identity, Base):
    __tablename__ = "deployment_events"
    deployment_id = mapped_column(Uuid, nullable=False)
    event_type = mapped_column(String(64), nullable=False)
    state_version = mapped_column(Integer)
    severity = mapped_column(String(8), nullable=False, server_default="info")
    source = mapped_column(String(64), nullable=False)
    summary = mapped_column(String(512))
    data = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    schema_version = mapped_column(SmallInteger, nullable=False, server_default="1")
    occurred_at = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        pk("deployment_events"),
        reference("fk_deployment_events_deployment", ["deployment_id"], ["forge.deployments.id"]),
        check("ck_deployment_events_severity", "severity IN ('info', 'warning', 'error')"),
        check("ck_deployment_events_text", "btrim(event_type) <> '' AND btrim(source) <> ''"),
        check("ck_deployment_events_version", "schema_version > 0"),
        check("ck_deployment_events_state_version", "(event_type = 'state_changed' AND state_version IS NOT NULL AND state_version >= 0) OR (event_type <> 'state_changed' AND state_version IS NULL)"),
        object_check("deployment_events", "data", 16384),
        Index("uq_deployment_events_state_version", "deployment_id", "state_version", unique=True, postgresql_where=text("event_type = 'state_changed'")),
        Index("ix_deployment_events_recorded", "deployment_id", "recorded_at", "id"),
    )
    deployment = relationship("Deployment", viewonly=True)


class ValidationResult(Identity, Base):
    __tablename__ = "validation_results"
    deployment_id = mapped_column(Uuid, nullable=False)
    check_key = mapped_column(String(128), nullable=False)
    phase = mapped_column(String(16), nullable=False)
    attempt = mapped_column(Integer, nullable=False, server_default="1")
    status = mapped_column(String(16), nullable=False)
    checker_version = mapped_column(String(64), nullable=False)
    summary = mapped_column(String(512))
    evidence = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    schema_version = mapped_column(SmallInteger, nullable=False, server_default="1")
    started_at = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        pk("validation_results"),
        reference("fk_validation_results_deployment", ["deployment_id"], ["forge.deployments.id"]),
        UniqueConstraint("deployment_id", "check_key", "phase", "attempt", name="uq_validation_results_attempt"),
        check("ck_validation_results_phase", "phase IN ('pre_switch', 'post_switch', 'recovery')"),
        check("ck_validation_results_status", "status IN ('passed', 'failed', 'error', 'blocked', 'skipped')"),
        check("ck_validation_results_versions", "attempt > 0 AND schema_version > 0"),
        check("ck_validation_results_text", "btrim(check_key) <> '' AND btrim(checker_version) <> ''"),
        check("ck_validation_results_times", "finished_at >= started_at"),
        object_check("validation_results", "evidence", 65536),
    )
    deployment = relationship("Deployment", viewonly=True)
