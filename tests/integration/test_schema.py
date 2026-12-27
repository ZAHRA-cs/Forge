"""PostgreSQL-only constraint, grant, migration and competing-admission tests.

Only the explicit disposable *_test database is accepted. Ordinary tests roll
back; committed concurrency fixtures remove only their own project records.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
from threading import Event
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from forge.config import database_url
from forge.models import (
    Deployment, DeploymentEvent, Environment, Project, Release, ValidationResult,
)


pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
TABLES = (Project, Environment, Release, Deployment, DeploymentEvent, ValidationResult)


@pytest.fixture
def engines():
    if not all(os.environ.get(key) for key in ('TEST_DATABASE_URL', 'TEST_OWNER_DATABASE_URL')):
        if os.environ.get('FORGE_REQUIRE_POSTGRES_TESTS') == '1':
            pytest.fail('PostgreSQL integration configuration is required')
        pytest.skip('Disposable PostgreSQL configuration not supplied')
    runtime_url = database_url(os.environ, 'TEST_DATABASE')
    owner_url = database_url(os.environ, 'TEST_OWNER_DATABASE')
    if (not runtime_url.database.endswith('_test') or
            (runtime_url.host, runtime_url.port, runtime_url.database) !=
            (owner_url.host, owner_url.port, owner_url.database) or
            runtime_url.username != 'forge_app' or owner_url.username != 'forge_migrator'):
        pytest.fail('Schema tests require restricted roles on the same disposable *_test database')
    options = {'connect_args': {'connect_timeout': 3, 'options': '-c statement_timeout=5000'}, 'hide_parameters': True}
    runtime, owner = create_engine(runtime_url, **options), create_engine(owner_url, **options)
    try:
        yield runtime, owner
    finally:
        runtime.dispose()
        owner.dispose()


def create_scope(connection):
    project = uuid4()
    environment = uuid4()
    connection.execute(insert(Project).values(
        id=project, slug='test-' + project.hex, name='Synthetic project',
        repository_url='https://example.invalid/application.git',
    ))
    connection.execute(insert(Environment).values(
        id=environment, project_id=project, name='test', target_ref='synthetic-docker',
    ))
    return project, environment


def attempt(scope, **values):
    return dict(id=uuid4(), project_id=scope[0], environment_id=scope[1],
                spec_snapshot={'schema_version': 1}, **values)


def artifact(connection, project):
    identifier = uuid4()
    connection.execute(insert(Release).values(
        id=identifier, project_id=project, docker_image_id='sha256:' + 'a' * 64,
        origin_target_ref='synthetic-docker', platform='linux/amd64',
    ))
    return identifier


def reject(connection, statement, code, constraint=None):
    with pytest.raises(DBAPIError) as caught:
        with connection.begin_nested():
            connection.execute(statement)
    assert caught.value.orig.sqlstate == code
    if constraint:
        assert caught.value.orig.diag.constraint_name == constraint


@pytest.fixture
def schema(engines):
    runtime, _ = engines
    with runtime.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection, create_scope(connection)
        finally:
            transaction.rollback()


def test_runtime_can_insert_and_navigate_all_six_tables(schema):
    connection, scope = schema
    now = datetime.now(timezone.utc)
    release = artifact(connection, scope[0])
    deployment = attempt(scope, release_id=release)
    connection.execute(insert(Deployment).values(**deployment))
    connection.execute(insert(DeploymentEvent).values(
        deployment_id=deployment['id'], event_type='state_changed', state_version=0,
        source='synthetic.controller', occurred_at=now, data={'observed': 'queued'},
    ))
    connection.execute(insert(ValidationResult).values(
        deployment_id=deployment['id'], check_key='synthetic.identity', phase='pre_switch',
        status='passed', checker_version='test-1', started_at=now, finished_at=now,
        evidence={'expected': 'synthetic', 'observed': 'synthetic'},
    ))
    with Session(bind=connection, join_transaction_mode='create_savepoint') as session:
        row = session.get(Deployment, deployment['id'])
        assert row.environment.project.id == scope[0]
        assert row.release.id == release
        assert len(row.events) == len(row.validation_results) == 1
        assert row.events[0].deployment.id == row.id
        assert row.validation_results[0].deployment.id == row.id


def test_failed_build_needs_no_release(schema):
    connection, scope = schema
    row = attempt(scope)
    connection.execute(insert(Deployment).values(**row))
    connection.execute(update(Deployment).where(Deployment.id == row['id']).values(
        state='failed', finished_at=text('CURRENT_TIMESTAMP'), failure_code='build_failed',
    ))
    assert connection.scalar(select(Deployment.release_id).where(Deployment.id == row['id'])) is None
    connection.execute(insert(Deployment).values(**attempt(scope)))


@pytest.mark.parametrize('field,value,constraint', [
    ('state', 'invented', 'ck_deployments_state'),
    ('operation', 'destroy', 'ck_deployments_operation'),
    ('slot', 'red', 'ck_deployments_slot'),
    ('state_version', -1, 'ck_deployments_version'),
    ('state', 'failed', 'ck_deployments_terminal'),
    ('state', 'starting', 'ck_deployments_artifact'),
    ('spec_snapshot', [], 'ck_deployments_spec_snapshot'),
    ('spec_snapshot', {}, 'ck_deployments_spec_version'),
    ('spec_snapshot', {'schema_version': '1'}, 'ck_deployments_spec_version'),
])
def test_invalid_deployment_values(schema, field, value, constraint):
    connection, scope = schema
    row = attempt(scope)
    row[field] = value
    reject(connection, insert(Deployment).values(**row), '23514', constraint)


@pytest.mark.parametrize('relation', ['environment', 'release', 'baseline', 'rollback_of', 'rollback_target', 'current'])
def test_cross_project_relationships_rejected(schema, relation):
    connection, scope = schema
    other = create_scope(connection)
    other_release = artifact(connection, other[0])
    previous = attempt(other, state='failed', finished_at=text('CURRENT_TIMESTAMP'))
    connection.execute(insert(Deployment).values(**previous))
    row = attempt(scope)
    constraint = 'fk_deployments_' + relation
    if relation == 'environment':
        row['environment_id'] = other[1]
    elif relation == 'release':
        row['release_id'] = other_release
    elif relation == 'baseline':
        row['baseline_deployment_id'] = previous['id']
    elif relation in ('rollback_of', 'rollback_target'):
        local = attempt(scope, state='failed', finished_at=text('CURRENT_TIMESTAMP'))
        connection.execute(insert(Deployment).values(**local))
        row.update(operation='rollback', release_id=artifact(connection, scope[0]),
                   rollback_of_deployment_id=local['id'], rollback_target_deployment_id=local['id'])
        row[relation + '_deployment_id'] = previous['id']
    else:
        reject(connection, update(Environment).where(Environment.id == scope[1]).values(
            current_deployment_id=previous['id']), '23503', 'fk_environments_current_deployment')
        return
    reject(connection, insert(Deployment).values(**row), '23503', constraint)


def test_same_project_cross_environment_history_is_rejected(schema):
    connection, scope = schema
    other = uuid4()
    connection.execute(insert(Environment).values(id=other, project_id=scope[0], name='other', target_ref='synthetic-docker'))
    previous = attempt((scope[0], other), state='failed', finished_at=text('CURRENT_TIMESTAMP'))
    connection.execute(insert(Deployment).values(**previous))
    reject(connection, insert(Deployment).values(**attempt(scope, baseline_deployment_id=previous['id'])),
           '23503', 'fk_deployments_baseline')


def test_recovery_remains_open_and_blocks_admission(schema):
    connection, scope = schema
    row = attempt(scope, state='recovery_required')
    connection.execute(insert(Deployment).values(**row))
    reject(connection, insert(Deployment).values(**attempt(scope)), '23505', 'uq_deployments_one_open_per_environment')
    reject(connection, update(Deployment).where(Deployment.id == row['id']).values(finished_at=text('CURRENT_TIMESTAMP')),
           '23514', 'ck_deployments_terminal')


def test_candidate_rejection_and_explicit_rollback_are_distinct(schema):
    connection, scope = schema
    now = datetime.now(timezone.utc)
    release = artifact(connection, scope[0])
    healthy = attempt(scope, state='succeeded', release_id=release, slot='blue',
                      created_at=now, started_at=now, finished_at=now, runtime_resource_ref='synthetic-container-blue')
    connection.execute(insert(Deployment).values(**healthy))
    connection.execute(update(Environment).where(Environment.id == scope[1]).values(current_deployment_id=healthy['id']))
    rejected = attempt(scope, state='rejected', release_id=release, slot='green', created_at=now,
                       started_at=now, finished_at=now, baseline_deployment_id=healthy['id'])
    connection.execute(insert(Deployment).values(**rejected))
    assert connection.scalar(select(Environment.current_deployment_id).where(Environment.id == scope[1])) == healthy['id']
    rollback = attempt(scope, operation='rollback', release_id=release,
                       baseline_deployment_id=healthy['id'], rollback_of_deployment_id=rejected['id'],
                       rollback_target_deployment_id=healthy['id'])
    connection.execute(insert(Deployment).values(**rollback))
    assert connection.scalar(select(Deployment.operation).where(Deployment.id == rollback['id'])) == 'rollback'
    reject(connection, delete(Deployment).where(Deployment.id == healthy['id']), '42501')


def test_idempotency_is_environment_scoped_and_survives_completion(schema):
    connection, scope = schema
    first = attempt(scope, state='failed', finished_at=text('CURRENT_TIMESTAMP'),
                    idempotency_key='synthetic-request', request_fingerprint='a' * 64)
    connection.execute(insert(Deployment).values(**first))
    # A changed fingerprint cannot bypass key uniqueness; equality is a future API decision.
    reject(connection, insert(Deployment).values(**attempt(scope, idempotency_key='synthetic-request', request_fingerprint='b' * 64)),
           '23505', 'uq_deployments_environment_idempotency')
    other = create_scope(connection)
    connection.execute(insert(Deployment).values(**attempt(other, idempotency_key='synthetic-request', request_fingerprint='a' * 64)))
    # Multiple requests without keys are allowed across completed attempts.
    for _ in range(2):
        connection.execute(insert(Deployment).values(**attempt(scope, state='failed', finished_at=text('CURRENT_TIMESTAMP'))))


@pytest.mark.parametrize('values', [
    {'idempotency_key': 'key'}, {'request_fingerprint': 'a' * 64},
    {'idempotency_key': ' ', 'request_fingerprint': 'a' * 64},
    {'idempotency_key': 'key', 'request_fingerprint': 'not-a-hash'},
])
def test_invalid_idempotency_pairs(schema, values):
    connection, scope = schema
    reject(connection, insert(Deployment).values(**attempt(scope, **values)), '23514', 'ck_deployments_idempotency')


@pytest.mark.parametrize('model', [Release, DeploymentEvent, ValidationResult])
@pytest.mark.parametrize('action', ['UPDATE', 'DELETE', 'TRUNCATE'])
def test_append_only_permissions_are_actual_denials(schema, model, action):
    connection, _ = schema
    table = model.__tablename__
    suffix = ' SET id = id' if action == 'UPDATE' else ''
    if action != 'TRUNCATE':
        suffix += ' WHERE false'
    verb = 'DELETE FROM' if action == 'DELETE' else action
    reject(connection, text(f'{verb} forge.{table}{suffix}'), '42501')


@pytest.mark.parametrize('model', TABLES)
def test_runtime_cannot_delete_or_truncate_domain_tables(schema, model):
    connection, _ = schema
    reject(connection, delete(model).where(text('false')), '42501')
    reject(connection, text(f'TRUNCATE forge.{model.__tablename__}'), '42501')


@pytest.mark.parametrize('column,value', [
    ('spec_snapshot', {'schema_version': 1, 'changed': True}),
    ('environment_id', uuid4()), ('idempotency_key', 'replacement'),
    ('request_fingerprint', 'f' * 64), ('baseline_deployment_id', uuid4()),
])
def test_runtime_cannot_rewrite_admitted_request(schema, column, value):
    connection, scope = schema
    row = attempt(scope)
    connection.execute(insert(Deployment).values(**row))
    reject(connection, update(Deployment).where(Deployment.id == row['id']).values(**{column: value}), '42501')


def test_default_grants_and_inherited_privileges_are_restrictive(engines):
    runtime, owner = engines
    with owner.connect() as connection:
        # Expand ACLs for global and per-schema defaults, rather than assuming
        # the bootstrap has no defaults. PUBLIC is grantee 0.
        assert connection.scalar(text('''
            SELECT count(*) FROM pg_default_acl d
            CROSS JOIN LATERAL aclexplode(d.defaclacl) a
            WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = 'forge_migrator')
              AND d.defaclobjtype = 'r'
              AND (d.defaclnamespace = 0 OR d.defaclnamespace = 'forge'::regnamespace)
              AND a.grantee IN (0, (SELECT oid FROM pg_roles WHERE rolname = 'forge_app'))
        ''')) == 0
    with runtime.connect() as connection:
        for model in TABLES:
            table = 'forge.' + model.__tablename__
            for privilege in ('SELECT', 'INSERT'):
                assert connection.scalar(text('SELECT has_table_privilege(current_user, :table, :privilege)'),
                                         {'table': table, 'privilege': privilege}) is True
            for privilege in ('DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'):
                assert connection.scalar(text('SELECT has_table_privilege(current_user, :table, :privilege)'),
                                         {'table': table, 'privilege': privilege}) is False
            if model in (Release, DeploymentEvent, ValidationResult):
                assert connection.scalar(text("SELECT has_any_column_privilege(current_user, :table, 'UPDATE')"), {'table': table}) is False
        assert connection.scalar(text('''
            SELECT count(*) FROM pg_roles
            WHERE rolname <> current_user AND pg_has_role(current_user, oid, 'MEMBER')
        ''')) == 0


@pytest.mark.parametrize('identity', [
    {}, {'docker_image_id': 'latest', 'origin_target_ref': 'synthetic'},
    {'docker_image_id': 'sha256:' + 'a' * 64},
    {'registry_digest': 'sha256:' + 'a' * 64},
])
def test_incomplete_or_mutable_release_identity_rejected(schema, identity):
    connection, scope = schema
    reject(connection, insert(Release).values(project_id=scope[0], platform='linux/amd64', **identity), '23514')


def test_evidence_constraints_and_attempt_history(schema):
    connection, scope = schema
    now = datetime.now(timezone.utc)
    deployment = attempt(scope)
    connection.execute(insert(Deployment).values(**deployment))
    event = dict(deployment_id=deployment['id'], event_type='state_changed', state_version=0,
                 source='synthetic', occurred_at=now)
    connection.execute(insert(DeploymentEvent).values(**event))
    reject(connection, insert(DeploymentEvent).values(**event), '23505', 'uq_deployment_events_state_version')
    event['event_type'] = 'observation'
    reject(connection, insert(DeploymentEvent).values(**event), '23514', 'ck_deployment_events_state_version')
    event['state_version'] = None
    reject(connection, insert(DeploymentEvent).values(**event, data={'log': 'x' * 16384}), '23514', 'ck_deployment_events_data')
    result = dict(deployment_id=deployment['id'], check_key='http.health', phase='pre_switch',
                  checker_version='test-1', started_at=now, finished_at=now)
    connection.execute(insert(ValidationResult).values(**result, status='failed', attempt=1))
    connection.execute(insert(ValidationResult).values(**result, status='passed', attempt=2))
    reject(connection, insert(ValidationResult).values(**result, status='passed', attempt=2), '23505', 'uq_validation_results_attempt')
    reject(connection, insert(ValidationResult).values(**result, status='invented', attempt=3), '23514', 'ck_validation_results_status')
    reject(connection, insert(ValidationResult).values(**result, status='passed', attempt=3, evidence=[]), '23514', 'ck_validation_results_evidence')


@pytest.fixture
def committed_scope(engines):
    runtime, owner = engines
    with runtime.begin() as connection:
        scope = create_scope(connection)
    try:
        yield runtime, scope
    finally:
        with owner.begin() as connection:
            # Only this fixture's records; no global TRUNCATE or cascade cleanup.
            connection.execute(update(Environment).where(Environment.project_id == scope[0]).values(current_deployment_id=None))
            connection.execute(delete(Deployment).where(Deployment.project_id == scope[0]))
            connection.execute(delete(Environment).where(Environment.project_id == scope[0]))
            connection.execute(delete(Project).where(Project.id == scope[0]))


@pytest.mark.parametrize('keyed', [False, True])
def test_competing_connections_cannot_admit_two_requests(committed_scope, keyed):
    runtime, scope = committed_scope
    values = {'idempotency_key': 'concurrent-key', 'request_fingerprint': 'a' * 64} if keyed else {}
    first = attempt(scope, **values)
    if keyed:
        # Terminal rows isolate the idempotency index from the open-attempt index.
        first.update(state='failed', finished_at=text('CURRENT_TIMESTAMP'))
    second = attempt(scope, **values)
    if keyed:
        second.update(state='failed', finished_at=text('CURRENT_TIMESTAMP'))
    ready = Event()

    def compete():
        try:
            with runtime.begin() as connection:
                connection.execute(text("SET LOCAL lock_timeout = '3s'"))
                ready.set()
                connection.execute(insert(Deployment).values(**second))
        except DBAPIError as error:
            return error.orig.sqlstate, error.orig.diag.constraint_name
        return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.begin() as connection:
            connection.execute(insert(Deployment).values(**first))
            future = executor.submit(compete)
            assert ready.wait(timeout=3)
        expected = 'uq_deployments_environment_idempotency' if keyed else 'uq_deployments_one_open_per_environment'
        assert future.result(timeout=8) == ('23505', expected)
    with runtime.connect() as connection:
        assert connection.scalar(select(Deployment.id).where(Deployment.environment_id == scope[1])) == first['id']


def test_committed_data_survives_new_database_connection(committed_scope):
    runtime, scope = committed_scope
    identifier = uuid4()
    with runtime.begin() as connection:
        connection.execute(insert(Deployment).values(**(attempt(scope) | {'id': identifier})))
    runtime.dispose()
    with runtime.connect() as connection:
        assert connection.scalar(select(Deployment.id).where(Deployment.environment_id == scope[1])) == identifier


def test_migration_downgrade_reupgrade_and_grant_hardening(engines, monkeypatch):
    # Destructive schema round-trip is confined to the disposable database and
    # deliberately runs without an ordinary schema fixture or concurrent users.
    _, owner = engines
    monkeypatch.setenv('DATABASE_URL', os.environ['TEST_OWNER_DATABASE_URL'])
    password_file = os.environ.get('TEST_OWNER_DATABASE_PASSWORD_FILE')
    if password_file:
        monkeypatch.setenv('DATABASE_PASSWORD_FILE', password_file)
    else:
        monkeypatch.delenv('DATABASE_PASSWORD_FILE', raising=False)
    config = Config(str(ROOT / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT / 'migrations'))
    try:
        command.downgrade(config, '0001_foundation')
        with owner.begin() as connection:
            assert connection.scalar(text("SELECT to_regclass('forge.deployments')")) is None
            # Simulate unsafe historical defaults. Upgrade must remove BOTH.
            connection.execute(text('ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO forge_app, PUBLIC'))
            connection.execute(text('ALTER DEFAULT PRIVILEGES IN SCHEMA forge GRANT ALL ON TABLES TO forge_app, PUBLIC'))
        command.upgrade(config, 'head')
        with owner.connect() as connection:
            assert connection.scalar(text('SELECT version_num FROM forge.alembic_version')) == '0002_deployment_schema'
            for model in TABLES:
                assert connection.scalar(text('SELECT to_regclass(:name)'), {'name': 'forge.' + model.__tablename__})
        test_default_grants_and_inherited_privileges_are_restrictive(engines)
        # Autogenerate must see all mapped models and match the frozen migration.
        command.check(config)
    finally:
        with owner.begin() as connection:
            connection.execute(text('ALTER DEFAULT PRIVILEGES REVOKE ALL ON TABLES FROM forge_app, PUBLIC'))
            connection.execute(text('ALTER DEFAULT PRIVILEGES IN SCHEMA forge REVOKE ALL ON TABLES FROM forge_app, PUBLIC'))
        command.upgrade(config, 'head')
