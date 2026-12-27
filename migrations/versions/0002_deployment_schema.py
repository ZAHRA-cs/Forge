"""Six-table deployment foundation with explicit runtime privileges.

DDL is frozen here: later model changes must use a new migration.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_deployment_schema"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('projects',
    sa.Column('slug', sa.String(length=63), nullable=False),
    sa.Column('name', sa.String(length=128), nullable=False),
    sa.Column('repository_url', sa.Text(), nullable=False),
    sa.Column('default_ref', sa.String(length=255), server_default='main', nullable=False),
    sa.Column('source_credential_ref', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("btrim(name) <> '' AND btrim(repository_url) <> '' AND btrim(default_ref) <> ''", name='ck_projects_text'),
    sa.CheckConstraint("slug ~ '^[a-z0-9][a-z0-9_-]{0,62}$'", name='ck_projects_slug'),
    sa.CheckConstraint('archived_at IS NULL OR archived_at >= created_at', name='ck_projects_archive'),
    sa.PrimaryKeyConstraint('id', name='pk_projects'),
    sa.UniqueConstraint('slug', name='uq_projects_slug'),
    schema='forge'
    )
    op.create_table('environments',
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=63), nullable=False),
    sa.Column('target_provider', sa.String(length=32), server_default='docker', nullable=False),
    sa.Column('target_ref', sa.Text(), nullable=False),
    sa.Column('target_config', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('target_credential_ref', sa.Text(), nullable=True),
    sa.Column('current_deployment_id', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("btrim(target_provider) <> '' AND btrim(target_ref) <> ''", name='ck_environments_target'),
    sa.CheckConstraint("jsonb_typeof(target_config) = 'object' AND octet_length(target_config::text) <= 16384", name='ck_environments_target_config'),
    sa.CheckConstraint("name ~ '^[a-z0-9][a-z0-9_-]{0,62}$'", name='ck_environments_name'),
    sa.CheckConstraint('archived_at IS NULL OR archived_at >= created_at', name='ck_environments_archive'),
    sa.ForeignKeyConstraint(['project_id'], ['forge.projects.id'], name='fk_environments_project', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name='pk_environments'),
    sa.UniqueConstraint('id', 'project_id', name='uq_environments_scope'),
    sa.UniqueConstraint('project_id', 'name', name='uq_environments_project_name'),
    schema='forge'
    )
    op.create_index('ix_environments_current_deployment', 'environments', ['current_deployment_id'], unique=False, schema='forge')
    op.create_table('releases',
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('source_repository', sa.Text(), nullable=True),
    sa.Column('source_commit', sa.String(length=64), nullable=True),
    sa.Column('docker_image_id', sa.String(length=71), nullable=True),
    sa.Column('origin_target_ref', sa.Text(), nullable=True),
    sa.Column('image_repository', sa.Text(), nullable=True),
    sa.Column('registry_digest', sa.String(length=71), nullable=True),
    sa.Column('platform', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("(docker_image_id IS NULL OR docker_image_id ~ '^sha256:[0-9a-f]{64}$') AND (registry_digest IS NULL OR registry_digest ~ '^sha256:[0-9a-f]{64}$')", name='ck_releases_image_ids'),
    sa.CheckConstraint("(docker_image_id IS NULL) = (origin_target_ref IS NULL) AND (origin_target_ref IS NULL OR btrim(origin_target_ref) <> '')", name='ck_releases_local_identity'),
    sa.CheckConstraint("(image_repository IS NULL) = (registry_digest IS NULL) AND (image_repository IS NULL OR btrim(image_repository) <> '')", name='ck_releases_registry_identity'),
    sa.CheckConstraint("(source_repository IS NULL) = (source_commit IS NULL) AND (source_repository IS NULL OR btrim(source_repository) <> '') AND (source_commit IS NULL OR source_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$')", name='ck_releases_source'),
    sa.CheckConstraint("platform ~ '^[a-z0-9_]+/[a-z0-9_]+(/[a-zA-Z0-9_.-]+)?$'", name='ck_releases_platform'),
    sa.CheckConstraint('docker_image_id IS NOT NULL OR registry_digest IS NOT NULL', name='ck_releases_identity'),
    sa.ForeignKeyConstraint(['project_id'], ['forge.projects.id'], name='fk_releases_project', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name='pk_releases'),
    sa.UniqueConstraint('id', 'project_id', name='uq_releases_scope'),
    schema='forge'
    )
    op.create_index('ix_releases_project_created', 'releases', ['project_id', 'created_at', 'id'], unique=False, schema='forge')
    op.create_table('deployments',
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('environment_id', sa.Uuid(), nullable=False),
    sa.Column('release_id', sa.Uuid(), nullable=True),
    sa.Column('operation', sa.String(length=16), server_default='deploy', nullable=False),
    sa.Column('source_commit', sa.String(length=64), nullable=True),
    sa.Column('state', sa.String(length=24), server_default='queued', nullable=False),
    sa.Column('state_version', sa.Integer(), server_default='0', nullable=False),
    sa.Column('slot', sa.String(length=5), nullable=True),
    sa.Column('baseline_deployment_id', sa.Uuid(), nullable=True),
    sa.Column('rollback_of_deployment_id', sa.Uuid(), nullable=True),
    sa.Column('rollback_target_deployment_id', sa.Uuid(), nullable=True),
    sa.Column('idempotency_key', sa.String(length=128), nullable=True),
    sa.Column('request_fingerprint', sa.String(length=64), nullable=True),
    sa.Column('spec_snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('runtime_resource_ref', sa.Text(), nullable=True),
    sa.Column('requested_by', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('failure_code', sa.String(length=64), nullable=True),
    sa.Column('failure_summary', sa.String(length=512), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("(finished_at IS NOT NULL) = (state IN ('succeeded', 'rejected', 'failed', 'cancelled'))", name='ck_deployments_terminal'),
    sa.CheckConstraint("(idempotency_key IS NULL) = (request_fingerprint IS NULL) AND (idempotency_key IS NULL OR btrim(idempotency_key) <> '') AND (request_fingerprint IS NULL OR request_fingerprint ~ '^[0-9a-f]{64}$')", name='ck_deployments_idempotency'),
    sa.CheckConstraint("(operation = 'deploy' AND rollback_of_deployment_id IS NULL AND rollback_target_deployment_id IS NULL) OR (operation = 'rollback' AND release_id IS NOT NULL AND rollback_of_deployment_id IS NOT NULL AND rollback_target_deployment_id IS NOT NULL)", name='ck_deployments_rollback'),
    sa.CheckConstraint("jsonb_typeof(spec_snapshot) = 'object' AND octet_length(spec_snapshot::text) <= 65536", name='ck_deployments_spec_snapshot'),
    sa.CheckConstraint("operation IN ('deploy', 'rollback')", name='ck_deployments_operation'),
    sa.CheckConstraint("slot IS NULL OR slot IN ('blue', 'green')", name='ck_deployments_slot'),
    sa.CheckConstraint("source_commit IS NULL OR source_commit ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'", name='ck_deployments_commit'),
    sa.CheckConstraint("spec_snapshot ? 'schema_version' AND spec_snapshot->'schema_version' = '1'::jsonb", name='ck_deployments_spec_version'),
    sa.CheckConstraint("state <> 'succeeded' OR (runtime_resource_ref IS NOT NULL AND btrim(runtime_resource_ref) <> '')", name='ck_deployments_success_resource'),
    sa.CheckConstraint("state IN ('queued', 'building', 'starting', 'validating', 'switching', 'verifying', 'recovery_required', 'succeeded', 'rejected', 'failed', 'cancelled')", name='ck_deployments_state'),
    sa.CheckConstraint("state NOT IN ('starting', 'validating', 'switching', 'verifying', 'succeeded', 'rejected') OR (release_id IS NOT NULL AND slot IS NOT NULL AND started_at IS NOT NULL)", name='ck_deployments_artifact'),
    sa.CheckConstraint('(baseline_deployment_id IS NULL OR baseline_deployment_id <> id) AND (rollback_of_deployment_id IS NULL OR rollback_of_deployment_id <> id) AND (rollback_target_deployment_id IS NULL OR rollback_target_deployment_id <> id)', name='ck_deployments_no_self_reference'),
    sa.CheckConstraint('(started_at IS NULL OR started_at >= created_at) AND (finished_at IS NULL OR finished_at >= created_at) AND (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)', name='ck_deployments_times'),
    sa.CheckConstraint('state_version >= 0', name='ck_deployments_version'),
    sa.ForeignKeyConstraint(['baseline_deployment_id', 'environment_id', 'project_id'], ['forge.deployments.id', 'forge.deployments.environment_id', 'forge.deployments.project_id'], name='fk_deployments_baseline', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['environment_id', 'project_id'], ['forge.environments.id', 'forge.environments.project_id'], name='fk_deployments_environment', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['release_id', 'project_id'], ['forge.releases.id', 'forge.releases.project_id'], name='fk_deployments_release', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['rollback_of_deployment_id', 'environment_id', 'project_id'], ['forge.deployments.id', 'forge.deployments.environment_id', 'forge.deployments.project_id'], name='fk_deployments_rollback_of', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['rollback_target_deployment_id', 'environment_id', 'project_id'], ['forge.deployments.id', 'forge.deployments.environment_id', 'forge.deployments.project_id'], name='fk_deployments_rollback_target', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name='pk_deployments'),
    sa.UniqueConstraint('environment_id', 'idempotency_key', name='uq_deployments_environment_idempotency'),
    sa.UniqueConstraint('id', 'environment_id', 'project_id', name='uq_deployments_scope'),
    schema='forge'
    )
    op.create_index('ix_deployments_baseline', 'deployments', ['baseline_deployment_id'], unique=False, schema='forge')
    op.create_index('ix_deployments_environment_created', 'deployments', ['environment_id', 'created_at', 'id'], unique=False, schema='forge')
    op.create_index('ix_deployments_release', 'deployments', ['release_id'], unique=False, schema='forge')
    op.create_index('ix_deployments_rollback_of', 'deployments', ['rollback_of_deployment_id'], unique=False, schema='forge')
    op.create_index('ix_deployments_rollback_target', 'deployments', ['rollback_target_deployment_id'], unique=False, schema='forge')
    op.create_index('uq_deployments_one_open_per_environment', 'deployments', ['environment_id'], unique=True, schema='forge', postgresql_where=sa.text('finished_at IS NULL'))
    op.create_table('deployment_events',
    sa.Column('deployment_id', sa.Uuid(), nullable=False),
    sa.Column('event_type', sa.String(length=64), nullable=False),
    sa.Column('state_version', sa.Integer(), nullable=True),
    sa.Column('severity', sa.String(length=8), server_default='info', nullable=False),
    sa.Column('source', sa.String(length=64), nullable=False),
    sa.Column('summary', sa.String(length=512), nullable=True),
    sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('schema_version', sa.SmallInteger(), server_default='1', nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('recorded_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("(event_type = 'state_changed' AND state_version IS NOT NULL AND state_version >= 0) OR (event_type <> 'state_changed' AND state_version IS NULL)", name='ck_deployment_events_state_version'),
    sa.CheckConstraint("btrim(event_type) <> '' AND btrim(source) <> ''", name='ck_deployment_events_text'),
    sa.CheckConstraint("jsonb_typeof(data) = 'object' AND octet_length(data::text) <= 16384", name='ck_deployment_events_data'),
    sa.CheckConstraint("severity IN ('info', 'warning', 'error')", name='ck_deployment_events_severity'),
    sa.CheckConstraint('schema_version > 0', name='ck_deployment_events_version'),
    sa.ForeignKeyConstraint(['deployment_id'], ['forge.deployments.id'], name='fk_deployment_events_deployment', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name='pk_deployment_events'),
    schema='forge'
    )
    op.create_index('ix_deployment_events_recorded', 'deployment_events', ['deployment_id', 'recorded_at', 'id'], unique=False, schema='forge')
    op.create_index('uq_deployment_events_state_version', 'deployment_events', ['deployment_id', 'state_version'], unique=True, schema='forge', postgresql_where=sa.text("event_type = 'state_changed'"))
    op.create_table('validation_results',
    sa.Column('deployment_id', sa.Uuid(), nullable=False),
    sa.Column('check_key', sa.String(length=128), nullable=False),
    sa.Column('phase', sa.String(length=16), nullable=False),
    sa.Column('attempt', sa.Integer(), server_default='1', nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('checker_version', sa.String(length=64), nullable=False),
    sa.Column('summary', sa.String(length=512), nullable=True),
    sa.Column('evidence', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('schema_version', sa.SmallInteger(), server_default='1', nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("btrim(check_key) <> '' AND btrim(checker_version) <> ''", name='ck_validation_results_text'),
    sa.CheckConstraint("jsonb_typeof(evidence) = 'object' AND octet_length(evidence::text) <= 65536", name='ck_validation_results_evidence'),
    sa.CheckConstraint("phase IN ('pre_switch', 'post_switch', 'recovery')", name='ck_validation_results_phase'),
    sa.CheckConstraint("status IN ('passed', 'failed', 'error', 'blocked', 'skipped')", name='ck_validation_results_status'),
    sa.CheckConstraint('attempt > 0 AND schema_version > 0', name='ck_validation_results_versions'),
    sa.CheckConstraint('finished_at >= started_at', name='ck_validation_results_times'),
    sa.ForeignKeyConstraint(['deployment_id'], ['forge.deployments.id'], name='fk_validation_results_deployment', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name='pk_validation_results'),
    sa.UniqueConstraint('deployment_id', 'check_key', 'phase', 'attempt', name='uq_validation_results_attempt'),
    schema='forge'
    )
    op.create_foreign_key('fk_environments_current_deployment', 'environments', 'deployments', ['current_deployment_id', 'id', 'project_id'], ['id', 'environment_id', 'project_id'], source_schema='forge', referent_schema='forge', ondelete='RESTRICT', use_alter=True)

    # Both global and schema-specific defaults can confer privileges. Neither
    # may silently grant mutation of future audit/artifact tables to runtime.
    op.execute("ALTER DEFAULT PRIVILEGES REVOKE ALL ON TABLES FROM forge_app, PUBLIC")
    op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA forge REVOKE ALL ON TABLES FROM forge_app, PUBLIC")
    for table in ("projects", "environments", "releases", "deployments", "deployment_events", "validation_results"):
        op.execute(f"REVOKE ALL ON TABLE forge.{table} FROM forge_app, PUBLIC")
        op.execute(f"GRANT SELECT, INSERT ON TABLE forge.{table} TO forge_app")
    op.execute("GRANT UPDATE (slug, name, repository_url, default_ref, source_credential_ref, archived_at) ON forge.projects TO forge_app")
    op.execute("GRANT UPDATE (name, target_provider, target_ref, target_config, target_credential_ref, current_deployment_id, archived_at) ON forge.environments TO forge_app")
    op.execute("GRANT UPDATE (release_id, source_commit, state, state_version, slot, runtime_resource_ref, started_at, finished_at, failure_code, failure_summary) ON forge.deployments TO forge_app")


def downgrade():
    # Explicit destructive rollback; defaults stay restrictive rather than
    # restoring potentially unsafe historical grants.
    op.drop_constraint("fk_environments_current_deployment", "environments", schema="forge", type_="foreignkey")
    for table in ("validation_results", "deployment_events", "deployments", "releases", "environments", "projects"):
        op.drop_table(table, schema="forge")
