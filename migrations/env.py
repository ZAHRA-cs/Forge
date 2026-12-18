import os

from alembic import context
from sqlalchemy import create_engine, pool

from forge.config import database_url
from forge.database import Base


options = {
    "target_metadata": Base.metadata,
    "version_table_schema": "forge",
    "include_schemas": True,
    "include_name": lambda name, kind, parents: (
        name == "forge" if kind == "schema" else True
    ),
}

if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True, **options)
    with context.begin_transaction():
        context.run_migrations()
else:
    url = database_url(os.environ)
    if url is None:
        raise RuntimeError("Database configuration is required for migrations")
    engine = create_engine(
        url,
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
    )
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, **options)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
