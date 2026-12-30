import os
from uuid import uuid4

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from forge import create_app
from forge.config import database_url
from forge.database import get_session


pytestmark = pytest.mark.integration


@pytest.fixture
def database():
    required = ("TEST_DATABASE_URL", "TEST_OWNER_DATABASE_URL")
    if not all(os.environ.get(key) for key in required):
        if os.environ.get("FORGE_REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail("PostgreSQL integration configuration is required")
        pytest.skip("Disposable PostgreSQL configuration not supplied")

    runtime_url = database_url(os.environ, "TEST_DATABASE")
    owner_url = database_url(os.environ, "TEST_OWNER_DATABASE")
    if (
        not runtime_url.database.endswith("_test")
        or runtime_url.database != owner_url.database
        or runtime_url.host != owner_url.host
        or runtime_url.port != owner_url.port
    ):
        pytest.fail("Integration tests require the same disposable *_test database")

    owner = create_engine(
        owner_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    table = Table(
        "foundation_probe_" + uuid4().hex,
        MetaData(schema="forge"),
        Column("id", Integer, primary_key=True),
        Column("status", String(32), nullable=False),
    )
    app = None
    try:
        with owner.begin() as connection:
            table.create(connection)
            connection.exec_driver_sql(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON forge."{table.name}" TO forge_app'
            )
        app = create_app({
            "TESTING": True,
            "DATABASE_URL": runtime_url,
            "DATABASE_PASSWORD_FILE": None,
        })
        yield app, owner, table
    finally:
        if app is not None:
            app.extensions["db_engine"].dispose()
        table.drop(owner, checkfirst=True)
        owner.dispose()


def test_migration_head_and_role_attributes(database):
    app, owner, table = database
    with owner.connect() as connection:
        assert connection.scalar(
            text("SELECT version_num FROM forge.alembic_version")
        ) == "0002_deployment_schema"
        row = connection.execute(text(
            "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole "
            "FROM pg_roles WHERE rolname = current_user"
        )).one()
        assert tuple(row) == ("forge_migrator", False, False, False)
    with app.extensions["db_engine"].connect() as connection:
        row = connection.execute(text(
            "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole "
            "FROM pg_roles WHERE rolname = current_user"
        )).one()
        assert tuple(row) == ("forge_app", False, False, False)
        assert connection.scalar(
            text("SELECT has_schema_privilege(current_user, 'forge', 'CREATE')")
        ) is False
    response = app.test_client().get("/ready")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ready"}


@pytest.mark.parametrize("statement", [
    "CREATE TABLE forge.forbidden_runtime_ddl (id integer)",
    "CREATE TABLE public.forbidden_runtime_ddl (id integer)",
    "UPDATE forge.alembic_version SET version_num = 'forbidden'",
    "SET ROLE forge_migrator",
    "SET ROLE forge_admin",
    "CREATE ROLE forbidden_runtime_role",
])
def test_runtime_role_rejects_privileged_operations(database, statement):
    app, owner, table = database
    with pytest.raises(DBAPIError) as error:
        with app.extensions["db_engine"].begin() as connection:
            connection.execute(text(statement))
    assert error.value.orig.sqlstate == "42501"


def test_migrator_cannot_escalate_or_create_roles(database):
    app, owner, table = database
    for statement in ("SET ROLE forge_admin", "CREATE ROLE forbidden_migrator_role"):
        with pytest.raises(DBAPIError) as error:
            with owner.begin() as connection:
                connection.execute(text(statement))
        assert error.value.orig.sqlstate == "42501"


def test_invalid_password_is_rejected(database):
    app, owner, table = database
    engine = create_engine(
        app.extensions["db_engine"].url.set(password="SYNTHETIC-invalid-password"),
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
    )
    try:
        with pytest.raises(OperationalError, match="password authentication failed"):
            with engine.connect():
                pytest.fail("Invalid password was accepted")
    finally:
        engine.dispose()


def test_session_crud_and_error_rollback(database):
    app, owner, table = database
    with app.app_context():
        session = get_session()
        with session.begin():
            session.execute(table.insert().values(id=1, status="created"))
        with session.begin():
            session.execute(table.update().where(table.c.id == 1).values(status="updated"))
            session.execute(table.insert().values(id=2, status="temporary"))
        with session.begin():
            session.execute(table.delete().where(table.c.id == 2))
        with pytest.raises(IntegrityError):
            with session.begin():
                session.execute(table.insert().values(id=1, status="duplicate"))
        assert session.scalar(select(table.c.status)) == "updated"
    assert app.extensions["db_engine"].pool.checkedout() == 0


def test_teardown_rolls_back_uncommitted_work(database):
    app, owner, table = database
    with app.app_context():
        get_session().execute(table.insert().values(id=1, status="uncommitted"))
    with owner.connect() as connection:
        assert connection.execute(select(table)).all() == []
    assert app.extensions["db_engine"].pool.checkedout() == 0


def test_unavailable_database_is_not_ready(database):
    app, owner, table = database
    unavailable = create_app({
        "TESTING": True,
        "DATABASE_URL": app.extensions["db_engine"].url.set(port=1),
        "DATABASE_PASSWORD_FILE": None,
    })
    try:
        client = unavailable.test_client()
        assert client.get("/ready").status_code == 503
        assert client.get("/health").status_code == 200
    finally:
        unavailable.extensions["db_engine"].dispose()
