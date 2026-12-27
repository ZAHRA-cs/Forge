"""Offline schema/mapping validation; actual guarantees are tested on PostgreSQL."""
from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from forge.database import Base
from forge.models import Deployment, Environment, Project, Release


ROOT = Path(__file__).resolve().parents[1]


def test_models_configure_without_database_or_extra_tables():
    configure_mappers()
    assert set(Base.metadata.tables) == {
        'forge.' + name for name in (
            'projects', 'environments', 'releases', 'deployments',
            'deployment_events', 'validation_results',
        )
    }
    for table in Base.metadata.tables.values():
        assert all(constraint.name for constraint in table.constraints)
        assert all(index.name for index in table.indexes)
        assert all(fk.ondelete == 'RESTRICT' for fk in table.foreign_key_constraints)
        assert all(column.type.timezone for column in table.columns if column.name.endswith('_at'))
        # Compile all constraints against the real target dialect, not SQLite.
        assert 'CREATE TABLE forge.' in str(CreateTable(table).compile(dialect=postgresql.dialect()))


def test_admission_index_covers_all_unfinished_states():
    index = next(i for i in Deployment.__table__.indexes if i.name == 'uq_deployments_one_open_per_environment')
    ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert 'UNIQUE INDEX' in ddl
    assert 'WHERE finished_at IS NULL' in ddl


def test_relationship_navigation_cannot_silently_rewrite_history():
    configure_mappers()
    for mapper in Base.registry.mappers:
        assert all(relation.viewonly for relation in mapper.relationships)
    # An ordinary ORM flush generates UUIDs even though raw SQL has no UUID default.
    ids = [model.__table__.c.id.default.arg(None) for model in (Project, Environment, Release, Deployment)]
    assert len(set(ids)) == 4
    assert all(value.version == 4 for value in ids)


def test_frozen_migration_renders_offline_without_credentials(monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('DATABASE_PASSWORD_FILE', raising=False)
    output = StringIO()
    config = Config(str(ROOT / 'alembic.ini'), output_buffer=output)
    config.set_main_option('script_location', str(ROOT / 'migrations'))
    command.upgrade(config, 'head', sql=True)
    sql = output.getvalue()
    assert sql.count('CREATE TABLE forge.') == 7  # Six tables and Alembic history.
    assert sql.index('CREATE TABLE forge.deployments') < sql.index('ADD CONSTRAINT fk_environments_current_deployment')
    assert 'GRANT SELECT, INSERT ON TABLE forge.releases TO forge_app' in sql
    assert 'GRANT UPDATE ON' not in sql
    output.seek(0)
    output.truncate()
    command.downgrade(config, '0002_deployment_schema:0001_foundation', sql=True)
    assert 'DROP TABLE forge.projects' in output.getvalue()
